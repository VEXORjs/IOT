import json
import time
import paho.mqtt.client as mqtt
# Importujemy nasz scenariusz 1 z poprzedniego pliku
from test_scenario_1 import run_scenario

# Konfiguracja klienta MQTT dla interfejsu użytkownika
broker_address = "localhost"
client = mqtt.Client(client_id="CLI_Dashboard")

try:
    client.connect(broker_address)
    client.loop_start()  # Uruchamiamy w tle, by nie blokować menu
except Exception as e:
    print(f"⚠️ Uwaga: Brak połączenia z brokerem MQTT ({e}).")
    print("Funkcje wysyłania ręcznego (Opcje 3-5) mogą nie działać. Scenariusze zadziałają lokalnie.\n")


def manual_sensors():
    """Pozwala ręcznie spreparować i wysłać odczyty środowiskowe"""
    print("\n--- Ręczne sterowanie czujnikami (Wcisnij ENTER by pominąć parametr) ---")
    temp = input("Temperatura (np. 22.5): ")
    hum = input("Wilgotność (np. 45.0): ")
    cam = input("Wykrycie ruchu - Kamera (0 lub 1): ")
    pir = input("Wykrycie obecności - PIR (0 lub 1): ")

    payload = {}
    if temp: payload["temperature"] = float(temp)
    if hum: payload["humidity"] = float(hum)
    if cam: payload["motion_camera"] = int(cam)
    if pir: payload["presence_pir"] = int(pir)

    if payload:
        client.publish("labs/lab_01/hardware/environment", json.dumps(payload))
        print(f"✅ Wysłano spreparowane dane: {payload}")
    else:
        print("❌ Nie podano żadnych danych, przerwano.")


def manual_auth():
    """Ręczne wstrzykiwanie RFID i PIN"""
    print("\n--- Symulacja zdarzeń autoryzacji ---")
    print("1. Zbliżenie karty RFID")
    print("2. Wpisanie pinu z klawiatury")
    wybor = input("Wybierz akcję (1/2): ")

    if wybor == '1':
        uid = input("Podaj UID karty (np. A1:B2:C3:D4:E5): ")
        client.publish("labs/lab_01/hardware/rfid", json.dumps({"uid": uid}))
        print(f"✅ Wysłano zdarzenie RFID: {uid}")
    elif wybor == '2':
        pin = input("Podaj PIN (np. 4321): ")
        client.publish("labs/lab_01/hardware/pin", json.dumps({"pin": pin}))
        print("✅ Wysłano zdarzenie klawiatury (PIN).")


def system_control():
    """Ręczne sterowanie stanem systemu"""
    print("\n--- Zdalne sterowanie maszyną (Komendy) ---")
    print("1. Uzbrój system (ARM)")
    print("2. Blokada krytyczna (LOCKDOWN)")
    wybor = input("Wybierz komendę (1/2): ")

    if wybor == '1':
        client.publish("labs/lab_01/control", json.dumps({"action": "ARM", "cmd_id": int(time.time())}))
        print("✅ Wysłano żądanie uzbrojenia systemu.")
    elif wybor == '2':
        client.publish("labs/lab_01/control", json.dumps({"action": "LOCKDOWN", "cmd_id": int(time.time())}))
        print("🚨 Wysłano żądanie LOCKDOWN!")


def run_scenario_2_timeout():
    """Bonusowy, krótki scenariusz timeoutu w kodzie"""
    from endpoint import Endpoint
    print("\n--- ROZPOCZĘCIE SCENARIUSZA 2: Ucieczka / Brak PIN-u ---")
    system = Endpoint()
    system.handle_control_commands({"action": "ARM"})
    system.process_sensor_data({"motion_camera": 1, "presence_pir": 1})
    print("Karta odbita, odliczanie 10 sekund rozpoczęte...")
    system.handle_rfid("A1:B2:C3:D4:E5")

    print("Czekamy 11 sekund na upłynięcie czasu...")
    time.sleep(11)  # Oczekujemy na wyzwolenie self.auth_timeout w tle
    if system.state == 'ALARM':
        print("✅ TEST ZALICZONY: Brak pinu wymusił ALARM.")
    else:
        print("❌ TEST NIEZALICZONY.")


def main_menu():
    """Główna pętla programu"""
    while True:
        print("\n" + "=" * 45)
        print(" 🛡️ LabSentinel - Panel Kontrolny i Testowy 🛡️")
        print("=" * 45)
        print("--- ZAUTOMATYZOWANE SCENARIUSZE (OFFLINE) ---")
        print(" 1. Scenariusz 1: Włamanie i błędny PIN")
        print(" 2. Scenariusz 2: Przyłożenie karty i brak PIN-u")
        print("\n--- SYMULACJA RĘCZNA (WYMAGA BROKERA MQTT) ---")
        print(" 3. Sterowanie środowiskiem (Ruch, PIR, Temp)")
        print(" 4. Zbliżenie karty / Wpisanie PIN-u")
        print(" 5. Zdalne uzbrojenie / Lockdown")
        print(" 0. Wyjście z programu")
        print("=" * 45)

        wybor = input("Wybierz opcję: ")

        if wybor == '1':
            run_scenario()
        elif wybor == '2':
            run_scenario_2_timeout()
        elif wybor == '3':
            manual_sensors()
        elif wybor == '4':
            manual_auth()
        elif wybor == '5':
            system_control()
        elif wybor == '0':
            print("Zamykanie interfejsu...")
            client.loop_stop()
            client.disconnect()
            break
        else:
            print("❌ Nieprawidłowy wybór.")


if __name__ == "__main__":
    main_menu()