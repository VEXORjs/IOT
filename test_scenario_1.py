from endpoint import Endpoint
import time


def run_scenario():
    print("--- ROZPOCZĘCIE SCENARIUSZA 1: Włamanie i błędny PIN ---")

    # Inicjalizacja systemu. Endpoint() z automatu przechodzi z BOOT do DISARMED
    system = Endpoint()
    print(f"Stan początkowy po uruchomieniu: {system.state}")

    # Krok 1: Zdalne uzbrojenie systemu (np. z panelu Grafany / komenda admina)
    print("\n[KROK 1] Uzbrajanie systemu...")
    system.handle_control_commands({"action": "ARM"})
    print(f"Aktualny stan: {system.state}")
    assert system.state == 'ARMED', "System nie uzbroił się poprawnie!"

    # Krok 2: Symulacja odczytów z czujników (Kamera widzi ruch, PIR wykrywa ciepło)
    print("\n[KROK 2] Symulacja ruchu w strefie (Kamera=1, PIR=1)...")
    mock_sensor_data = {
        "motion_camera": 1,
        "presence_pir": 1,
        "temperature": 22.5
    }
    system.process_sensor_data(mock_sensor_data)
    print(f"Aktualny stan: {system.state}")
    assert system.state == 'OCCUPIED', "System nie przeszedł w stan OCCUPIED po wykryciu ruchu!"

    # Krok 3: Intruz (lub pracownik w stresie) przykłada poprawną kartę
    # Zgodnie z auth_config.json, karta A1:B2:C3:D4:E5 jest na białej liście
    print("\n[KROK 3] Zbliżenie poprawnej karty RFID (A1:B2:C3:D4:E5)...")
    system.handle_rfid("A1:B2:C3:D4:E5")
    print(f"Oczekiwanie na PIN (timer uruchomiony): {system.auth_in_progress}")

    # Krok 4: Wpisanie błędnego kodu PIN
    print("\n[KROK 4] Wpisanie błędnego kodu PIN (9999)...")
    system.handle_pin("9999")

    # Weryfikacja ostateczna
    print(f"\nAktualny stan końcowy: {system.state}")
    if system.state == 'ALARM':
        print("✅ TEST ZALICZONY: System poprawnie wyzwolił ALARM.")
    else:
        print("❌ TEST NIEZALICZONY: Maszyna stanów zawiodła.")


if __name__ == "__main__":
    run_scenario()