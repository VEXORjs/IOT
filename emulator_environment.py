import paho.mqtt.client as mqtt
import random
import json
import cv2

# Adres brokera
broker_address = "localhost"
# Tworzenie klienta MQTT
client = mqtt.Client(client_id="Lab_thermometer")
client.connect(broker_address)


def simulate_temperature():
    """
    Symulacja odczytu wartosći temperatury

    :return:
    """
    # Generowanie wartości None, szansa 5 procent
    if random.random() < 0.05:
        return None

    # Rozkład normalny (wartość środkowa, odchylenie standardowe), wartość w stopniach C
    temperature = random.gauss(22.0,0.5)
    return temperature

def simulate_humidity():
    """
    Symulacja odczytu wartości wilgotności

    :return:
    """
    # Generowanie wartości None, szansa 5 procent
    if random.random() < 0.05:
        return None
    # Rozkład normalny (wartość środkowa, odchylenie standardowe), wartość w procentach
    humidity = random.gauss(45.0,1.0)
    return humidity

def simulate_lights():
    """
    Symulacja odczytu wartości światłą

    :return:
    """
    # Generowanie wartości None, szansa 5 procent
    if random.random() < 0.05:
        return None

    # Rozkład normalny (wartość środkowa, odchylenie standardowe), wartość w Lux
    light = random.gauss(400.0,5.0)
    return light

def simulate_noise():
    """
    Symulacja odczytu wartości poziomu dźwięku

    :return:
    """
    # Generowanie wartości None, szansa 5 procent
    if random.random() < 0.05:
        return None

    # Rozkład normalny (wartość środkowa, odchylenie standardowe), wartość w Lux
    light = random.gauss(50.0,5.0)
    return light


def simulate_pir():
    """
    Symulacja czujnika PIR
    Zwraca 1 wykryto zmianę, 0 brak ruchu lub None
    """
    if random.random() < 0.05:
        return None

    return 1 if random.random() < 0.1 else 0


# Detekcja ruchu
class VideoMotionDetector:
    def __init__(self, video_path="people-detection.mp4"):
        self.cap = cv2.VideoCapture(video_path)
        self.prev_frame = None

    def simulate_motion(self):
        """
        Analiza klatki wideo. Zwraca 1 (ruch), 0 (brak ruchu) lub None (błąd odczytu).
        """
        # Symulacja błędu sprzętowego
        if random.random() < 0.05:
            return None

        if not self.cap.isOpened():
            # Zabezpieczenie przed brakiem pliku
            return 0


        ret, frame = self.cap.read()

        # Zapętlamy wideo jezeli sie skonczylo
        if not ret:
            self.cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
            ret, frame = self.cap.read()
            if not ret:
                return 0

        # Konwersja do skali szarości i lekkie rozmycie w celu redukcji szumów
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        gray = cv2.GaussianBlur(gray, (21, 21), 0)

        motion = 0
        if self.prev_frame is not None:
            # Obliczenie różnicy między obecną a poprzednią klatką
            frame_delta = cv2.absdiff(self.prev_frame, gray)
            thresh = cv2.threshold(frame_delta, 25, 255, cv2.THRESH_BINARY)[1]

            # Jeśli ilość zmienionych pikseli przekracza próg (np. 500), uznajemy to za ruch
            if cv2.countNonZero(thresh) > 500:
                motion = 1

        self.prev_frame = gray
        return motion



# Inicjalizacja detektora
video_detector = VideoMotionDetector("people-detection.mp4")

environment_data = {
    "temperature" : simulate_temperature,
    "humidity" : simulate_humidity,
    "lights" : simulate_lights,
    "noise" : simulate_noise,
    "motion": video_detector.simulate_motion,
    "presence_pir": simulate_pir,

}

client.publish("labs/lab_01/hardware/environment", json.dumps(environment_data))