import os
import time
from labsentinel_node import LabSentinelNode

VALID_UID = "A1:B2:C3:D4:E5"
VALID_PIN = "4321"
BAD_UID = "DE:AD:BE:EF:00"


def create_node() -> LabSentinelNode:
    """Tworzy i konfiguruje instancję węzła brzegowego (startuje w BOOT -> DISARMED)."""
    node = LabSentinelNode(
        lab_id=os.getenv("LAB_ID", "lab_01"),
        broker_host=os.getenv("MQTT_HOST", "localhost"),
        broker_port=int(os.getenv("MQTT_PORT", "8883")),
        video_path="people-detection.mp4",
        config_path="auth_config.json",
        db_path="buffer.db",
        evidence_dir="evidence",
    )
    node.client.username_pw_set(
        os.getenv("MQTT_USER", "edge_lab_01"),
        os.getenv("MQTT_PASS", "edge_secret_pass"),
    )
    ca_cert = os.getenv("MQTT_CA_CERT", "certs/ca.crt")
    if os.path.exists(ca_cert):
        node.client.tls_set(ca_certs=ca_cert)

    node.start_network()
    time.sleep(0.4)
    return node


def print_status_panel(node: LabSentinelNode):
    """Wyświetla pełny stan węzła, aktuatorów, autoryzacji oraz bufora SQLite."""
    buf = node.buffer.counts()
    net_status = "🟢 ONLINE (MQTT TLS)" if node.is_connected else "🔴 OFFLINE (Bufor SQLite)"
    auth_status = f"TAK (oczekiwanie na PIN dla {node.current_rfid})" if node.auth_in_progress else "NIE"

    print("\n" + "═" * 64)
    print(f" STAN SYSTEMU : {node.state}")
    print(f" SIEĆ         : {net_status}")
    print(f" AUTORYZACJA  : {auth_status}")
    print(
        f" AKTUATORY    : Światło={'ON' if node.actuators['light_relay'] else 'OFF'} | "
        f"Wentylacja={'ON' if node.actuators['ventilation_relay'] else 'OFF'} | "
        f"Bariera={node.actuators['barrier']} | "
        f"Syrena={'ON' if node.actuators['siren_strobe'] else 'OFF'}"
    )
    print(f" BUFOR SQLITE : Telemetria={buf['telemetry']} wpisów | Zdarzenia krytyczne={buf['events']}")
    print("═" * 64)


def transition_to_state(node: LabSentinelNode, target: str) -> LabSentinelNode:
    """Przeprowadza maszynę stanów do stanu docelowego przez wszystkie wymagane stany pośrednie."""
    # Anulujemy ewentualną niedokończoną sesję RFID, aby nie wywołać przypadkowego alarmu
    if node.auth_in_progress:
        if node.auth_timer:
            node.auth_timer.cancel()
        node.auth_in_progress = False
        node.current_rfid = None

    if target == "BOOT":
        print("\n🔄 Stan BOOT jest stanem początkowym — wykonuję restart węzła (BOOT ➔ DISARMED)...")
        node.stop()
        new_node = create_node()
        print("✅ Węzeł przeszedł cykl BOOT ➔ system_ready() ➔ DISARMED.")
        return new_node

    if node.state == target:
        print(f"\nℹ️ System znajduje się już w stanie {target}.")
        return node

    # Budowanie listy kroków pośrednich zgodnie z grafem przejść maszyny stanów
    steps = []
    sim_state = node.state

    if target == "LOCKDOWN":
        # Do LOCKDOWN można przejść bezpośrednio z każdego stanu
        steps.append(("Komenda awaryjna LOCKDOWN", lambda: node.handle_control_commands({"action": "LOCKDOWN"})))
        sim_state = "LOCKDOWN"
    else:
        # 1. Jeśli docelowy stan wymaga wcześniejszego powrotu do DISARMED
        need_disarmed = (
            target == "DISARMED"
            or (target == "ARMED" and sim_state in ("OCCUPIED", "ALARM", "LOCKDOWN"))
            or (target == "OCCUPIED" and sim_state in ("OCCUPIED", "ALARM", "LOCKDOWN"))
            or (target == "ALARM" and sim_state == "LOCKDOWN")
        )
        if need_disarmed and sim_state != "DISARMED":
            steps.append((
                f"Autoryzacja RFID ({VALID_UID}) + PIN ({VALID_PIN}) ➔ DISARMED",
                lambda: (node.handle_rfid(VALID_UID), node.handle_pin(VALID_PIN)),
            ))
            sim_state = "DISARMED"

        # 2. Jeśli docelowy stan wymaga przejścia przez ARMED
        if target in ("ARMED", "OCCUPIED") and sim_state == "DISARMED":
            steps.append((
                "Wysłanie komendy ARM ➔ ARMED",
                lambda: node.handle_control_commands({"action": "ARM", "cmd_id": f"cli-{int(time.time())}"}),
            ))
            sim_state = "ARMED"

        # 3. Ostatni krok dla OCCUPIED lub ALARM
        if target == "OCCUPIED" and sim_state == "ARMED":
            steps.append((
                "Wykrycie obecności z 2 źródeł (kamera=1, PIR=1) ➔ OCCUPIED",
                lambda: node.process_sensor_data({
                    "temperature": 22.5,
                    "humidity": 45.0,
                    "lights": 400.0,
                    "noise": 50.0,
                    "motion_camera": 1,
                    "presence_pir": 1,
                }),
            ))
            sim_state = "OCCUPIED"
        elif target == "ALARM" and sim_state != "ALARM":
            steps.append((
                f"Symulacja nieznanej karty RFID ({BAD_UID}) ➔ ALARM",
                lambda: node.handle_rfid(BAD_UID),
            ))
            sim_state = "ALARM"

    print(f"\n🧭 Planowana trasa przejść z {node.state} do {target} ({len(steps)} krok/i):")
    for idx, (desc, action_fn) in enumerate(steps, start=1):
        print(f"   ▶ Krok {idx}/{len(steps)}: {desc}")
        action_fn()
        time.sleep(0.45)

    print(f"✅ Osiągnięto stan docelowy: {node.state}")
    return node


def menu_select_state(node: LabSentinelNode) -> LabSentinelNode:
    """Podmenu wyboru docelowego stanu maszyny."""
    state_map = {
        "1": "BOOT",
        "2": "DISARMED",
        "3": "ARMED",
        "4": "OCCUPIED",
        "5": "ALARM",
        "6": "LOCKDOWN",
    }
    print("\n--- Wybierz stan docelowy maszyny ---")
    print("  1. BOOT      (restart węzła -> automatyczne przejście do DISARMED)")
    print("  2. DISARMED  (rozbrojony)")
    print("  3. ARMED     (uzbrojony)")
    print("  4. OCCUPIED  (wykryto obecność)")
    print("  5. ALARM     (naruszenie + zapis dowodu MP4)")
    print("  6. LOCKDOWN  (blokada krytyczna)")

    raw = input("Wybierz numer (1-6) lub wpisz nazwę stanu: ").strip().upper()
    target = state_map.get(raw, raw)

    if target not in LabSentinelNode.states:
        print("❌ Nieznany stan maszyny — anulowano.")
        return node

    return transition_to_state(node, target)


def menu_sensors(node: LabSentinelNode):
    """Pozwala ręcznie ustawić odczyty czujników lub zasymulować błąd (None)."""
    print("\n--- Ręczna zmiana parametrów czujników (ENTER = domyślna, 'none' = awaria czujnika) ---")

    def parse_val(prompt: str, default, cast_fn):
        raw = input(prompt).strip()
        if not raw:
            return default
        if raw.lower() == "none":
            return None
        return cast_fn(raw)

    try:
        temp = parse_val("Temperatura [°C] (domyślnie 22.5): ", 22.5, float)
        hum = parse_val("Wilgotność [%] (domyślnie 45.0): ", 45.0, float)
        cam = parse_val("Kamera - ruch [0 / 1 / none] (domyślnie 1): ", 1, int)
        pir = parse_val("Czujnik PIR - obecność [0 / 1 / none] (domyślnie 1): ", 1, int)
    except ValueError:
        print("❌ Błędny format liczby — anulowano.")
        return

    payload = {
        "temperature": temp,
        "humidity": hum,
        "lights": 400.0,
        "noise": 50.0,
        "motion_camera": cam,
        "presence_pir": pir,
    }
    print(f"➡️ Wysyłam odczyt do węzła: {payload}")
    node.process_sensor_data(payload)


def main():
    node = create_node()

    try:
        while True:
            print_status_panel(node)
            print("1. Przejdź do wybranego stanu maszyny (przez wymagane stany pośrednie)")
            print("2. Zmień parametry czujników (Kamera, PIR, Temp, Wilgotność / błąd None)")
            print("3. Przeanalizuj 25 kroków (~6.25 s) z pliku people-detection.mp4")
            print("4. Przyłóż kartę RFID (domyślnie poprawna: A1:B2:C3:D4:E5)")
            print("5. Wpisz kod PIN (domyślnie poprawny: 4321)")
            print("6. Symuluj utratę sieci (przejście w tryb OFFLINE)")
            print("7. Przywróć sieć (połącz z MQTT i zsynchronizuj bufor SQLite)")
            print("0. Wyjście")

            choice = input("\nWybierz opcję: ").strip()

            if choice == "1":
                node = menu_select_state(node)

            elif choice == "2":
                menu_sensors(node)

            elif choice == "3":
                print("🎞️ Przetwarzanie ~6.25 s nagrania people-detection.mp4 (25 kroków co ~0.25 s)...")
                for i in range(25):
                    readings = node.generate_readings()
                    node.process_sensor_data(readings)
                    sec = node.video.cap.get(0) / 1000.0
                    print(
                        f"   Krok {i + 1:02d} (czas filmu ~{sec:4.2f} s): "
                        f"motion_camera={readings['motion_camera']}, presence_pir={readings['presence_pir']}"
                    )
                    time.sleep(0.1)

            elif choice == "4":
                uid = input(f"Podaj UID karty (ENTER = {VALID_UID}, 'bad' = nieznana): ").strip()
                if not uid:
                    uid = VALID_UID
                elif uid.lower() == "bad":
                    uid = BAD_UID
                node.handle_rfid(uid)

            elif choice == "5":
                pin = input(f"Podaj PIN (ENTER = {VALID_PIN}): ").strip() or VALID_PIN
                node.handle_pin(pin)

            elif choice == "6":
                print("🔌 Odłączam klienta MQTT...")
                node.client.loop_stop()
                node.client.disconnect()
                node.is_connected = False

            elif choice == "7":
                print("🌐 Wznawiam połączenie z brokerem MQTT...")
                try:
                    node.client.reconnect()
                    node.client.loop_start()
                    time.sleep(1.2)
                except Exception as e:
                    print(f"❌ Błąd połączenia z brokerem: {e}")

            elif choice == "0":
                print("Zamykanie symulatora...")
                break

            else:
                print("❌ Nieznana opcja.")

    finally:
        node.stop()


if __name__ == "__main__":
    main()