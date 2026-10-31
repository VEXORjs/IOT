import threading
import time
import paho.mqtt.client as mqtt
import json
import sqlite3
import hashlib
from transitions import Machine


class Endpoint:
    # Stany maszyny
    states = ['BOOT', 'DISARMED', 'ARMED', 'OCCUPIED', 'ALARM', 'LOCKDOWN']

    def __init__(self):
        # Konfiguracja maszyny stanów
        self.machine = Machine(model=self, states=Endpoint.states, initial='BOOT')
        self.is_connected = False

        # Definicje przejść
        self.machine.add_transition(trigger='system_ready', source='BOOT', dest='DISARMED')
        self.machine.add_transition(trigger='arm_system', source='DISARMED', dest='ARMED')
        self.machine.add_transition(trigger='detect_presence', source='ARMED', dest='OCCUPIED')
        self.machine.add_transition(trigger='auth_success', source=['ARMED', 'OCCUPIED', 'ALARM'], dest='DISARMED')
        self.machine.add_transition(trigger='auth_failed', source='*', dest='ALARM')
        self.machine.add_transition(trigger='trigger_lockdown', source='*', dest='LOCKDOWN')

        # Konfiguracja MQTT
        self.client = mqtt.Client()
        self.client.on_connect = self.on_connect
        self.client.on_disconnect = self.on_disconnect
        self.client.on_message = self.on_message

        # Baza danych offline (check_same_thread=False jest wymagane dla paho-mqtt, które używa własnych wątków)
        self.db = sqlite3.connect("buffer.db", check_same_thread=False)
        self.db.execute("CREATE TABLE IF NOT EXISTS events(czas TEXT, id_urzadzenia TEXT, dane_czujnikow TEXT)")

        # Zmienne dla mechanizmu autoryzacji
        self.auth_in_progress = False
        self.current_rfid = None
        self.auth_timer = None

        # Wczytanie białej listy
        try:
            with open("auth_config.json", "r") as f:
                config = json.loads(f.read())
                self.whitelist = config["whitelist_rfid"]
                self.pins = config["valid_pins"]
        except FileNotFoundError:
            print("Brak pliku konfiguracyjnego")
            self.whitelist = {}
            self.pins = {}

        # Przejście w stan początkowy po załadowaniu konfiguracji
        self.system_ready()

    def on_connect(self, client, userdata, flags, rc):
        if rc == 0:
            self.is_connected = True
            print("Połączono z brokerem MQTT")
            self.client.subscribe("labs/lab_01/#")
            # Automatyczna synchronizacja danych po odzyskaniu połączenia
            self.sync_offline_buffer()

    def on_disconnect(self, client, userdata, rc):
        self.is_connected = False
        print("Rozłączono z brokerem - tryb OFFLINE")

    def on_message(self, client, userdata, message):
        """Zarządzanie przyjmowanymi wiadomościami - Połączona logika"""
        topic = message.topic
        message_payload = message.payload.decode("utf-8")

        # Logika zapisu do bufora przy braku połączenia
        if not self.is_connected and "hardware" in topic:
            czas = str(int(time.time()))
            id_urzadzenia = topic.split("/")[-1]
            self.save_offline_event(czas, id_urzadzenia, message_payload)

        # Nawet w trybie offline przetwarzamy dane, aby maszyna stanów reagowała na zagrożenia
        try:
            data = json.loads(message_payload)
        except json.JSONDecodeError:
            return

        if topic == "labs/lab_01/hardware/environment":
            self.process_sensor_data(data)
        elif topic == "labs/lab_01/hardware/rfid":
            self.handle_rfid(data.get("uid"))
        elif topic == "labs/lab_01/hardware/pin":
            self.handle_pin(data.get("pin"))
        elif topic == "labs/lab_01/control":
            self.handle_control_commands(data)

    def save_offline_event(self, czas, id_urzadzenia, dane_czujnikow):
        """Zapis odebranych danych w przypadku braku sieci"""
        self.db.execute("INSERT INTO events(czas, id_urzadzenia, dane_czujnikow) VALUES (?, ?, ?)",
                        (czas, id_urzadzenia, dane_czujnikow))
        self.db.commit()

    def sync_offline_buffer(self):
        """Odczyt bufora SQLite i wysłanie danych do brokera po odzyskaniu połączenia"""
        cursor = self.db.cursor()
        cursor.execute("SELECT rowid, czas, id_urzadzenia, dane_czujnikow FROM events")
        rows = cursor.fetchall()

        if rows:
            print(f"Synchronizacja {len(rows)} zdarzeń z bufora offline do brokera MQTT...")
            for row in rows:
                rowid, czas, id_urzadzenia, dane = row

                # Publikujemy zakolejkowane wiadomości
                self.client.publish(f"labs/lab_01/hardware/{id_urzadzenia}", dane)

                # Usuwamy z bufora po poprawnym wypchnięciu do sieci
                cursor.execute("DELETE FROM events WHERE rowid = ?", (rowid,))

            self.db.commit()
            print("Synchronizacja bufora zakończona.")

    def check_presence(self, dane_czujnikow):
        """Warunek analizujący odczyty hybrydowe"""
        kamera = dane_czujnikow.get("motion_camera")
        pir = dane_czujnikow.get("presence_pir")

        # Odporność na błąd odczytu
        if kamera == 1 and pir == 1:
            return True
        return False

    def process_sensor_data(self, data):
        """Przetwarzanie napływających danych z czujników"""
        if self.state == 'ARMED' and self.check_presence(data):
            print("Wykryto obecność (Kamera + PIR). Oczekiwanie na autoryzację.")
            self.detect_presence()  # Wyzwolenie przejścia do OCCUPIED

    def handle_rfid(self, entered_uid):
        """Rozpoznawanie poprawnosci RFID"""
        if self.auth_in_progress or entered_uid not in self.whitelist:
            print("Błąd karty. Przejście w stan ALARM.")
            self.auth_failed()
            return

        print("Karta rozpoznana. Podaj PIN.")
        self.auth_in_progress = True
        self.current_rfid = entered_uid
        self.auth_timer = threading.Timer(10.0, self.auth_timeout)
        self.auth_timer.start()

    def handle_pin(self, entered_pin):
        """Sprawdzenie czy podany PIN jest przypisany do danego pracownika"""
        if not self.auth_in_progress:
            return

        if self.auth_timer:
            self.auth_timer.cancel()

        if self.pins.get(self.current_rfid) == entered_pin:
            print("Autoryzacja poprawna. System rozbrojony.")
            self.auth_success()
        else:
            print("Błędny PIN. Wyzwalam ALARM.")
            self.auth_failed()

        self.auth_in_progress = False
        self.current_rfid = None

    def auth_timeout(self):
        """Przekroczono 10 sekund na wpisanie PIN-u"""
        if self.auth_in_progress:
            print("Nie podano PIN-u w oknie czasowym. Wyzwalam ALARM.")
            self.auth_failed()
            self.auth_in_progress = False
            self.current_rfid = None

    def handle_control_commands(self, data):
        """Obsługa zewnętrznych komend sterujących"""
        action = data.get("action")
        if action == "LOCKDOWN":
            self.trigger_lockdown()
        elif action == "ARM":
            # Uzbrojenie możliwe tylko z poziomu DISARMED
            if self.state == 'DISARMED':
                self.arm_system()

        cmd_id = data.get("cmd_id")
        if cmd_id:
            self.client.publish(f"labs/lab_01/response/{cmd_id}",
                                json.dumps({"status": "success", "state": self.state, "cmd_id": cmd_id}))


if __name__ == "__main__":
    usage = Endpoint()
    usage.client.connect("localhost", 1883, 60)
    usage.client.loop_forever()