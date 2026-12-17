import asyncio
from contextlib import asynccontextmanager
import json
import os
import time
import uuid
from typing import Literal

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

ALLOWED_SENSOR_KEYS = {"temperature", "humidity", "lights", "noise", "motion_camera", "presence_pir"}
SCENARIO_CATALOG = {
    "auth_2fa_ok": {"name": "Poprawna autoryzacja 2FA", "group": "auth"},
    "arm_cycle": {"name": "Uzbrojenie strefy (ARM)", "group": "auth"},
    "full_e2e": {"name": "Pełny cykl E2E (ALARM -> 2FA -> ARM)", "group": "auth"},
    "watch_occupied": {"name": "Obserwacja ARMED -> OCCUPIED", "group": "auth"},
    "unknown_rfid": {"name": "Nieznana karta RFID", "group": "alarm"},
    "wrong_pin": {"name": "Błędny kod PIN", "group": "alarm"},
    "duplicate_rfid": {"name": "Duplikat skanu RFID", "group": "alarm"},
    "pin_timeout": {"name": "Timeout wpisania PIN-u", "group": "alarm"},
    "lockdown_trigger": {"name": "Blokada krytyczna (LOCKDOWN)", "group": "security"},
    "lockdown_resilience": {"name": "Odporność stanu LOCKDOWN", "group": "security"},
    "pin_without_rfid": {"name": "PIN bez karty RFID", "group": "security"},
    "sla_latency": {"name": "Test opóźnień ACK / SLA", "group": "security"},
    "remote_reset": {"name": "Komenda zdalna RESET", "group": "security"},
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

    if category == "response":
        fut = pending_commands.pop(subtopic, None)
        if fut and not fut.done() and main_loop:
            main_loop.call_soon_threadsafe(fut.set_result, payload)
    elif category == "hardware" and subtopic == "environment":
        status["sensors"] = payload
        fields = {k: payload.get(k) for k in ("temperature", "humidity", "lights", "noise", "motion_camera", "presence_pir")}
        save_to_influx("environment", lab_id, ts, fields)
    elif category == "events" and subtopic == "state":
        status["state"] = payload.get("state", status["state"])
        status["actuators"] = payload.get("actuators", status["actuators"])
        save_to_influx("security_events", lab_id, ts, {"state": status["state"]}, tags={"event_type": "STATE"})
    elif category == "events" and subtopic == "alarm":
        status["state"] = "ALARM"
        alarm_history.append({"lab_id": lab_id, **payload})
        del alarm_history[:-50]
        ev = payload.get("evidence") or {}
        save_to_influx(
            "security_events",
            lab_id,
            ts,
            {"state": "ALARM", "sha256": ev.get("sha256", ""), "file": ev.get("evidence_file", "")},
            tags={"event_type": "ALARM"},
        )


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
    timeout_sec: float = Field(default=2.0, ge=0.1, le=10.0)


class ScenarioRunRequest(BaseModel):
    lab_id: str = Field(default="lab_01", pattern="^[A-Za-z0-9_-]{1,64}$")
    scenario_id: str = Field(..., pattern="^[a-z0-9_]{1,64}$")
    run_id: str = Field(..., pattern="^[A-Za-z0-9_-]{1,96}$")
    status: Literal["STARTED", "PASS", "FAIL", "INFO", "CANCELLED", "ERROR"]
    duration_ms: float | None = Field(default=None, ge=0)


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
    info = latest_status.get(lab_id)
    if not info:
        return {"lab_id": lab_id, "online": False, "state": "NO_DATA", "sensors": {}, "actuators": {}}
    last_seen = info.get("last_seen")
    is_online = bool(last_seen and (time.time() - last_seen) < 10.0)
    return {"lab_id": lab_id, "online": is_online, **info}


@app.get("/api/alarms")
async def alarms():
    return {"alarms": list(reversed(alarm_history))}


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


@app.post("/api/command")
async def command(cmd: CommandRequest):
    if not mqtt_client.is_connected():
        raise HTTPException(status_code=503, detail="Broker MQTT niedostępny.")

    cmd_id = str(uuid.uuid4())
    mqtt_payload: dict = {"action": cmd.action, "cmd_id": cmd_id}

    if cmd.uid is not None:
        mqtt_payload["uid"] = cmd.uid
    if cmd.pin is not None:
        mqtt_payload["pin"] = cmd.pin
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

    fut = asyncio.get_running_loop().create_future()
    pending_commands[cmd_id] = fut

    t0 = time.perf_counter()
    mqtt_client.publish(f"labs/{cmd.lab_id}/control", json.dumps(mqtt_payload), qos=1)

    try:
        ack = await asyncio.wait_for(fut, timeout=cmd.timeout_sec)
        latency_ms = round((time.perf_counter() - t0) * 1000, 2)
        return {"cmd_id": cmd_id, "ack": ack, "latency_ms": latency_ms, "within_400ms_sla": latency_ms <= 400.0}
    except asyncio.TimeoutError:
        pending_commands.pop(cmd_id, None)
        raise HTTPException(status_code=504, detail="Brak ACK z węzła (tryb offline).")
