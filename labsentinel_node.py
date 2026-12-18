from collections import deque
import hashlib
import hmac
import json
import os
import random
import signal
import sqlite3
import threading
import time
import uuid
import cv2
import paho.mqtt.client as mqtt
from transitions import Machine
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse



def hash_pin(pin: str, salt: str = "labsentinel_v1") -> str:
    digest = hashlib.sha256(f"{salt}:{pin}".encode("utf-8")).hexdigest()
    return f"{salt}${digest}"


class VideoMotionDetector:
    """Detekcja ruchu z pliku MP4 (na żądanie) + zapis klipu dowodowego z hashem SHA-256 w stanie ALARM."""

    def __init__(self, video_path="people-detection.mp4", buffer_frames=45, evidence_dir="evidence"):
        self.evidence_dir = evidence_dir
        os.makedirs(self.evidence_dir, exist_ok=True)
        self.cap = cv2.VideoCapture(video_path)
        fps = self.cap.get(cv2.CAP_PROP_FPS) if self.cap.isOpened() else 15.0
        self.fps = fps if 1.0 <= fps <= 120.0 else 15.0
        total_frames = int(self.cap.get(cv2.CAP_PROP_FRAME_COUNT)) if self.cap.isOpened() else 0
        self.frame_step = max(1, int(round(self.fps * 0.25))) if total_frames > 20 else 1
        self.prev_frame = None
        self.frame_buffer = deque(maxlen=buffer_frames)
        self.lock = threading.Lock()

    def _next_frame(self):
        if not self.cap.isOpened():
            return None
        for _ in range(self.frame_step - 1):
            if not self.cap.grab():
                self.cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                break
        ret, frame = self.cap.read()
        if not ret:
            self.cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
            ret, frame = self.cap.read()
        return frame if ret else None

    def read_motion(self):
        """Dostępne do wywołania na żądanie — nie jest już uruchamiane w pętli tła."""
        with self.lock:
            frame = self._next_frame()
            if frame is None:
                return 0
            self.frame_buffer.append(frame.copy())

            h, w = frame.shape[:2]
            scale = 320.0 / max(w, 1)
            small = cv2.resize(frame, (320, max(1, int(h * scale))))

            gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (15, 15), 0)
            motion = 0
            if self.prev_frame is not None:
                delta = cv2.absdiff(self.prev_frame, gray)
                thresh = cv2.threshold(delta, 20, 255, cv2.THRESH_BINARY)[1]
                if cv2.countNonZero(thresh) > 250:
                    motion = 1
            self.prev_frame = gray
            return motion

    def save_alarm_clip(self) -> dict | None:
        with self.lock:
            frames = list(self.frame_buffer)
            if not frames and self.cap.isOpened():
                for _ in range(15):
                    f = self._next_frame()
                    if f is not None:
                        frames.append(f)

        if not frames:
            return None

        filepath = os.path.join(self.evidence_dir, f"alarm_{int(time.time())}.mp4")
        h, w = frames[0].shape[:2]
        writer = cv2.VideoWriter(filepath, cv2.VideoWriter_fourcc(*"mp4v"), self.fps, (w, h))
        for frame in frames:
            writer.write(frame)
        writer.release()

        sha = hashlib.sha256()
        with open(filepath, "rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                sha.update(chunk)

        digest = sha.hexdigest()
        print(f"[ALARM WIDEO] {filepath} | SHA-256: {digest[:16]}...")
        return {"evidence_file": filepath, "sha256": digest, "frames": len(frames)}

    def release(self):
        with self.lock:
            if self.cap.isOpened():
                self.cap.release()


class BufferFullError(Exception):
    """The offline buffer cannot accept another message without exceeding its size limit."""


class OfflineBuffer:
    """Trwały outbox SQLite; wpisy są usuwane dopiero po potwierdzeniu zapisu do InfluxDB."""

    DEFAULT_MAX_SIZE_BYTES = 64 * 1024 * 1024
    ROW_OVERHEAD_BYTES = 32

    def __init__(
        self,
        db_path: str,
        max_telemetry: int | None = None,
        retry_interval: float = 5.0,
        max_size_bytes: int = DEFAULT_MAX_SIZE_BYTES,
    ):
        if max_size_bytes <= 0:
            raise ValueError("max_size_bytes must be greater than zero")
        if max_telemetry is not None and max_telemetry <= 0:
            raise ValueError("max_telemetry must be greater than zero")
        self.retry_interval = retry_interval
        self.max_telemetry = max_telemetry
        self.max_size_bytes = max_size_bytes
        self.lock = threading.Lock()
        self.db = sqlite3.connect(db_path, timeout=10.0, check_same_thread=False)
        with self.lock:
            for table in ("telemetry", "events"):
                self.db.execute(
                    f"CREATE TABLE IF NOT EXISTS {table} ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, topic TEXT, payload TEXT, "
                    "message_id TEXT, sent_at REAL, retain INTEGER NOT NULL DEFAULT 0)"
                )
                columns = {row[1] for row in self.db.execute(f"PRAGMA table_info({table})")}
                if "message_id" not in columns:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN message_id TEXT")
                if "sent_at" not in columns:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN sent_at REAL")
                if "retain" not in columns:
                    self.db.execute(f"ALTER TABLE {table} ADD COLUMN retain INTEGER NOT NULL DEFAULT 0")
                self._migrate_legacy_rows(table)
                self.db.execute(
                    f"CREATE UNIQUE INDEX IF NOT EXISTS {table}_message_id_idx "
                    f"ON {table}(message_id)"
                )
            self._make_room_unlocked(0, incoming_table=None, strict=False)
            self.db.commit()

    def _migrate_legacy_rows(self, table: str):
        rows = self.db.execute(
            f"SELECT id, payload, message_id FROM {table} WHERE message_id IS NULL"
        ).fetchall()
        for row_id, payload_json, _ in rows:
            message_id = uuid.uuid4().hex
            try:
                payload = json.loads(payload_json)
                if isinstance(payload, dict):
                    payload["_message_id"] = message_id
                    payload_json = json.dumps(payload)
            except (TypeError, json.JSONDecodeError):
                pass
            self.db.execute(
                f"UPDATE {table} SET message_id = ?, payload = ? WHERE id = ?",
                (message_id, payload_json, row_id),
            )

    def enqueue(self, topic: str, payload_dict: dict, critical: bool = False, retain: bool = False):
        payload = dict(payload_dict)
        message_id = uuid.uuid4().hex
        payload["_message_id"] = message_id
        payload_json = json.dumps(payload)
        table = "events" if critical else "telemetry"
        incoming_size = self._row_size(topic, payload_json)
        if incoming_size > self.max_size_bytes:
            raise BufferFullError(
                f"Wiadomość ma {incoming_size} B, limit bufora wynosi {self.max_size_bytes} B."
            )
        with self.lock:
            try:
                self._make_room_unlocked(incoming_size, incoming_table=table)
                self.db.execute(
                    f"INSERT INTO {table}(topic, payload, message_id, sent_at, retain) VALUES (?, ?, ?, NULL, ?)",
                    (topic, payload_json, message_id, int(retain)),
                )
                self.db.commit()
            except Exception:
                self.db.rollback()
                raise
        return message_id

    @classmethod
    def _row_size(cls, topic: str, payload: str) -> int:
        return len(topic.encode("utf-8")) + len(payload.encode("utf-8")) + cls.ROW_OVERHEAD_BYTES

    def _size_bytes_unlocked(self) -> int:
        total = 0
        for table in ("telemetry", "events"):
            total += self.db.execute(
                f"SELECT COALESCE(SUM(COALESCE(length(CAST(topic AS BLOB)), 0) + "
                "COALESCE(length(CAST(payload AS BLOB)), 0) + ?), 0) "
                f"FROM {table}",
                (self.ROW_OVERHEAD_BYTES,),
            ).fetchone()[0]
        return total

    def _make_room_unlocked(self, incoming_size: int, incoming_table: str | None, strict: bool = True):
        current_size = self._size_bytes_unlocked()
        telemetry_count = self.db.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0]
        while True:
            over_size = current_size + incoming_size > self.max_size_bytes
            over_count = (
                incoming_table == "telemetry"
                and self.max_telemetry is not None
                and telemetry_count >= self.max_telemetry
            )
            if not over_size and not over_count:
                break
            row = self.db.execute(
                "SELECT id, COALESCE(length(CAST(topic AS BLOB)), 0) + "
                "COALESCE(length(CAST(payload AS BLOB)), 0) + ? "
                "FROM telemetry ORDER BY id ASC LIMIT 1",
                (self.ROW_OVERHEAD_BYTES,),
            ).fetchone()
            if row is None:
                break
            row_id, row_size = row
            self.db.execute("DELETE FROM telemetry WHERE id = ?", (row_id,))
            current_size -= row_size
            telemetry_count -= 1

        over_size = current_size + incoming_size > self.max_size_bytes
        over_count = (
            incoming_table == "telemetry"
            and self.max_telemetry is not None
            and telemetry_count >= self.max_telemetry
        )
        if strict and (over_size or over_count):
            raise BufferFullError(
                f"Bufor pełny ({current_size} B zajęte, limit {self.max_size_bytes} B); "
                "nie można zachować wiadomości bez usuwania zdarzeń krytycznych."
            )

    def flush(self, client: mqtt.Client):
        retry_before = time.time() - self.retry_interval
        with self.lock:
            cur = self.db.cursor()
            for table in ("events", "telemetry"):
                rows = cur.execute(
                    f"SELECT id, topic, payload, retain FROM {table} "
                    "WHERE sent_at IS NULL OR sent_at <= ? ORDER BY id ASC",
                    (retry_before,),
                ).fetchall()
                for row_id, topic, payload, retain in rows:
                    try:
                        info = client.publish(topic, payload, qos=1, retain=bool(retain))
                    except Exception:
                        continue
                    if info.rc == mqtt.MQTT_ERR_SUCCESS:
                        cur.execute(
                            f"UPDATE {table} SET sent_at = ? WHERE id = ?",
                            (time.time(), row_id),
                        )
            self.db.commit()

    def acknowledge(self, message_id: str) -> int:
        with self.lock:
            deleted = 0
            for table in ("events", "telemetry"):
                cursor = self.db.execute(f"DELETE FROM {table} WHERE message_id = ?", (message_id,))
                deleted += cursor.rowcount
            self.db.commit()
        return deleted

    def reset_sent(self):
        with self.lock:
            for table in ("events", "telemetry"):
                self.db.execute(f"UPDATE {table} SET sent_at = NULL")
            self.db.commit()

    def counts(self) -> dict:
        with self.lock:
            t = self.db.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0]
            e = self.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        return {"telemetry": t, "events": e}

    def size_bytes(self) -> int:
        with self.lock:
            return self._size_bytes_unlocked()

    def close(self):
        with self.lock:
            try:
                self.db.close()
            except Exception:
                pass


class EdgeApiHandler(BaseHTTPRequestHandler):
    def _authorized(self) -> bool:
        expected = f"Bearer {os.getenv('EDGE_API_TOKEN', 'labsentinel-internal-edge-token')}"
        return hmac.compare_digest(self.headers.get("Authorization", ""), expected)

    def _respond(self, status_code: int, payload: dict):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._authorized():
            self._respond(401, {"detail": "Brak autoryzacji."})
            return
        path = urlparse(self.path).path
        if path == "/status":
            node = self.server.node
            with node.lock:
                result = {
                    "lab_id": node.lab_id,
                    "state": node.state,
                    "sensors": dict(node.sensors),
                    "actuators": dict(node.actuators),
                    "last_seen": time.time(),
                }
            self._respond(200, result)
            return
        if path == "/buffer":
            self._respond(200, self.server.node.buffer.counts())
            return
        else:
            self._respond(404, {"detail": "Nieznany endpoint."})

    def do_POST(self):
        if not self._authorized():
            self._respond(401, {"detail": "Brak autoryzacji."})
            return
        if urlparse(self.path).path != "/command":
            self._respond(404, {"detail": "Nieznany endpoint."})
            return

        try:
            content_length = int(self.headers.get("Content-Length", "0"))
            if content_length <= 0 or content_length > 65536:
                self._respond(400, {"detail": "Nieprawidłowy rozmiar żądania."})
                return
            data = json.loads(self.rfile.read(content_length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            self._respond(400, {"detail": "Nieprawidłowe żądanie JSON."})
            return

        if not isinstance(data, dict) or data.get("action") not in {
            "ARM", "LOCKDOWN", "RESET", "RFID", "PIN", "SET_SENSORS", "RESET_SENSORS"
        }:
            self._respond(400, {"detail": "Nieprawidłowa komenda."})
            return
        if data.get("lab_id", self.server.node.lab_id) != self.server.node.lab_id:
            self._respond(404, {"detail": "Nieznany węzeł."})
            return

        ack = self.server.node.handle_control_commands(data, respond_via_mqtt=False)
        self._respond(200, {"ack": ack})

    def log_message(self, _format: str, *_args):
        return


class LabSentinelNode:
    states = ["BOOT", "DISARMED", "ARMED", "OCCUPIED", "ALARM", "LOCKDOWN"]
    SENSOR_KEYS = {"temperature", "humidity", "lights", "noise", "motion_camera", "presence_pir"}

    # (wartość docelowa, rozrzut pasywny) — temperatura i wilgotność nie są zmieniane przez stany
    STATE_SENSOR_PROFILES = {
        "BOOT": {"lights": (0.0, 0.0), "noise": (25.0, 0.5)},
        "DISARMED": {"lights": (400.0, 3.0), "noise": (45.0, 1.5)},
        "ARMED": {"lights": (0.0, 0.0), "noise": (15.0, 0.5)},
        "OCCUPIED": {"lights": (450.0, 3.0), "noise": (55.0, 2.5)},
        "ALARM": {"lights": (500.0, 3.0), "noise": (92.0, 2.0)},
        "LOCKDOWN": {"lights": (0.0, 0.0), "noise": (22.0, 0.6)},
    }
    DEFAULT_ENV_BASELINES = {"temperature": 22.0, "humidity": 45.0}
    LOCKDOWN_SIREN_DURATION_SEC = 3.0
    LOCKDOWN_SIREN_NOISE_DB = 70.0
    # (odchylenie pojedynczego kroku, maksymalne odchylenie od bazy)
    ENV_DRIFT_CONFIG = {"temperature": (0.08, 0.8), "humidity": (0.20, 2.0)}
    PIR_DETECTION_PROBABILITY = 0.10
    PRESENCE_FUSION_WINDOW_SEC = 10.0
    MAX_FAILED_PIN_ATTEMPTS = 3

    def __init__(
        self,
        lab_id: str = "lab_01",
        broker_host: str = "localhost",
        broker_port: int = 8883,
        video_path: str = "people-detection.mp4",
        config_path: str = "auth_config.json",
        db_path: str | None = None,
        evidence_dir: str | None = None,
        auth_timeout_sec: float = 10.0,
    ):
        self.lab_id = lab_id
        self.broker_host = broker_host
        self.broker_port = broker_port
        self.auth_timeout_sec = auth_timeout_sec
        self.edge_api_port = int(os.getenv("EDGE_API_PORT", "8001"))
        self.edge_server = None
        self.edge_server_thread = None
        self.boot_ts = time.time()
        self.is_connected = False
        self.running = False
        self.lock = threading.RLock()

        base_data = "/app/data" if os.path.isdir("/app/data") else "."
        base_ev = evidence_dir or ("/app/evidence" if os.path.isdir("/app/evidence") else "evidence")

        self.buffer = OfflineBuffer(
            db_path or os.path.join(base_data, "buffer.db"),
            max_size_bytes=int(os.getenv("BUFFER_MAX_SIZE_BYTES", str(OfflineBuffer.DEFAULT_MAX_SIZE_BYTES))),
        )
        self.video = VideoMotionDetector(video_path=video_path, evidence_dir=base_ev)
        self.actuators = {"light_relay": False, "ventilation_relay": False, "barrier": "CLOSED", "siren_strobe": False}
        self.env_baselines = dict(self.DEFAULT_ENV_BASELINES)
        self.frozen_sensors: set[str] = set()
        self.sensors = self._default_sensors()
        self._presence_detection_times = {"motion_camera": None, "presence_pir": None}
        self._presence_hold_until = 0.0
        self._lockdown_siren_timer = None
        self._stopping = False

        self.machine = Machine(model=self, states=self.states, initial="BOOT", after_state_change="_on_state_change")
        self.machine.add_transition("system_ready", "BOOT", "DISARMED")
        self.machine.add_transition("arm_system", "DISARMED", "ARMED")
        self.machine.add_transition("detect_presence", "ARMED", "OCCUPIED")
        self.machine.add_transition("clear_presence", "OCCUPIED", "ARMED")
        self.machine.add_transition("auth_success", ["DISARMED", "ARMED", "OCCUPIED", "ALARM", "LOCKDOWN"], "DISARMED")
        self.machine.add_transition("auth_failed", ["DISARMED", "ARMED", "OCCUPIED", "ALARM"], "ALARM")
        self.machine.add_transition("auth_failed", "LOCKDOWN", "LOCKDOWN")
        self.machine.add_transition("trigger_lockdown", "*", "LOCKDOWN")
        self.machine.add_transition("reset_system", "*", "DISARMED")

        self.auth_in_progress = False
        self.current_rfid = None
        self.auth_timer = None
        self.failed_pin_attempts = 0
        self._load_auth(config_path)

        client_id = f"LabSentinel_{self.lab_id}_{int(self.boot_ts * 1000)}"
        self.client = mqtt.Client(client_id=client_id, clean_session=True)
        self.client.on_connect = self.on_connect
        self.client.on_disconnect = self.on_disconnect
        self.client.on_message = self.on_message

        self.system_ready()

    @staticmethod
    def _default_sensors() -> dict:
        return {
            "temperature": 22.0,
            "humidity": 45.0,
            "lights": 400.0,
            "noise": 45.0,
            "motion_camera": 0,
            "presence_pir": 0,
        }

    def _load_auth(self, config_path: str):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            self.whitelist = cfg.get("whitelist_rfid", {})
            self.pins_hashed = cfg.get("valid_pins_hashed", {})
            for uid, raw_pin in cfg.get("valid_pins", {}).items():
                self.pins_hashed.setdefault(uid, hash_pin(raw_pin))
        except FileNotFoundError:
            self.whitelist = {"A1:B2:C3:D4:E5": "Zaufany Pracownik1"}
            self.pins_hashed = {"A1:B2:C3:D4:E5": hash_pin("4321")}

    def _verify_pin(self, uid: str, entered_pin: str) -> bool:
        stored = self.pins_hashed.get(uid, "")
        if "$" not in stored or not entered_pin:
            return False
        salt, expected = stored.split("$", 1)
        return hmac.compare_digest(hash_pin(entered_pin, salt), f"{salt}${expected}")

    def _update_actuators(self):
        mapping = {
            "BOOT": {"light_relay": False, "ventilation_relay": False, "barrier": "CLOSED", "siren_strobe": False},
            "DISARMED": {"light_relay": True, "ventilation_relay": True, "barrier": "OPEN", "siren_strobe": False},
            "ARMED": {"light_relay": False, "ventilation_relay": False, "barrier": "CLOSED", "siren_strobe": False},
            "OCCUPIED": {"light_relay": True, "ventilation_relay": True, "barrier": "CLOSED", "siren_strobe": False},
            "ALARM": {"light_relay": True, "ventilation_relay": False, "barrier": "LOCKED", "siren_strobe": True},
            "LOCKDOWN": {"light_relay": False, "ventilation_relay": False, "barrier": "LOCKED", "siren_strobe": False},
        }
        self.actuators = mapping[self.state]

    def _sync_sensors_to_state(self):
        """Ustawia oczekiwane wartości lights/noise dla stanu; temperature i humidity zostają bez zmian."""
        profile = self.STATE_SENSOR_PROFILES[self.state]
        for key in ("lights", "noise"):
            self.frozen_sensors.discard(key)
            self.sensors[key] = profile[key][0]
        if self.state in ("DISARMED", "ARMED"):
            self.sensors["motion_camera"] = 0
            self.sensors["presence_pir"] = 0

    def _apply_passive_drift(self):
        """Pasywne lekkie wahania dla niezamrożonych czujników środowiskowych (bez losowania ruchu i awarii)."""
        for key, (step_std, max_dev) in self.ENV_DRIFT_CONFIG.items():
            if key in self.frozen_sensors or self.sensors.get(key) is None:
                continue
            base = self.env_baselines[key]
            nxt = self.sensors[key] + random.gauss(0.0, step_std)
            nxt = max(base - max_dev, min(base + max_dev, nxt))
            self.sensors[key] = round(nxt, 2)

        profile = self.STATE_SENSOR_PROFILES[self.state]
        for key in ("lights", "noise"):
            if key in self.frozen_sensors or self.sensors.get(key) is None:
                continue
            target, spread = profile[key]
            val = target if spread == 0.0 else max(0.0, random.gauss(target, spread))
            self.sensors[key] = round(val, 2)

    def generate_readings(self) -> dict:
        """Pobiera klatkę kamery i niezależny, symulowany sygnał czujnika PIR."""
        with self.lock:
            readings = dict(self.sensors)
        readings["motion_camera"] = self.video.read_motion()
        readings["presence_pir"] = int(random.random() < self.PIR_DETECTION_PROBABILITY)
        return readings

    def _publish_sensors(self):
        payload = {"timestamp": time.time(), **self.sensors}
        self._send(f"labs/{self.lab_id}/hardware/environment", payload, critical=False)

    def _apply_presence_hold(self, readings: dict) -> dict:
        with self.lock:
            if time.monotonic() < self._presence_hold_until:
                for sensor in ("motion_camera", "presence_pir"):
                    readings[sensor] = self.sensors[sensor]
            else:
                self._presence_hold_until = 0.0
            return readings

    def _render_lcd(self):
        net = "ONLINE" if self.is_connected else "OFFLINE"
        frozen = ",".join(sorted(self.frozen_sensors)) if self.frozen_sensors else "-"
        print(
            f"[LCD | {net}] STAN: {self.state} | BARIERA: {self.actuators['barrier']} | "
            f"LUX: {self.sensors['lights']} | dB: {self.sensors['noise']} | "
            f"T: {self.sensors['temperature']}°C | H: {self.sensors['humidity']}% | "
            f"CAM: {self.sensors['motion_camera']} | PIR: {self.sensors['presence_pir']} | FROZEN: {frozen}"
        )

    def _on_state_change(self):
        with self.lock:
            if self._lockdown_siren_timer:
                self._lockdown_siren_timer.cancel()
                self._lockdown_siren_timer = None
            if self.state != "OCCUPIED":
                self._presence_hold_until = 0.0
            self._presence_detection_times = {"motion_camera": None, "presence_pir": None}
            self._update_actuators()
            self._sync_sensors_to_state()
            if self.state == "LOCKDOWN":
                self.actuators["siren_strobe"] = True
                self.sensors["noise"] = self.LOCKDOWN_SIREN_NOISE_DB
            self._render_lcd()
            self._send(
                f"labs/{self.lab_id}/events/state",
                {"timestamp": time.time(), "state": self.state, "actuators": self.actuators},
                critical=True,
                retain=True,
            )
            self._publish_sensors()
            if self.state == "LOCKDOWN":
                self._lockdown_siren_timer = threading.Timer(
                    self.LOCKDOWN_SIREN_DURATION_SEC,
                    self._finish_lockdown_siren,
                )
                self._lockdown_siren_timer.daemon = True
                self._lockdown_siren_timer.start()
            if self.state == "ALARM":
                evidence = self.video.save_alarm_clip()
                self._send(
                    f"labs/{self.lab_id}/events/alarm",
                    {"timestamp": time.time(), "event": "ALARM_TRIGGERED", "state": self.state, "evidence": evidence},
                    critical=True,
                )

    def _finish_lockdown_siren(self):
        with self.lock:
            self._lockdown_siren_timer = None
            if self._stopping or self.state != "LOCKDOWN":
                return
            self.actuators["siren_strobe"] = False
            self.sensors["noise"] = self.STATE_SENSOR_PROFILES["LOCKDOWN"]["noise"][0]
            self._send(
                f"labs/{self.lab_id}/events/state",
                {
                    "timestamp": time.time(),
                    "state": self.state,
                    "actuators": self.actuators,
                    "event": "LOCKDOWN_SIREN_ENDED",
                },
                critical=True,
                retain=True,
            )
            self._publish_sensors()
            self._render_lcd()

    def _send(self, topic: str, payload_dict: dict, critical: bool = False, retain: bool = False):
        try:
            self.buffer.enqueue(topic, payload_dict, critical=critical, retain=retain)
        except BufferFullError as exc:
            print(f"[BUFFER] Nie zapisano wiadomości {topic}: {exc}")
            return None
        if self.is_connected:
            self.buffer.flush(self.client)

    def start_network(self):
        try:
            self.edge_server = ThreadingHTTPServer(("0.0.0.0", self.edge_api_port), EdgeApiHandler)
            self.edge_server.node = self
            self.edge_server_thread = threading.Thread(target=self.edge_server.serve_forever, daemon=True)
            self.edge_server_thread.start()
        except OSError as e:
            print(f"Lokalny interfejs API węzła nie wystartował ({e})")

        try:
            self.client.connect_async(self.broker_host, self.broker_port, 60)
            self.client.loop_start()
        except Exception as e:
            print(f"Tryb OFFLINE ({e})")

    def on_connect(self, client, userdata, flags, rc):
        if rc == 0:
            self.is_connected = True
            self.client.subscribe(f"labs/{self.lab_id}/control")
            self.client.subscribe(f"labs/{self.lab_id}/ingest/ack/#")
            self.buffer.reset_sent()
            self.buffer.flush(self.client)
            with self.lock:
                self._send(
                    f"labs/{self.lab_id}/events/state",
                    {"timestamp": time.time(), "state": self.state, "actuators": self.actuators},
                    critical=True,
                    retain=True,
                )
                self._publish_sensors()
                self._render_lcd()

    def on_disconnect(self, client, userdata, rc):
        self.is_connected = False
        self.buffer.reset_sent()
        self._render_lcd()

    def on_message(self, client, userdata, msg):
        try:
            data = json.loads(msg.payload.decode("utf-8"))
        except json.JSONDecodeError:
            return

        ack_prefix = f"labs/{self.lab_id}/ingest/ack/"
        if msg.topic.startswith(ack_prefix):
            message_id = msg.topic[len(ack_prefix):]
            self.buffer.acknowledge(message_id)
            return

        cmd_ts = data.get("timestamp")
        if cmd_ts is not None and float(cmd_ts) < (self.boot_ts - 1.0):
            return

        if msg.topic == f"labs/{self.lab_id}/control":
            self.handle_control_commands(data)

    def check_presence(self, data: dict) -> bool:
        now = time.monotonic()
        for sensor in self._presence_detection_times:
            if data.get(sensor) is None and sensor in data:
                self._presence_detection_times[sensor] = None
            elif data.get(sensor) == 1:
                self._presence_detection_times[sensor] = now

        return all(
            detected_at is not None and now - detected_at <= self.PRESENCE_FUSION_WINDOW_SEC
            for detected_at in self._presence_detection_times.values()
        )

    def _parse_sensor_patch(self, data: dict) -> dict:
        parsed = {}
        for key, val in data.items():
            if key not in self.SENSOR_KEYS:
                continue
            if val is None:
                parsed[key] = None
            elif isinstance(val, bool):
                raise ValueError(f"Nieprawidłowy typ bool dla '{key}'.")
            elif key in ("motion_camera", "presence_pir"):
                parsed[key] = 1 if int(val) else 0
            else:
                parsed[key] = round(float(val), 2)
        return parsed

    def process_sensor_data(self, data: dict, freeze: bool = True, freeze_keys: list[str] | None = None):
        with self.lock:
            parsed = self._parse_sensor_patch(data)
            self.sensors.update(parsed)

            for key, val in parsed.items():
                if key in ("motion_camera", "presence_pir"):
                    continue
                if freeze:
                    self.frozen_sensors.add(key)
                else:
                    self.frozen_sensors.discard(key)
                    if key in self.env_baselines and val is not None:
                        self.env_baselines[key] = val

            if freeze_keys:
                for key in freeze_keys:
                    if key not in self.SENSOR_KEYS:
                        raise ValueError(f"Nieznany czujnik w freeze_keys: {key}")
                    if key not in ("motion_camera", "presence_pir"):
                        self.frozen_sensors.add(key)

            if self.state == "ARMED" and self.check_presence(parsed):
                self.detect_presence()
            elif self.state == "OCCUPIED" and all(
                self.sensors.get(sensor) == 0 for sensor in ("motion_camera", "presence_pir")
            ):
                self.clear_presence()
            else:
                self._publish_sensors()
                self._render_lcd()

    def handle_rfid(self, uid: str):
        with self.lock:
            valid = (not self.auth_in_progress) and (uid in self.whitelist)
            self._send(f"labs/{self.lab_id}/hardware/rfid", {"timestamp": time.time(), "uid": uid, "valid": valid}, critical=True)
            if not valid:
                self.auth_failed()
                return
            self.auth_in_progress = True
            self.current_rfid = uid
            self.auth_timer = threading.Timer(self.auth_timeout_sec, self.auth_timeout)
            self.auth_timer.daemon = True
            self.auth_timer.start()

    def handle_pin(self, pin: str):
        with self.lock:
            if not self.auth_in_progress:
                return
            if self.auth_timer:
                self.auth_timer.cancel()

            try:
                ok = self._verify_pin(self.current_rfid, pin)
                self._send(f"labs/{self.lab_id}/hardware/pin", {"timestamp": time.time(), "success": ok}, critical=True)
                if ok:
                    self.failed_pin_attempts = 0
                    self.auth_success()
                else:
                    self.failed_pin_attempts += 1
                    if self.failed_pin_attempts >= self.MAX_FAILED_PIN_ATTEMPTS:
                        self.trigger_lockdown()
                    else:
                        self.auth_failed()
            finally:
                self.auth_in_progress = False
                self.current_rfid = None

    def auth_timeout(self):
        with self.lock:
            if self.auth_in_progress:
                self.auth_in_progress = False
                self.current_rfid = None
                self.auth_failed()

    def _clear_auth_session(self):
        if self.auth_timer:
            self.auth_timer.cancel()
        self.auth_in_progress = False
        self.current_rfid = None

    def handle_control_commands(self, data: dict, respond_via_mqtt: bool = True):
        with self.lock:
            action = data.get("action")
            status = "success"
            error_msg = None

            if action == "LOCKDOWN":
                self._clear_auth_session()
                self.trigger_lockdown()
            elif action == "RESET":
                self._clear_auth_session()
                self._presence_hold_until = 0.0
                self.frozen_sensors.clear()
                self.env_baselines = dict(self.DEFAULT_ENV_BASELINES)
                self.sensors = self._default_sensors()
                self.reset_system()
            elif action == "ARM" and self.state == "DISARMED":
                self.arm_system()
            elif action == "RFID":
                self.handle_rfid(data.get("uid", ""))
            elif action == "PIN":
                self.handle_pin(data.get("pin", ""))
            elif action == "SET_SENSORS":
                patch = data.get("sensors") or {}
                freeze_keys = data.get("freeze_keys")
                if not isinstance(patch, dict) or (not patch and not freeze_keys):
                    status = "error"
                    error_msg = "Podaj słownik 'sensors' i/lub listę 'freeze_keys'."
                else:
                    presence_hold_sec = data.get("presence_hold_sec")
                    if presence_hold_sec is not None:
                        try:
                            if isinstance(presence_hold_sec, bool):
                                raise ValueError("Czas utrzymania musi być liczbą sekund.")
                            presence_hold_sec = float(presence_hold_sec)
                            if not 0 < presence_hold_sec <= 30 or any(
                                patch.get(sensor) != 1 for sensor in ("motion_camera", "presence_pir")
                            ):
                                raise ValueError("Czas utrzymania wymaga obu sygnałów ruchu i musi wynosić maksymalnie 30 s.")
                        except (TypeError, ValueError) as e:
                            status = "error"
                            error_msg = f"Nieprawidłowy czas utrzymania obecności: {e}"

                    if status == "success":
                        try:
                            self.process_sensor_data(
                                patch,
                                freeze=bool(data.get("freeze", True)),
                                freeze_keys=freeze_keys,
                            )
                            if presence_hold_sec is not None:
                                self._presence_hold_until = time.monotonic() + presence_hold_sec
                            elif {"motion_camera", "presence_pir"}.intersection(patch):
                                self._presence_hold_until = 0.0
                        except (TypeError, ValueError) as e:
                            status = "error"
                            error_msg = f"Nieprawidłowa wartość czujnika: {e}"
            elif action == "RESET_SENSORS":
                self._presence_hold_until = 0.0
                self.frozen_sensors.clear()
                self.env_baselines = dict(self.DEFAULT_ENV_BASELINES)
                self.sensors["motion_camera"] = 0
                self.sensors["presence_pir"] = 0
                self._sync_sensors_to_state()
                self._publish_sensors()
                self._render_lcd()

            cmd_id = data.get("cmd_id")
            if cmd_id:
                ack_payload = {
                    "timestamp": time.time(),
                    "status": status,
                    "state": self.state,
                    "sensors": dict(self.sensors),
                    "frozen_sensors": sorted(self.frozen_sensors),
                    "cmd_id": cmd_id,
                }
                if error_msg:
                    ack_payload["error"] = error_msg
                if respond_via_mqtt:
                    self._send(f"labs/{self.lab_id}/response/{cmd_id}", ack_payload, critical=True)
                return ack_payload
            return None

    def start_sensor_loop(self, interval_sec: float = 2.0):
        """Cyklicznie odczytuje kamerę, symuluje PIR i publikuje czujniki środowiskowe."""
        self.running = True

        def _loop():
            while self.running:
                time.sleep(interval_sec)
                if not self.running:
                    break
                readings = self.generate_readings()
                with self.lock:
                    readings = self._apply_presence_hold(readings)
                    self._apply_passive_drift()
                    self.process_sensor_data({
                        "motion_camera": readings["motion_camera"],
                        "presence_pir": readings["presence_pir"],
                    })

        threading.Thread(target=_loop, daemon=True).start()

    def stop(self):
        with self.lock:
            self.running = False
            self._stopping = True
            if self._lockdown_siren_timer:
                self._lockdown_siren_timer.cancel()
                self._lockdown_siren_timer = None
            self._clear_auth_session()
        if self.edge_server:
            self.edge_server.shutdown()
            self.edge_server.server_close()
            self.edge_server = None
        self.video.release()
        try:
            self.client.loop_stop()
            self.client.disconnect()
        except Exception:
            pass
        self.buffer.close()


if __name__ == "__main__":
    node = LabSentinelNode(
        lab_id=os.getenv("LAB_ID", "lab_01"),
        broker_host=os.getenv("MQTT_HOST", "localhost"),
        broker_port=int(os.getenv("MQTT_PORT", "8883")),
        video_path="people-detection.mp4",
    )
    if os.getenv("MQTT_USER"):
        node.client.username_pw_set(os.getenv("MQTT_USER"), os.getenv("MQTT_PASS", ""))

    ca_cert = os.getenv("MQTT_CA_CERT", "/app/certs/ca.crt")
    if os.path.exists(ca_cert):
        node.client.tls_set(ca_certs=ca_cert)

    stop_event = threading.Event()

    def _handle_shutdown(signum, _frame):
        print(f"Otrzymano sygnał zatrzymania ({signum}) — czyste zamykanie węzła...")
        stop_event.set()

    signal.signal(signal.SIGINT, _handle_shutdown)
    signal.signal(signal.SIGTERM, _handle_shutdown)

    node.start_network()
    node.start_sensor_loop(interval_sec=2.0)

    try:
        while not stop_event.is_set():
            stop_event.wait(1.0)
    finally:
        node.stop()
