import asyncio
from contextlib import asynccontextmanager
import json
import math
import os
import time
import uuid
from typing import Literal
import httpx

import cv2
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from influxdb_client import InfluxDBClient, Point, WritePrecision
from influxdb_client.client.write_api import SYNCHRONOUS
import paho.mqtt.client as mqtt
from pydantic import BaseModel, Field

MQTT_HOST = os.getenv("MQTT_HOST", "mqtt")
MQTT_PORT = int(os.getenv("MQTT_PORT", "8883"))
MQTT_USER = os.getenv("MQTT_USER", "backend_api")
MQTT_PASS = os.getenv("MQTT_PASS", "api_secret_pass")
MQTT_CA_CERT = os.getenv("MQTT_CA_CERT", "/app/certs/ca.crt")

INFLUX_URL = os.getenv("INFLUXDB_URL", "http://influxdb:8086")
INFLUX_TOKEN = os.getenv("INFLUXDB_TOKEN", "labsentinel-super-secret-token")
INFLUX_ORG = os.getenv("INFLUXDB_ORG", "labsentinel_org")
INFLUX_BUCKET = os.getenv("INFLUXDB_BUCKET", "telemetry")
VIDEO_ANALYSIS_PATH = os.getenv(
    "VIDEO_ANALYSIS_PATH",
    os.path.join(os.path.dirname(__file__), "people-detection.mp4"),
)

ALLOWED_SENSOR_KEYS = {"temperature", "humidity", "lights", "noise", "motion_camera", "presence_pir"}
SCENARIO_CATALOG = {
    "auth_2fa_ok": {"name": "Poprawna autoryzacja 2FA", "group": "auth"},
    "arm_cycle": {"name": "Uzbrojenie strefy (ARM)", "group": "auth"},
    "full_e2e": {"name": "Pełny cykl E2E (ALARM -> 2FA -> ARM)", "group": "auth"},
    "watch_occupied": {"name": "Pełny cykl ARMED -> OCCUPIED -> ARMED", "group": "auth"},
    "unknown_rfid": {"name": "Nieznana karta RFID", "group": "alarm"},
    "wrong_pin": {"name": "Błędny kod PIN", "group": "alarm"},
    "duplicate_rfid": {"name": "Duplikat skanu RFID", "group": "alarm"},
    "pin_timeout": {"name": "Timeout wpisania PIN-u", "group": "alarm"},
    "lockdown_trigger": {"name": "Blokada krytyczna (LOCKDOWN)", "group": "security"},
    "lockdown_resilience": {"name": "Odporność stanu LOCKDOWN", "group": "security"},
    "pin_without_rfid": {"name": "PIN bez karty RFID", "group": "security"},
    "sla_latency": {"name": "Test opóźnień ACK / SLA", "group": "security"},
    "remote_reset": {"name": "Komenda zdalna RESET", "group": "security"},
    "video_motion_analysis": {"name": "Analiza ruchu całego nagrania", "group": "security"},
}

latest_status: dict[str, dict] = {}
alarm_history: list[dict] = []
pending_commands: dict[str, asyncio.Future] = {}
scenario_catalog_labs: set[str] = set()
main_loop: asyncio.AbstractEventLoop | None = None

influx_client = InfluxDBClient(url=INFLUX_URL, token=INFLUX_TOKEN, org=INFLUX_ORG)
write_api = influx_client.write_api(write_options=SYNCHRONOUS)

mqtt_client = mqtt.Client(client_id="LabSentinel_Backend_API")
mqtt_client.username_pw_set(MQTT_USER, MQTT_PASS)


def save_to_influx(measurement: str, lab_id: str, ts: float, fields: dict, tags: dict | None = None) -> bool:
    point = Point(measurement).tag("lab_id", lab_id).time(int(ts * 1000), WritePrecision.MS)
    for k, v in (tags or {}).items():
        point.tag(k, str(v))
    added = False
    for k, v in fields.items():
        if v is not None:
            point.field(k, float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else str(v))
            added = True
    if added:
        try:
            write_api.write(bucket=INFLUX_BUCKET, org=INFLUX_ORG, record=point)
            return True
        except Exception as e:
            print(f"[INFLUX] Błąd zapisu: {e}")
    return False


def acknowledge_edge_message(client, lab_id: str, message_id: str):
    try:
        if uuid.UUID(hex=message_id).hex != message_id:
            return
    except (AttributeError, TypeError, ValueError):
        return
    payload = json.dumps({"timestamp": time.time(), "message_id": message_id})
    client.publish(f"labs/{lab_id}/ingest/ack/{message_id}", payload, qos=1)


def register_scenario_catalog(lab_id: str = "lab_01") -> bool:
    points = []
    timestamp = int(time.time() * 1000)
    for scenario_id, scenario in SCENARIO_CATALOG.items():
        points.append(
            Point("scenario_catalog")
            .tag("lab_id", lab_id)
            .tag("scenario_id", scenario_id)
            .tag("scenario_name", scenario["name"])
            .tag("scenario_group", scenario["group"])
            .time(timestamp, WritePrecision.MS)
            .field("available", True)
        )
    try:
        write_api.write(bucket=INFLUX_BUCKET, org=INFLUX_ORG, record=points)
        scenario_catalog_labs.add(lab_id)
        return True
    except Exception as e:
        print(f"[INFLUX] Nie udało się zarejestrować katalogu scenariuszy: {e}")
        return False


def analyze_video_motion(video_path: str) -> dict:
    if not os.path.isfile(video_path):
        raise FileNotFoundError("Nie znaleziono pliku people-detection.mp4.")

    capture = cv2.VideoCapture(video_path)
    if not capture.isOpened():
        capture.release()
        raise ValueError("Nie można otworzyć pliku wideo do analizy.")

    fps = float(capture.get(cv2.CAP_PROP_FPS))
    if not 0 < fps <= 240:
        capture.release()
        raise ValueError("Plik wideo nie udostępnia prawidłowej liczby klatek na sekundę.")

    intervals = []
    previous_frame = None
    interval_start = None
    frame_index = 0
    motion_frames = 0

    try:
        while True:
            ok, frame = capture.read()
            if not ok:
                break

            height, width = frame.shape[:2]
            scale = 320.0 / max(width, 1)
            resized = cv2.resize(frame, (320, max(1, int(height * scale))))
            gray = cv2.GaussianBlur(cv2.cvtColor(resized, cv2.COLOR_BGR2GRAY), (15, 15), 0)
            detected = False
            if previous_frame is not None:
                delta = cv2.absdiff(previous_frame, gray)
                threshold = cv2.threshold(delta, 20, 255, cv2.THRESH_BINARY)[1]
                detected = cv2.countNonZero(threshold) > 250

            if detected:
                motion_frames += 1
                if interval_start is None:
                    interval_start = frame_index
            elif interval_start is not None:
                end_frame = frame_index - 1
                intervals.append({
                    "start_frame": interval_start,
                    "end_frame": end_frame,
                    "start_s": interval_start / fps,
                    "end_s": end_frame / fps,
                    "frame_count": end_frame - interval_start + 1,
                })
                interval_start = None

            previous_frame = gray
            frame_index += 1
    finally:
        capture.release()

    if frame_index == 0:
        raise ValueError("Plik wideo nie zawiera klatek do analizy.")

    if interval_start is not None:
        end_frame = frame_index - 1
        intervals.append({
            "start_frame": interval_start,
            "end_frame": end_frame,
            "start_s": interval_start / fps,
            "end_s": end_frame / fps,
            "frame_count": end_frame - interval_start + 1,
        })

    return {
        "video": os.path.basename(video_path),
        "fps": fps,
        "frame_count": frame_index,
        "duration_s": frame_index / fps,
        "motion_frames": motion_frames,
        "motion_ratio_pct": motion_frames * 100.0 / frame_index,
        "intervals": intervals,
    }


def store_video_motion_analysis(
    analysis: dict,
    lab_id: str = "lab_01",
    analysis_id: str | None = None,
    analyzed_at: float | None = None,
) -> str:
    analysis_id = analysis_id or str(uuid.uuid4())
    analyzed_at = time.time() if analyzed_at is None else analyzed_at
    fps = float(analysis["fps"])
    frame_count = int(analysis["frame_count"])
    intervals = analysis["intervals"]
    transitions = {0: 0}

    for interval in intervals:
        transitions[int(interval["start_frame"])] = 1
        end_frame = int(interval["end_frame"])
        if end_frame + 1 < frame_count:
            transitions[end_frame + 1] = 0

    last_frame = frame_count - 1
    if last_frame not in transitions:
        transitions[last_frame] = int(any(
            int(interval["start_frame"]) <= last_frame <= int(interval["end_frame"])
            for interval in intervals
        ))

    video_start = analyzed_at - float(analysis["duration_s"])
    points = []
    for frame_index, motion in sorted(transitions.items()):
        elapsed_s = frame_index / fps
        points.append(
            Point("video_motion")
            .tag("lab_id", lab_id)
            .tag("analysis_id", analysis_id)
            .tag("video", analysis["video"])
            .time(round((video_start + elapsed_s) * 1000), WritePrecision.MS)
            .field("motion", motion)
            .field("frame_index", frame_index)
            .field("elapsed_s", elapsed_s)
        )

    for interval_index, interval in enumerate(intervals):
        points.append(
            Point("video_motion_intervals")
            .tag("lab_id", lab_id)
            .tag("analysis_id", analysis_id)
            .tag("video", analysis["video"])
            .tag("interval_index", str(interval_index + 1))
            .time(int(analyzed_at * 1000), WritePrecision.MS)
            .field("start_frame", int(interval["start_frame"]))
            .field("end_frame", int(interval["end_frame"]))
            .field("start_s", float(interval["start_s"]))
            .field("end_s", float(interval["end_s"]))
            .field("frame_count", int(interval["frame_count"]))
        )

    write_api.write(bucket=INFLUX_BUCKET, org=INFLUX_ORG, record=points)
    return analysis_id


def on_connect(client, userdata, flags, rc):
    if rc == 0:
        client.subscribe("labs/+/hardware/#")
        client.subscribe("labs/+/events/#")
        client.subscribe("labs/+/response/+")


def on_message(client, userdata, msg):
    parts = msg.topic.split("/")
    if len(parts) < 4:
        return
    lab_id, category, subtopic = parts[1], parts[2], parts[3]

    try:
        payload = json.loads(msg.payload.decode("utf-8"))
    except json.JSONDecodeError:
        return

    status = latest_status.setdefault(lab_id, {"state": "UNKNOWN", "actuators": {}, "sensors": {}, "last_seen": None})
    status["last_seen"] = time.time()
    ts = payload.get("timestamp", time.time())
    message_id = payload.pop("_message_id", None)

    if category == "response":
        fut = pending_commands.pop(subtopic, None)
        if fut and not fut.done() and main_loop:
            main_loop.call_soon_threadsafe(fut.set_result, payload)
        if message_id:
            acknowledge_edge_message(client, lab_id, message_id)
    elif category == "hardware" and subtopic == "environment":
        status["sensors"] = payload
        fields = {k: payload.get(k) for k in ("temperature", "humidity", "lights", "noise", "motion_camera", "presence_pir")}
        if save_to_influx("environment", lab_id, ts, fields) and message_id:
            acknowledge_edge_message(client, lab_id, message_id)
    elif category == "hardware" and subtopic == "rfid":
        saved = save_to_influx(
            "security_events",
            lab_id,
            ts,
            {"valid": payload.get("valid")},
            tags={"event_type": "RFID"},
        )
        if saved and message_id:
            acknowledge_edge_message(client, lab_id, message_id)
    elif category == "hardware" and subtopic == "pin":
        saved = save_to_influx(
            "security_events",
            lab_id,
            ts,
            {"success": payload.get("success")},
            tags={"event_type": "PIN"},
        )
        if saved and message_id:
            acknowledge_edge_message(client, lab_id, message_id)
    elif category == "events" and subtopic == "state":
        status["state"] = payload.get("state", status["state"])
        status["actuators"] = payload.get("actuators", status["actuators"])
        saved = save_to_influx(
            "security_events", lab_id, ts, {"state": status["state"]}, tags={"event_type": "STATE"}
        )
        if saved and message_id:
            acknowledge_edge_message(client, lab_id, message_id)
    elif category == "events" and subtopic == "alarm":
        status["state"] = "ALARM"
        alarm_history.append({"lab_id": lab_id, **payload})
        del alarm_history[:-50]
        ev = payload.get("evidence") or {}
        saved = save_to_influx(
            "security_events",
            lab_id,
            ts,
            {"state": "ALARM", "sha256": ev.get("sha256", ""), "file": ev.get("evidence_file", "")},
            tags={"event_type": "ALARM"},
        )
        if saved and message_id:
            acknowledge_edge_message(client, lab_id, message_id)


@asynccontextmanager
async def lifespan(app: FastAPI):
    global main_loop
    main_loop = asyncio.get_running_loop()
    for attempt in range(5):
        if register_scenario_catalog():
            break
        if attempt < 4:
            await asyncio.sleep(2)
    if os.path.exists(MQTT_CA_CERT):
        mqtt_client.tls_set(ca_certs=MQTT_CA_CERT)
    mqtt_client.on_connect = on_connect
    mqtt_client.on_message = on_message
    mqtt_client.connect_async(MQTT_HOST, MQTT_PORT, 60)
    mqtt_client.loop_start()
    yield
    mqtt_client.loop_stop()
    mqtt_client.disconnect()
    influx_client.close()


app = FastAPI(title="LabSentinel API", lifespan=lifespan)


class CommandRequest(BaseModel):
    lab_id: str = "lab_01"
    action: str = Field(..., pattern="^(ARM|LOCKDOWN|RESET|RFID|PIN|SET_SENSORS|RESET_SENSORS)$")
    uid: str | None = None
    pin: str | None = None
    sensors: dict[str, float | int | None] | None = None
    freeze: bool = True
    freeze_keys: list[str] | None = None
    presence_hold_sec: float | None = Field(default=None, gt=0, le=30)
    timeout_sec: float = Field(default=2.0, ge=0.1, le=10.0)


class ScenarioRunRequest(BaseModel):
    lab_id: str = Field(default="lab_01", pattern="^[A-Za-z0-9_-]{1,64}$")
    scenario_id: str = Field(..., pattern="^[a-z0-9_]{1,64}$")
    run_id: str = Field(..., pattern="^[A-Za-z0-9_-]{1,96}$")
    status: Literal["STARTED", "PASS", "FAIL", "INFO", "CANCELLED", "ERROR"]
    duration_ms: float | None = Field(default=None, ge=0)


class ScenarioEnvironmentRequest(BaseModel):
    lab_id: str = Field(default="lab_01", pattern="^[A-Za-z0-9_-]{1,64}$")
    scenario_id: str = Field(..., pattern="^[a-z0-9_]{1,64}$")
    sample_type: Literal["test", "restore"]
    sensors: dict[str, float]


@app.get("/", include_in_schema=False)
def serve_frontend():
    return FileResponse(
        os.path.join(os.path.dirname(__file__), "index.html"),
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
        },
    )


@app.get("/api/health")
async def health():
    return {"status": "ok", "mqtt_connected": mqtt_client.is_connected()}


@app.get("/api/status/{lab_id}")
async def status(lab_id: str = "lab_01"):
    if not mqtt_client.is_connected():
        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                response = await client.get(
                    f"{EDGE_API_URL}/status",
                    headers={"Authorization": f"Bearer {EDGE_API_TOKEN}"},
                )
            response.raise_for_status()
            edge_status = response.json()
            if edge_status.get("lab_id") == lab_id:
                return {"online": False, **edge_status}
        except (httpx.HTTPError, ValueError):
            pass

    info = latest_status.get(lab_id)
    if not info:
        return {"lab_id": lab_id, "online": False, "state": "NO_DATA", "sensors": {}, "actuators": {}}
    last_seen = info.get("last_seen")
    is_online = bool(last_seen and (time.time() - last_seen) < 10.0)
    return {"lab_id": lab_id, "online": is_online, **info}


@app.get("/api/alarms")
async def alarms():
    return {"alarms": list(reversed(alarm_history))}


@app.get("/api/video-motion-analysis")
async def video_motion_analysis():
    try:
        analysis = await asyncio.to_thread(analyze_video_motion, VIDEO_ANALYSIS_PATH)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    try:
        analysis["analysis_id"] = await asyncio.to_thread(store_video_motion_analysis, analysis)
    except Exception as e:
        print(f"[INFLUX] Nie udało się zapisać analizy ruchu wideo: {e}")
        raise HTTPException(status_code=503, detail="Nie udało się zapisać analizy ruchu w InfluxDB.")
    return analysis


@app.post("/api/scenario-runs")
async def record_scenario_run(run: ScenarioRunRequest):
    scenario = SCENARIO_CATALOG.get(run.scenario_id)
    if not scenario:
        raise HTTPException(status_code=400, detail="Nieznany identyfikator scenariusza.")
    if run.lab_id not in scenario_catalog_labs and not register_scenario_catalog(run.lab_id):
        raise HTTPException(status_code=503, detail="Nie udało się zarejestrować katalogu scenariuszy w InfluxDB.")

    fields = {"status": run.status}
    if run.duration_ms is not None:
        fields["duration_ms"] = run.duration_ms
    saved = save_to_influx(
        "scenario_runs",
        run.lab_id,
        time.time(),
        fields,
        tags={
            "scenario_id": run.scenario_id,
            "scenario_name": scenario["name"],
            "scenario_group": scenario["group"],
            "run_id": run.run_id,
        },
    )
    if not saved:
        raise HTTPException(status_code=503, detail="Nie udało się zapisać przebiegu scenariusza w InfluxDB.")
    return {"status": "recorded", "scenario_id": run.scenario_id}


@app.post("/api/scenario-environment")
async def record_scenario_environment(sample: ScenarioEnvironmentRequest):
    scenario = SCENARIO_CATALOG.get(sample.scenario_id)
    if not scenario:
        raise HTTPException(status_code=400, detail="Nieznany identyfikator scenariusza.")

    expected_keys = {"temperature", "humidity", "lights", "noise"}
    if set(sample.sensors) != expected_keys:
        raise HTTPException(status_code=400, detail="Próbka musi zawierać temperaturę, wilgotność, światło i hałas.")
    if any(not math.isfinite(value) for value in sample.sensors.values()):
        raise HTTPException(status_code=400, detail="Wartości próbki muszą być skończonymi liczbami.")

    saved = save_to_influx(
        "environment",
        sample.lab_id,
        time.time(),
        sample.sensors,
        tags={
            "scenario_id": sample.scenario_id,
            "scenario_name": scenario["name"],
            "sample_type": sample.sample_type,
        },
    )
    if not saved:
        raise HTTPException(status_code=503, detail="Nie udało się zapisać próbki środowiskowej w InfluxDB.")
    return {
        "status": "recorded",
        "scenario_id": sample.scenario_id,
        "sample_type": sample.sample_type,
    }



EDGE_API_URL = os.getenv("EDGE_API_URL", "http://labsentinel_app:8001")
EDGE_API_TOKEN = os.getenv("EDGE_API_TOKEN", "labsentinel-internal-edge-token")


async def execute_command_on_edge(cmd: CommandRequest, mqtt_payload: dict, cmd_id: str, started_at: float):
    try:
        async with httpx.AsyncClient(timeout=cmd.timeout_sec + 1.0) as client:
            response = await client.post(
                f"{EDGE_API_URL}/command",
                json={"lab_id": cmd.lab_id, **mqtt_payload},
                headers={"Authorization": f"Bearer {EDGE_API_TOKEN}"},
            )
        response.raise_for_status()
        result = response.json()
        ack = result.get("ack") if isinstance(result, dict) else None
        if not isinstance(ack, dict) or ack.get("cmd_id") != cmd_id:
            raise HTTPException(status_code=502, detail="Nieprawidłowe potwierdzenie z lokalnego węzła.")
        latency_ms = round((time.perf_counter() - started_at) * 1000, 2)
        return {
            "cmd_id": cmd_id,
            "ack": ack,
            "latency_ms": latency_ms,
            "within_400ms_sla": latency_ms <= 400.0,
            "transport": "edge_http",
        }
    except HTTPException:
        raise
    except httpx.HTTPStatusError as e:
        detail = "Lokalny węzeł odrzucił komendę."
        try:
            detail = e.response.json().get("detail", detail)
        except (ValueError, AttributeError):
            pass
        raise HTTPException(status_code=e.response.status_code, detail=detail)
    except httpx.HTTPError as e:
        raise HTTPException(
            status_code=503,
            detail=f"Broker MQTT niedostępny, a lokalny węzeł nie odpowiada: {e}",
        )


@app.get("/api/buffer")
async def get_buffer(limit: int = 20):
    async with httpx.AsyncClient(timeout=2.0) as client:
        try:
            res = await client.get(
                f"{EDGE_API_URL}/buffer",
                params={"limit": limit},
                headers={"Authorization": f"Bearer {EDGE_API_TOKEN}"},
            )
            res.raise_for_status()
            return res.json()
        except httpx.HTTPError as e:
            raise HTTPException(status_code=503, detail=f"Brak dostępu do bufora węzła: {e}")


@app.post("/api/command")
async def command(cmd: CommandRequest):
    cmd_id = str(uuid.uuid4())
    mqtt_payload: dict = {"action": cmd.action, "cmd_id": cmd_id}

    if cmd.uid is not None:
        mqtt_payload["uid"] = cmd.uid
    if cmd.pin is not None:
        mqtt_payload["pin"] = cmd.pin
    if cmd.presence_hold_sec is not None:
        if cmd.action != "SET_SENSORS" or not cmd.sensors or any(
            cmd.sensors.get(sensor) != 1 for sensor in ("motion_camera", "presence_pir")
        ):
            raise HTTPException(
                status_code=400,
                detail="Czasowe utrzymanie wymaga komendy SET_SENSORS z motion_camera=1 i presence_pir=1.",
            )
        mqtt_payload["presence_hold_sec"] = cmd.presence_hold_sec
    if cmd.action == "SET_SENSORS":
        if not cmd.sensors and not cmd.freeze_keys:
            raise HTTPException(status_code=400, detail="Podaj 'sensors' i/lub 'freeze_keys' dla SET_SENSORS.")
        if cmd.sensors:
            invalid_keys = set(cmd.sensors) - ALLOWED_SENSOR_KEYS
            if invalid_keys:
                raise HTTPException(status_code=400, detail=f"Nieznane czujniki: {sorted(invalid_keys)}")
            mqtt_payload["sensors"] = cmd.sensors
        if cmd.freeze_keys:
            invalid_freeze = set(cmd.freeze_keys) - ALLOWED_SENSOR_KEYS
            if invalid_freeze:
                raise HTTPException(status_code=400, detail=f"Nieznane czujniki w freeze_keys: {sorted(invalid_freeze)}")
            mqtt_payload["freeze_keys"] = cmd.freeze_keys
        mqtt_payload["freeze"] = cmd.freeze

    started_at = time.perf_counter()
    if not mqtt_client.is_connected():
        return await execute_command_on_edge(cmd, mqtt_payload, cmd_id, started_at)

    fut = asyncio.get_running_loop().create_future()
    pending_commands[cmd_id] = fut

    try:
        publish_info = mqtt_client.publish(f"labs/{cmd.lab_id}/control", json.dumps(mqtt_payload), qos=1)
    except (RuntimeError, ValueError):
        pending_commands.pop(cmd_id, None)
        return await execute_command_on_edge(cmd, mqtt_payload, cmd_id, started_at)
    if publish_info.rc != mqtt.MQTT_ERR_SUCCESS:
        pending_commands.pop(cmd_id, None)
        return await execute_command_on_edge(cmd, mqtt_payload, cmd_id, started_at)

    try:
        ack = await asyncio.wait_for(fut, timeout=cmd.timeout_sec)
        latency_ms = round((time.perf_counter() - started_at) * 1000, 2)
        return {
            "cmd_id": cmd_id,
            "ack": ack,
            "latency_ms": latency_ms,
            "within_400ms_sla": latency_ms <= 400.0,
            "transport": "mqtt",
        }
    except asyncio.TimeoutError:
        pending_commands.pop(cmd_id, None)
        raise HTTPException(status_code=504, detail="Brak ACK z węzła (tryb offline).")
