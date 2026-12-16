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


def test_05_presence_resilient_to_single_sensor_or_none_fault(node):
    node.handle_control_commands({"action": "ARM"})
    # Błąd czujnika PIR (None) lub brak potwierdzenia z drugiego źródła nie zmienia stanu
    node.process_sensor_data({"motion_camera": 1, "presence_pir": None})
    assert node.state == "ARMED"
    node.process_sensor_data({"motion_camera": None, "presence_pir": 1})
    assert node.state == "ARMED"
    node.process_sensor_data({"motion_camera": 1, "presence_pir": 0})
    assert node.state == "ARMED"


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


# --- TESTY BUFORA OFFLINE, DOWODU WIDEO SHA-256 I OPÓŹNIENIA ACK ---

def test_15_offline_buffer_capacity_and_sync(node):
    # Wprowadzamy 550 odczytów telemetrii w trybie offline (wymóg min. 500 wpisów)
    for i in range(550):
        node.process_sensor_data({"temperature": 22.0 + (i % 3), "motion_camera": 0, "presence_pir": 0})

    stats = node.buffer.counts()
    assert stats["telemetry"] == 550
    assert stats["events"] >= 1

    # Symulacja odzyskania połączenia z brokerem i opróżnienia bufora
    mock_client = MagicMock()
    mock_client.publish.return_value = MagicMock(rc=mqtt.MQTT_ERR_SUCCESS)
    node.buffer.flush(mock_client)

    assert node.buffer.counts() == {"telemetry": 0, "events": 0}
    assert mock_client.publish.call_count == 550 + stats["events"]


def test_16_alarm_saves_video_evidence_with_valid_sha256_and_fast_ack(node, tmp_path):
    # Zasilamy bufor klatek wideo i mierzymy czas reakcji komendy z cmd_id
    for _ in range(5):
        node.process_sensor_data(node.generate_readings())

    t0 = time.perf_counter()
    node.handle_control_commands({"action": "ARM", "cmd_id": "cmd-test-01"})
    latency_ms = (time.perf_counter() - t0) * 1000
    assert latency_ms <= 400.0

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