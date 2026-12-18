import hashlib
import json
import time
from unittest.mock import MagicMock
import cv2
import numpy as np
import paho.mqtt.client as mqtt
import pytest
from labsentinel_node import LabSentinelNode, hash_pin


@pytest.fixture
def sample_video(tmp_path):
    """Tworzy krótki testowy plik MP4 z wyraźną zmianą klatek (symulacja ruchu)."""
    video_path = str(tmp_path / "test_motion.mp4")
    writer = cv2.VideoWriter(video_path, cv2.VideoWriter_fourcc(*"mp4v"), 10.0, (64, 64))
    for i in range(10):
        frame = np.zeros((64, 64, 3), dtype=np.uint8)
        if i % 2 == 1:
            cv2.rectangle(frame, (10, 10), (50, 50), (255, 255, 255), -1)
        writer.write(frame)
    writer.release()
    return video_path


@pytest.fixture
def node(tmp_path, sample_video):
    """Tworzy odizolowaną instancję węzła brzegowego w trybie offline."""
    cfg_file = tmp_path / "auth_config.json"
    cfg_file.write_text(
        json.dumps({
            "whitelist_rfid": {"A1:B2:C3:D4:E5": "Tester"},
            "valid_pins_hashed": {"A1:B2:C3:D4:E5": hash_pin("4321")},
        }),
        encoding="utf-8",
    )
    instance = LabSentinelNode(
        lab_id="lab_test",
        video_path=sample_video,
        config_path=str(cfg_file),
        db_path=str(tmp_path / "test_buffer.db"),
        evidence_dir=str(tmp_path / "evidence"),
        auth_timeout_sec=0.2,  # Krótki timeout na potrzeby szybkich testów
    )
    yield instance
    instance.stop()


# --- TESTY MASZYNY STANÓW I AKTUATORÓW ---

def test_01_initial_boot_transitions_to_disarmed(node):
    assert node.state == "DISARMED"
    assert node.actuators["light_relay"] is True
    assert node.actuators["ventilation_relay"] is True
    assert node.actuators["barrier"] == "OPEN"
    assert node.actuators["siren_strobe"] is False


def test_02_arm_command_from_disarmed(node):
    node.handle_control_commands({"action": "ARM"})
    assert node.state == "ARMED"
    assert node.actuators["light_relay"] is False
    assert node.actuators["barrier"] == "CLOSED"
    assert node.sensors["lights"] == 0.0
    assert node.sensors["noise"] == 15.0


def test_03_arm_ignored_when_in_alarm(node):
    node.handle_rfid("UNKNOWN_CARD")
    assert node.state == "ALARM"
    node.handle_control_commands({"action": "ARM"})
    assert node.state == "ALARM"


# --- TESTY HYBRYDOWEJ DETEKCJI OBECNOŚCI ---

def test_04_presence_requires_both_camera_and_pir(node):
    node.handle_control_commands({"action": "ARM"})
    node.process_sensor_data({"motion_camera": 1, "presence_pir": 1})
    assert node.state == "OCCUPIED"
    assert node.actuators["light_relay"] is True


def test_04a_cleared_presence_returns_occupied_node_to_armed(node):
    node.handle_control_commands({"action": "ARM"})
    node.process_sensor_data({"motion_camera": 1, "presence_pir": 1})
    assert node.state == "OCCUPIED"

    node.process_sensor_data({"motion_camera": 0})
    assert node.state == "OCCUPIED"

    node.process_sensor_data({"presence_pir": 0})

    assert node.state == "ARMED"
    assert node.actuators["light_relay"] is False


def test_04aa_presence_override_holds_both_signals_until_timeout(node, monkeypatch):
    now = [100.0]
    monkeypatch.setattr("labsentinel_node.time.monotonic", lambda: now[0])
    node.handle_control_commands({"action": "ARM"})
    ack = node.handle_control_commands({
        "action": "SET_SENSORS",
        "sensors": {"motion_camera": 1, "presence_pir": 1},
        "presence_hold_sec": 12,
        "cmd_id": "presence-hold-test",
    })

    assert ack["status"] == "success"
    assert node.state == "OCCUPIED"
    assert node._apply_presence_hold({"motion_camera": 0, "presence_pir": 0}) == {
        "motion_camera": 1,
        "presence_pir": 1,
    }

    now[0] += 12.1
    readings = node._apply_presence_hold({"motion_camera": 0, "presence_pir": 0})
    node.process_sensor_data(readings)
    assert readings == {"motion_camera": 0, "presence_pir": 0}
    assert node.state == "ARMED"


def test_04ab_presence_override_rejects_invalid_duration(node):
    node.handle_control_commands({"action": "ARM"})
    ack = node.handle_control_commands({
        "action": "SET_SENSORS",
        "sensors": {"motion_camera": 1, "presence_pir": 1},
        "presence_hold_sec": 31,
        "cmd_id": "invalid-presence-hold-test",
    })

    assert ack["status"] == "error"
    assert node.state == "ARMED"
    assert node.sensors["motion_camera"] == 0
    assert node.sensors["presence_pir"] == 0
    assert node._presence_hold_until == 0.0


def test_04b_presence_fuses_sensor_detections_within_time_window(node, monkeypatch):
    now = [100.0]
    monkeypatch.setattr("labsentinel_node.time.monotonic", lambda: now[0])
    node.handle_control_commands({"action": "ARM"})

    node.process_sensor_data({"motion_camera": 1, "presence_pir": 0})
    now[0] += 2.0
    node.process_sensor_data({"motion_camera": 0, "presence_pir": 1})

    assert node.state == "OCCUPIED"


def test_04c_presence_does_not_fuse_stale_sensor_detections(node, monkeypatch):
    now = [100.0]
    monkeypatch.setattr("labsentinel_node.time.monotonic", lambda: now[0])
    node.handle_control_commands({"action": "ARM"})

    node.process_sensor_data({"motion_camera": 1, "presence_pir": 0})
    now[0] += node.PRESENCE_FUSION_WINDOW_SEC + 1.0
    node.process_sensor_data({"motion_camera": 0, "presence_pir": 1})

    assert node.state == "ARMED"


def test_05_presence_handles_sensor_faults_and_fuses_fresh_detections(node):
    node.handle_control_commands({"action": "ARM"})
    # Błąd jednego czujnika nie jest potwierdzeniem obecności i unieważnia jego wcześniejszy sygnał.
    node.process_sensor_data({"motion_camera": 1, "presence_pir": None})
    assert node.state == "ARMED"
    node.process_sensor_data({"motion_camera": None, "presence_pir": 1})
    assert node.state == "ARMED"

    # Nowa detekcja kamery może połączyć się ze świeżą detekcją PIR z poprzedniego cyklu.
    node.process_sensor_data({"motion_camera": 1, "presence_pir": 0})
    assert node.state == "OCCUPIED"


# --- TESTY KONTROLI DOSTĘPU (RFID + HASHED PIN + TIMEOUT) ---

def test_06_valid_rfid_and_pin_disarms_occupied_system(node):
    node.handle_control_commands({"action": "ARM"})
    node.process_sensor_data({"motion_camera": 1, "presence_pir": 1})
    assert node.state == "OCCUPIED"

    node.handle_rfid("A1:B2:C3:D4:E5")
    assert node.auth_in_progress is True
    node.handle_pin("4321")

    assert node.state == "DISARMED"
    assert node.auth_in_progress is False


def test_07_valid_rfid_and_pin_disarms_directly_from_armed(node):
    node.handle_control_commands({"action": "ARM"})
    node.handle_rfid("A1:B2:C3:D4:E5")
    node.handle_pin("4321")
    assert node.state == "DISARMED"


def test_08_valid_rfid_and_pin_resets_alarm_state(node):
    node.handle_rfid("BAD_UID")
    assert node.state == "ALARM"

    node.handle_rfid("A1:B2:C3:D4:E5")
    node.handle_pin("4321")
    assert node.state == "DISARMED"
    assert node.actuators["siren_strobe"] is False


def test_09_unknown_rfid_triggers_alarm_and_locks_actuators(node):
    node.handle_control_commands({"action": "ARM"})
    node.handle_rfid("DE:AD:BE:EF:00")
    assert node.state == "ALARM"
    assert node.actuators["barrier"] == "LOCKED"
    assert node.actuators["siren_strobe"] is True


def test_10_duplicate_rfid_during_auth_triggers_alarm(node):
    node.handle_control_commands({"action": "ARM"})
    node.handle_rfid("A1:B2:C3:D4:E5")
    node.handle_rfid("A1:B2:C3:D4:E5")
    assert node.state == "ALARM"


def test_11_wrong_pin_triggers_alarm(node):
    node.handle_control_commands({"action": "ARM"})
    node.handle_rfid("A1:B2:C3:D4:E5")
    node.handle_pin("0000")
    assert node.state == "ALARM"


def test_11a_three_wrong_pins_trigger_lockdown_and_valid_pin_disarms(node):
    uid = "A1:B2:C3:D4:E5"
    for attempt in range(3):
        node.handle_rfid(uid)
        node.handle_pin("0000")
        if attempt < 2:
            assert node.state == "ALARM"
        else:
            assert node.state == "LOCKDOWN"

    assert node.actuators["barrier"] == "LOCKED"
    assert node.actuators["siren_strobe"] is True

    node.handle_rfid(uid)
    node.handle_pin("4321")

    assert node.state == "DISARMED"
    assert node.actuators["barrier"] == "OPEN"
    assert node.actuators["siren_strobe"] is False


def test_12_pin_timeout_triggers_alarm(node):
    node.handle_control_commands({"action": "ARM"})
    node.handle_rfid("A1:B2:C3:D4:E5")
    time.sleep(0.35)  # Przekracza auth_timeout_sec=0.2s
    assert node.state == "ALARM"


def test_13_pin_without_rfid_is_ignored(node):
    node.handle_control_commands({"action": "ARM"})
    node.handle_pin("4321")
    assert node.state == "ARMED"


def test_14_lockdown_overrides_any_state(node):
    node.handle_control_commands({"action": "ARM"})
    node.handle_control_commands({"action": "LOCKDOWN"})
    assert node.state == "LOCKDOWN"
    assert node.actuators["barrier"] == "LOCKED"
    assert node.actuators["siren_strobe"] is True
    assert node.actuators["light_relay"] is False


def test_lockdown_siren_is_70_db_for_three_seconds_then_silences(node, monkeypatch):
    timers = []

    class ControlledTimer:
        def __init__(self, interval, callback):
            self.interval = interval
            self.callback = callback
            self.daemon = False
            self.cancelled = False
            timers.append(self)

        def start(self):
            pass

        def cancel(self):
            self.cancelled = True

        def fire(self):
            self.callback()

    monkeypatch.setattr("labsentinel_node.threading.Timer", ControlledTimer)
    node.handle_control_commands({"action": "LOCKDOWN"})

    assert node.state == "LOCKDOWN"
    assert node.sensors["lights"] == 0.0
    assert node.sensors["noise"] == 70.0
    assert node.actuators["siren_strobe"] is True
    assert len(timers) == 1
    assert timers[0].interval == 3.0

    timers[0].fire()

    assert node.state == "LOCKDOWN"
    assert node.sensors["noise"] == 22.0
    assert node.actuators["siren_strobe"] is False


# --- TESTY BUFORA OFFLINE I DOWODU WIDEO SHA-256 ---

def test_15_offline_buffer_capacity_and_sync(node):
    # Wprowadzamy 550 odczytów telemetrii w trybie offline (wymóg min. 500 wpisów)
    initial_stats = node.buffer.counts()
    for i in range(550):
        node.process_sensor_data({"temperature": 22.0 + (i % 3), "motion_camera": 0, "presence_pir": 0})

    stats = node.buffer.counts()
    assert stats["telemetry"] - initial_stats["telemetry"] == 550
    assert stats["events"] >= 1

    # Publikacja do MQTT nie jest potwierdzeniem zapisu do InfluxDB.
    mock_client = MagicMock()
    mock_client.publish.return_value = MagicMock(rc=mqtt.MQTT_ERR_SUCCESS)
    node.buffer.flush(mock_client)

    assert node.buffer.counts() == stats
    assert mock_client.publish.call_count == stats["telemetry"] + stats["events"]
    node.buffer.retry_interval = 0
    node.buffer.flush(mock_client)
    assert mock_client.publish.call_count == 2 * (stats["telemetry"] + stats["events"])
    published_payload = json.loads(mock_client.publish.call_args_list[0].args[1])
    assert published_payload["_message_id"]

    for call in mock_client.publish.call_args_list:
        payload = json.loads(call.args[1])
        node.buffer.acknowledge(payload["_message_id"])
    assert node.buffer.counts() == {"telemetry": 0, "events": 0}


def test_offline_buffer_migrates_existing_rows_without_dropping_them(tmp_path):
    import sqlite3

    from labsentinel_node import OfflineBuffer

    db_path = str(tmp_path / "legacy_buffer.db")
    legacy_db = sqlite3.connect(db_path)
    legacy_db.execute("CREATE TABLE telemetry (id INTEGER PRIMARY KEY AUTOINCREMENT, topic TEXT, payload TEXT)")
    legacy_db.execute("CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, topic TEXT, payload TEXT)")
    legacy_db.execute(
        "INSERT INTO telemetry(topic, payload) VALUES (?, ?)",
        ("labs/lab_test/hardware/environment", json.dumps({"timestamp": 1, "temperature": 22})),
    )
    legacy_db.execute(
        "INSERT INTO events(topic, payload) VALUES (?, ?)",
        ("labs/lab_test/events/state", json.dumps({"timestamp": 2, "state": "ARMED"})),
    )
    legacy_db.commit()
    legacy_db.close()

    buffer = OfflineBuffer(db_path)
    try:
        assert buffer.counts() == {"telemetry": 1, "events": 1}
        for table in ("telemetry", "events"):
            message_id, payload_json = buffer.db.execute(
                f"SELECT message_id, payload FROM {table}"
            ).fetchone()
            assert message_id
            assert json.loads(payload_json)["_message_id"] == message_id
    finally:
        buffer.close()


def test_offline_buffer_byte_limit_evicts_oldest_telemetry_before_events(tmp_path):
    from labsentinel_node import OfflineBuffer

    buffer = OfflineBuffer(str(tmp_path / "limited_buffer.db"), max_size_bytes=500)
    topic = "labs/lab_test/hardware/environment"
    try:
        first_id = buffer.enqueue(topic, {"value": "a" * 100})
        event_id = buffer.enqueue(
            "labs/lab_test/events/state",
            {"state": "ALARM", "details": "b" * 50},
            critical=True,
        )
        latest_id = buffer.enqueue(topic, {"value": "c" * 100})

        assert buffer.size_bytes() <= 500
        assert buffer.db.execute(
            "SELECT COUNT(*) FROM telemetry WHERE message_id = ?", (first_id,)
        ).fetchone()[0] == 0
        assert buffer.db.execute(
            "SELECT COUNT(*) FROM events WHERE message_id = ?", (event_id,)
        ).fetchone()[0] == 1
        assert buffer.db.execute(
            "SELECT COUNT(*) FROM telemetry WHERE message_id = ?", (latest_id,)
        ).fetchone()[0] == 1
    finally:
        buffer.close()


def test_offline_buffer_rejects_oversized_critical_event_without_dropping_existing_data(tmp_path):
    from labsentinel_node import BufferFullError, OfflineBuffer

    buffer = OfflineBuffer(str(tmp_path / "full_buffer.db"), max_size_bytes=300)
    try:
        event_id = buffer.enqueue(
            "labs/lab_test/events/state", {"state": "ARMED"}, critical=True
        )

        with pytest.raises(BufferFullError):
            buffer.enqueue(
                "labs/lab_test/events/state",
                {"state": "ALARM", "details": "x" * 1000},
                critical=True,
            )

        assert buffer.db.execute(
            "SELECT COUNT(*) FROM events WHERE message_id = ?", (event_id,)
        ).fetchone()[0] == 1
        assert buffer.counts() == {"telemetry": 0, "events": 1}
    finally:
        buffer.close()


def test_edge_outbox_is_removed_only_after_influx_ack(node, monkeypatch):
    from types import SimpleNamespace

    import backend_api

    topic = f"labs/{node.lab_id}/hardware/environment"
    node._send(topic, {"timestamp": time.time(), "temperature": 23.0})
    buffered = node.buffer.db.execute(
        "SELECT message_id, payload FROM telemetry WHERE topic = ? ORDER BY id DESC LIMIT 1",
        (topic,),
    ).fetchone()
    message_id, payload_json = buffered
    payload = json.loads(payload_json)
    assert payload["_message_id"] == message_id

    node.is_connected = True
    node.buffer.flush(node.client)

    original_save = backend_api.save_to_influx
    original_publish = backend_api.mqtt_client.publish
    original_connected = backend_api.mqtt_client.is_connected
    acknowledgements = []

    def publish_ack(ack_topic, ack_payload, qos=0, retain=False):
        acknowledgements.append((ack_topic, qos))
        node.on_message(
            node.client,
            None,
            SimpleNamespace(topic=ack_topic, payload=ack_payload.encode("utf-8")),
        )
        return SimpleNamespace(rc=mqtt.MQTT_ERR_SUCCESS)

    monkeypatch.setattr(backend_api.mqtt_client, "publish", publish_ack)
    monkeypatch.setattr(backend_api.mqtt_client, "is_connected", lambda: True)
    try:
        monkeypatch.setattr(backend_api, "save_to_influx", lambda *args, **kwargs: False)
        backend_api.on_message(
            backend_api.mqtt_client,
            None,
            SimpleNamespace(topic=topic, payload=payload_json.encode("utf-8")),
        )
        assert node.buffer.counts()["telemetry"] >= 1
        assert acknowledgements == []

        monkeypatch.setattr(backend_api, "save_to_influx", lambda *args, **kwargs: True)
        backend_api.on_message(
            backend_api.mqtt_client,
            None,
            SimpleNamespace(topic=topic, payload=payload_json.encode("utf-8")),
        )
        assert acknowledgements == [(f"labs/{node.lab_id}/ingest/ack/{message_id}", 1)]
        assert node.buffer.db.execute(
            "SELECT COUNT(*) FROM telemetry WHERE message_id = ?", (message_id,)
        ).fetchone()[0] == 0
    finally:
        node.is_connected = False
        monkeypatch.setattr(backend_api, "save_to_influx", original_save)
        monkeypatch.setattr(backend_api.mqtt_client, "publish", original_publish)
        monkeypatch.setattr(backend_api.mqtt_client, "is_connected", original_connected)


def test_16_alarm_saves_video_evidence_with_valid_sha256(node, tmp_path):
    # Zasilamy bufor klatek wideo przed wyzwoleniem alarmu
    for _ in range(5):
        node.process_sensor_data(node.generate_readings())

    node.handle_control_commands({"action": "ARM", "cmd_id": "cmd-test-01"})

    # Wyzwolenie alarmu i weryfikacja pliku dowodowego oraz sumy SHA-256
    node.handle_rfid("INTRUDER_CARD")
    assert node.state == "ALARM"

    mp4_files = list((tmp_path / "evidence").glob("alarm_*.mp4"))
    assert len(mp4_files) == 1

    with open(mp4_files[0], "rb") as f:
        actual_sha256 = hashlib.sha256(f.read()).hexdigest()

    # Sprawdzamy, czy ten sam skrót SHA-256 trafił do zdarzenia w kolejce offline
    cur = node.buffer.db.execute("SELECT payload FROM events WHERE topic LIKE '%/events/alarm'").fetchone()
    alarm_payload = json.loads(cur[0])
    assert alarm_payload["evidence"]["sha256"] == actual_sha256


def test_generate_readings_samples_camera_and_independent_pir(node, monkeypatch):
    monkeypatch.setattr(node.video, "read_motion", lambda: 1)
    monkeypatch.setattr("labsentinel_node.random.random", lambda: 0.0)

    readings = node.generate_readings()

    assert readings["motion_camera"] == 1
    assert readings["presence_pir"] == 1
    assert "temperature" in readings


def test_production_sensor_loop_uses_camera_and_pir_for_presence(node, monkeypatch):
    node.handle_control_commands({"action": "ARM"})
    monkeypatch.setattr(node.video, "read_motion", lambda: 1)
    monkeypatch.setattr("labsentinel_node.random.random", lambda: 0.0)
    node.start_sensor_loop(interval_sec=0.01)

    deadline = time.monotonic() + 1.0
    try:
        while node.state != "OCCUPIED" and time.monotonic() < deadline:
            time.sleep(0.005)
        assert node.state == "OCCUPIED"
    finally:
        node.running = False


def test_api_command_round_trip_returns_edge_ack(node, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    import httpx
    import backend_api

    async def exercise_api_command():
        loop = asyncio.get_running_loop()
        previous_loop = backend_api.main_loop
        previous_pending = dict(backend_api.pending_commands)
        backend_api.main_loop = loop
        backend_api.pending_commands.clear()
        node.is_connected = True

        def publish_from_node(topic, payload, qos=0, retain=False):
            if "/response/" in topic:
                message = SimpleNamespace(topic=topic, payload=payload.encode("utf-8"))
                backend_api.on_message(backend_api.mqtt_client, None, message)
            return SimpleNamespace(rc=mqtt.MQTT_ERR_SUCCESS)

        def publish_to_node(topic, payload, qos=0, retain=False):
            assert topic == f"labs/{node.lab_id}/control"
            node.handle_control_commands(json.loads(payload))
            return SimpleNamespace(rc=mqtt.MQTT_ERR_SUCCESS)

        monkeypatch.setattr(backend_api.mqtt_client, "is_connected", lambda: True)
        monkeypatch.setattr(backend_api.mqtt_client, "publish", publish_to_node)
        monkeypatch.setattr(node.client, "publish", publish_from_node)

        try:
            transport = httpx.ASGITransport(app=backend_api.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                response = await client.post(
                    "/api/command",
                    json={"lab_id": node.lab_id, "action": "ARM", "timeout_sec": 1.0},
                )

            assert response.status_code == 200
            result = response.json()
            assert result["ack"]["status"] == "success"
            assert result["ack"]["state"] == "ARMED"
            assert result["ack"]["cmd_id"] == result["cmd_id"]
            assert result["latency_ms"] <= 400.0
            assert result["within_400ms_sla"] is True
        finally:
            backend_api.pending_commands.clear()
            backend_api.pending_commands.update(previous_pending)
            backend_api.main_loop = previous_loop
            node.is_connected = False

    asyncio.run(exercise_api_command())


def test_api_command_falls_back_to_local_edge_when_mqtt_is_offline(node, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    import backend_api

    calls = []

    class FakeAsyncClient:
        def __init__(self, timeout):
            assert timeout > 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc_value, traceback):
            return False

        async def post(self, url, json, headers):
            calls.append((url, json, headers))
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {
                    "ack": {
                        "status": "success",
                        "state": "ARMED",
                        "sensors": {"temperature": 22.0},
                        "cmd_id": json["cmd_id"],
                    },
                },
            )

    monkeypatch.setattr(backend_api.mqtt_client, "is_connected", lambda: False)
    monkeypatch.setattr(backend_api.httpx, "AsyncClient", FakeAsyncClient)

    result = asyncio.run(
        backend_api.command(
            backend_api.CommandRequest(lab_id=node.lab_id, action="ARM"),
        )
    )

    assert result["ack"]["state"] == "ARMED"
    assert result["transport"] == "edge_http"
    assert calls[0][0].endswith("/command")
    assert calls[0][1]["action"] == "ARM"
    assert calls[0][1]["cmd_id"] == result["cmd_id"]
    assert calls[0][2]["Authorization"].startswith("Bearer ")


def test_offline_edge_command_returns_ack_without_queueing_mqtt_response(node, monkeypatch):
    sent_topics = []
    monkeypatch.setattr(node, "_send", lambda topic, *args, **kwargs: sent_topics.append(topic))

    ack = node.handle_control_commands(
        {"action": "ARM", "cmd_id": "offline-command"},
        respond_via_mqtt=False,
    )

    assert ack["status"] == "success"
    assert ack["state"] == "ARMED"
    assert ack["cmd_id"] == "offline-command"
    assert not any("/response/" in topic for topic in sent_topics)


def test_status_reads_current_edge_state_when_mqtt_is_offline(node, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    import backend_api

    class FakeAsyncClient:
        def __init__(self, timeout):
            assert timeout == 2.0

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc_value, traceback):
            return False

        async def get(self, url, headers):
            assert url.endswith("/status")
            assert headers["Authorization"].startswith("Bearer ")
            return SimpleNamespace(
                raise_for_status=lambda: None,
                json=lambda: {
                    "lab_id": node.lab_id,
                    "state": "LOCKDOWN",
                    "sensors": {},
                    "actuators": {},
                },
            )

    monkeypatch.setattr(backend_api.mqtt_client, "is_connected", lambda: False)
    monkeypatch.setattr(backend_api.httpx, "AsyncClient", FakeAsyncClient)

    result = asyncio.run(backend_api.status(node.lab_id))

    assert result["state"] == "LOCKDOWN"
    assert result["online"] is False


def test_17_valid_rfid_and_pin_in_disarmed_does_not_crash(node):
    assert node.state == "DISARMED"
    node.handle_rfid("A1:B2:C3:D4:E5")
    node.handle_pin("4321")
    assert node.state == "DISARMED"
    assert node.auth_in_progress is False
    assert node.current_rfid is None


def test_18_valid_rfid_and_pin_unlocks_lockdown(node):
    node.handle_control_commands({"action": "LOCKDOWN"})
    assert node.state == "LOCKDOWN"

    node.handle_rfid("A1:B2:C3:D4:E5")
    node.handle_pin("4321")
    assert node.state == "DISARMED"
    assert node.actuators["barrier"] == "OPEN"
    assert node.actuators["siren_strobe"] is False


def test_19_auth_failure_or_timeout_does_not_downgrade_lockdown(node):
    node.handle_control_commands({"action": "LOCKDOWN"})
    assert node.state == "LOCKDOWN"

    # Nieznana karta w LOCKDOWN utrzymuje LOCKDOWN
    node.handle_rfid("INTRUDER_CARD")
    assert node.state == "LOCKDOWN"

    # Błędny PIN w LOCKDOWN utrzymuje LOCKDOWN
    node.handle_rfid("A1:B2:C3:D4:E5")
    node.handle_pin("9999")
    assert node.state == "LOCKDOWN"

    # Timeout PIN-u w LOCKDOWN utrzymuje LOCKDOWN
    node.handle_rfid("A1:B2:C3:D4:E5")
    time.sleep(0.35)
    assert node.state == "LOCKDOWN"