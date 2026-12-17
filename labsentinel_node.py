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
import cv2
import paho.mqtt.client as mqtt
from transitions import Machine


def hash_pin(pin: str, salt: str = "labsentinel_v1") -> str:
    digest = hashlib.sha256(f"{salt}:{pin}".encode("utf-8")).hexdigest()
    return f"{salt}${digest}"


class VideoMotionDetector:
    """Detekcja ruchu z pliku MP4 + zapis klipu dowodowego z hashem SHA-256 w stanie ALARM."""

    def __init__(self, video_path="people-detection.mp4", buffer_frames=45, evidence_dir="evidence"):
        self.evidence_dir = evidence_dir
        os.makedirs(self.evidence_dir, exist_ok=True)
        self.cap = cv2.VideoCapture(video_path)
        fps = self.cap.get(cv2.CAP_PROP_FPS) if self.cap.isOpened() else 15.0
        self.fps = fps if 1.0 <= fps <= 120.0 else 15.0
        total_frames = int(self.cap.get(cv2.CAP_PROP_FRAME_COUNT)) if self.cap.isOpened() else 0
        # Dla realnych nagrań skaczemy co ~0.25 s; dla krótkich klipów testowych (<=20 klatek) czytamy co 1 klatkę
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
        with self.lock:
            frame = self._next_frame()
            if frame is None:
                return 0
            self.frame_buffer.append(frame.copy())
            if random.random() < 0.05:
                return None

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
        print(f"🎥 [ALARM WIDEO] {filepath} | SHA-256: {digest[:16]}...")
        return {"evidence_file": filepath, "sha256": digest, "frames": len(frames)}

    def release(self):
        with self.lock:
            if self.cap.isOpened():
                self.cap.release()


class OfflineBuffer:
    """Lokalny bufor SQLite: min. 500 wpisów telemetrii (limit 1000) + komplet zdarzeń krytycznych."""

    def __init__(self, db_path: str, max_telemetry: int = 1000):
        self.max_telemetry = max_telemetry
        self.lock = threading.Lock()
        self.db = sqlite3.connect(db_path, timeout=10.0, check_same_thread=False)
        with self.lock:
            self.db.execute("CREATE TABLE IF NOT EXISTS telemetry (id INTEGER PRIMARY KEY AUTOINCREMENT, topic TEXT, payload TEXT)")
            self.db.execute("CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, topic TEXT, payload TEXT)")
            self.db.commit()

    def enqueue(self, topic: str, payload_dict: dict, critical: bool = False):
        payload_json = json.dumps(payload_dict)
        with self.lock:
            if critical:
                self.db.execute("INSERT INTO events(topic, payload) VALUES (?, ?)", (topic, payload_json))
            else:
                self.db.execute("INSERT INTO telemetry(topic, payload) VALUES (?, ?)", (topic, payload_json))
                self.db.execute(
                    "DELETE FROM telemetry WHERE id NOT IN (SELECT id FROM telemetry ORDER BY id DESC LIMIT ?)",
                    (self.max_telemetry,),
                )
            self.db.commit()

    def flush(self, client: mqtt.Client):
        with self.lock:
            cur = self.db.cursor()
            for table, qos in (("events", 1), ("telemetry", 0)):
                rows = cur.execute(f"SELECT id, topic, payload FROM {table} ORDER BY id ASC").fetchall()
                for row_id, topic, payload in rows:
                    if client.publish(topic, payload, qos=qos).rc == mqtt.MQTT_ERR_SUCCESS:
                        cur.execute(f"DELETE FROM {table} WHERE id = ?", (row_id,))
            self.db.commit()

    def counts(self) -> dict:
        with self.lock:
            t = self.db.execute("SELECT COUNT(*) FROM telemetry").fetchone()[0]
            e = self.db.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        return {"telemetry": t, "events": e}

    def close(self):
        with self.lock:
            try:
                self.db.close()
            except Exception:
                pass


class LabSentinelNode:
    states = ["BOOT", "DISARMED", "ARMED", "OCCUPIED", "ALARM", "LOCKDOWN"]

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
        self.boot_ts = time.time()
        self.is_connected = False
        self.running = False
        self.lock = threading.RLock()

        base_data = "/app/data" if os.path.isdir("/app/data") else "."
        base_ev = evidence_dir or ("/app/evidence" if os.path.isdir("/app/evidence") else "evidence")

        self.buffer = OfflineBuffer(db_path or os.path.join(base_data, "buffer.db"))
        self.video = VideoMotionDetector(video_path=video_path, evidence_dir=base_ev)
        self.actuators = {"light_relay": False, "ventilation_relay": False, "barrier": "CLOSED", "siren_strobe": False}

        self.machine = Machine(model=self, states=self.states, initial="BOOT", after_state_change="_on_state_change")
        self.machine.add_transition("system_ready", "BOOT", "DISARMED")
        self.machine.add_transition("arm_system", "DISARMED", "ARMED")
        self.machine.add_transition("detect_presence", "ARMED", "OCCUPIED")
        self.machine.add_transition("auth_success", ["DISARMED", "ARMED", "OCCUPIED", "ALARM", "LOCKDOWN"], "DISARMED")
        self.machine.add_transition("auth_failed", ["DISARMED", "ARMED", "OCCUPIED", "ALARM"], "ALARM")
        self.machine.add_transition("auth_failed", "LOCKDOWN", "LOCKDOWN")
        self.machine.add_transition("trigger_lockdown", "*", "LOCKDOWN")
        self.machine.add_transition("reset_system", "*", "DISARMED")

        self.auth_in_progress = False
        self.current_rfid = None
        self.auth_timer = None
        self._load_auth(config_path)

        # Unikalny client_id + clean_session=True zapobiega konfliktom sesji przy wielokrotnym uruchamianiu
        client_id = f"LabSentinel_{self.lab_id}_{int(self.boot_ts * 1000)}"
        self.client = mqtt.Client(client_id=client_id, clean_session=True)
        self.client.on_connect = self.on_connect
        self.client.on_disconnect = self.on_disconnect
        self.client.on_message = self.on_message

        self.system_ready()

    def _load_auth(self, config_path: str):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            self.whitelist = cfg.get("whitelist_rfid", {})
            self.pins_hashed = cfg.get("valid_pins_hashed", {})
            # Obsługa ewentualnego starszego formatu valid_pins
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
            "LOCKDOWN": {"light_relay": False, "ventilation_relay": False, "barrier": "LOCKED", "siren_strobe": True},
        }
        self.actuators = mapping[self.state]

    def _render_lcd(self):
        net = "ONLINE" if self.is_connected else "OFFLINE"
        print(f"[LCD | {net}] STAN: {self.state} | BARIERA: {self.actuators['barrier']} | SYRENA: {self.actuators['siren_strobe']}")

    def _on_state_change(self):
        self._update_actuators()
        self._render_lcd()
        self._send(
            f"labs/{self.lab_id}/events/state",
            {"timestamp": time.time(), "state": self.state, "actuators": self.actuators},
            critical=True,
            retain=True,
        )
        if self.state == "ALARM":
            evidence = self.video.save_alarm_clip()
            self._send(
                f"labs/{self.lab_id}/events/alarm",
                {"timestamp": time.time(), "event": "ALARM_TRIGGERED", "state": self.state, "evidence": evidence},
                critical=True,
            )

    def _send(self, topic: str, payload_dict: dict, critical: bool = False, retain: bool = False):
        if self.is_connected:
            info = self.client.publish(topic, json.dumps(payload_dict), qos=1 if critical else 0, retain=retain)
            if info.rc != mqtt.MQTT_ERR_SUCCESS:
                self.buffer.enqueue(topic, payload_dict, critical=critical)
        else:
            self.buffer.enqueue(topic, payload_dict, critical=critical)

    def start_network(self):
        try:
            self.client.connect_async(self.broker_host, self.broker_port, 60)
            self.client.loop_start()
        except Exception as e:
            print(f"Tryb OFFLINE ({e})")

    def on_connect(self, client, userdata, flags, rc):
        if rc == 0:
            self.is_connected = True
            self.client.subscribe(f"labs/{self.lab_id}/control")
            self.buffer.flush(self.client)
            # Natychmiast nadpisuje ewentualny zaległy stan ALARM/LOCKDOWN w brokerze MQTT
            self._send(
                f"labs/{self.lab_id}/events/state",
                {"timestamp": time.time(), "state": self.state, "actuators": self.actuators},
                critical=True,
                retain=True,
            )
            self._render_lcd()

    def on_disconnect(self, client, userdata, rc):
        self.is_connected = False
        self._render_lcd()

    def on_message(self, client, userdata, msg):
        try:
            data = json.loads(msg.payload.decode("utf-8"))
        except json.JSONDecodeError:
            return

        # Ignoruj przeterminowane komendy wysłane przed bieżącym uruchomieniem węzła
        cmd_ts = data.get("timestamp")
        if cmd_ts is not None and float(cmd_ts) < (self.boot_ts - 1.0):
            return

        if msg.topic == f"labs/{self.lab_id}/control":
            self.handle_control_commands(data)

    def _fault(self, fn):
        return None if random.random() < 0.05 else fn()

    def generate_readings(self) -> dict:
        return {
            "timestamp": time.time(),
            "temperature": self._fault(lambda: round(random.gauss(22.0, 0.5), 2)),
            "humidity": self._fault(lambda: round(random.gauss(45.0, 1.0), 2)),
            "lights": self._fault(lambda: round(random.gauss(400.0, 5.0), 2)),
            "noise": self._fault(lambda: round(random.gauss(50.0, 5.0), 2)),
            "motion_camera": self.video.read_motion(),
            "presence_pir": self._fault(lambda: 1 if random.random() < 0.1 else 0),
        }

    def check_presence(self, data: dict) -> bool:
        return data.get("motion_camera") == 1 and data.get("presence_pir") == 1

    def process_sensor_data(self, data: dict):
        with self.lock:
            payload = {"timestamp": time.time(), **data}
            self._send(f"labs/{self.lab_id}/hardware/environment", payload, critical=False)
            if self.state == "ARMED" and self.check_presence(data):
                self.detect_presence()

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
                    self.auth_success()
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

    def handle_control_commands(self, data: dict):
        with self.lock:
            action = data.get("action")
            if action == "LOCKDOWN":
                self._clear_auth_session()
                self.trigger_lockdown()
            elif action == "RESET":
                self._clear_auth_session()
                self.reset_system()
            elif action == "ARM" and self.state == "DISARMED":
                self.arm_system()
            elif action == "RFID":
                self.handle_rfid(data.get("uid", ""))
            elif action == "PIN":
                self.handle_pin(data.get("pin", ""))

            cmd_id = data.get("cmd_id")
            if cmd_id:
                self._send(
                    f"labs/{self.lab_id}/response/{cmd_id}",
                    {"timestamp": time.time(), "status": "success", "state": self.state, "cmd_id": cmd_id},
                    critical=True,
                )

    def start_sensor_loop(self, interval_sec: float = 2.0):
        self.running = True

        def _loop():
            while self.running:
                self.process_sensor_data(self.generate_readings())
                time.sleep(interval_sec)

        threading.Thread(target=_loop, daemon=True).start()

    def stop(self):
        with self.lock:
            self.running = False
            self._clear_auth_session()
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
