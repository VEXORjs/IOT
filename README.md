# LabSentinel — Autonomiczny System Kontroli Dostępu i Monitoringu

**LabSentinel** to mikroserwisowy system brzegowy (Edge IoT) realizujący nadzór środowiskowy, hybrydową detekcję obecności, dwuetapową kontrolę dostępu (RFID + PIN) oraz rejestrację dowodów wideo w stanie alarmowym. Projekt został zaprojektowany do uruchamiania w kontenerach Docker bez konieczności posiadania fizycznego sprzętu (emulacja czujników, aktuatorów i lokalnego wyświetlacza LCD).

---

##  Architektura Systemu

System składa się z 6 kontenerów zarządzanych przez **Docker Compose**:

1. **`init_setup`** – kontener inicjalizujący generujący certyfikaty TLS (CA + serwer) oraz pliki konfiguracyjne i reguły ACL dla brokera MQTT (`init_security.py`).
2. **`mqtt` (Eclipse Mosquitto)** – broker MQTT działający wyłącznie na szyfrowanym porcie `8883` (TLS 1.2), z wyłączonym dostępem anonimowym oraz separacją uprawnień ACL dla węzłów brzegowych i API.
3. **`labsentinel_app`** – autonomiczny węzeł brzegowy (`labsentinel_node.py`) realizujący maszynę stanów, odczyt czujników, detekcję ruchu OpenCV oraz buforowanie offline w bazie SQLite (`buffer.db`).
4. **`backend_api` (FastAPI)** – warstwa pośrednicząca (`backend_api.py`) subskrybująca tematy MQTT, zapisująca dane do InfluxDB, mierząca czas potwierdzeń `ACK` oraz udostępniająca REST API i interfejs webowy (`index.html`).
5. **`influxdb`** – baza danych szeregów czasowych przechowująca telemetrię środowiskową (`environment`) oraz historię zdarzeń bezpieczeństwa (`security_events`).
6. **`grafana`** – platforma wizualizacji z automatycznym provisioningiem źródła danych InfluxDB oraz gotowym dashboardem *LabSentinel - Monitoring*.

### Maszyna Stanów i Aktuatory

Węzeł brzegowy pracuje w oparciu o 6-stanową maszynę stanów (`transitions`), która zachowuje pełną autonomię również po utracie połączenia z brokerem MQTT:

| Stan | Opis | Światło | Wentylacja | Bariera | Syrena |
| :--- | :--- | :---: | :---: | :---: | :---: |
| **`BOOT`** | Inicjalizacja podsystemów węzła | `OFF` | `OFF` | `CLOSED` | `OFF` |
| **`DISARMED`** | Laboratorium otwarte (dostęp swobodny) | `ON` | `ON` | `OPEN` | `OFF` |
| **`ARMED`** | System uzbrojony, aktywny nadzór czujników | `OFF` | `OFF` | `CLOSED` | `OFF` |
| **`OCCUPIED`** | Wykryto obecność jednocześnie z kamery i PIR | `ON` | `ON` | `CLOSED` | `OFF` |
| **`ALARM`** | Naruszenie strefy lub błąd autoryzacji + zapis MP4 | `ON` | `OFF` | `LOCKED` | `ON` |
| **`LOCKDOWN`** | Blokada krytyczna wymuszona zdalnie | `OFF` | `OFF` | `LOCKED` | `ON` |

---

## Struktura Katalogów

```text
.
├── auth_config.json              # Biała lista kart RFID i zahashowane kody PIN (SHA-256 + sól)
├── backend_api.py                # Serwer FastAPI, klient MQTT i zapis do InfluxDB
├── cli_simulator.py              # Interaktywny symulator konsolowy węzła (CLI)
├── docker-compose.yaml           # Orkiestracja całego stosu usług
├── Dockerfile                    # Obraz kontenera dla backend_api i labsentinel_app
├── index.html                    # Lokalny panel webowy kontroli dostępu i telemetrii
├── init_security.py              # Generator certyfikatów TLS i reguł ACL Mosquitto
├── labsentinel_node.py           # Główna logika węzła brzegowego i maszyny stanów
├── people-detection.mp4          # Strumień wideo do detekcji ruchu OpenCV
├── requirements.txt              # Zależności Pythona
├── test_labsentinel.py           # Zestaw 19 testów jednostkowych i integracyjnych (pytest)
└── grafana/
    └── provisioning/
        ├── datasources/
        │   └── influxdb.yaml     # Konfiguracja połączenia Grafana -> InfluxDB
        └── dashboards/
            ├── dashboards.yaml   # Provider dashboardów Grafany
            └── labsentinel.json  # Definicja paneli telemetrii i zdarzeń
```

---

## Szybki Start (Docker Compose)

### Wymagania wstępne

* Zainstalowany **Docker** oraz **Docker Compose** (v2+).
* Plik `people-detection.mp4` umieszczony w katalogu głównym projektu.

### Uruchomienie jednym poleceniem

W katalogu głównym projektu wykonaj:

```bash
docker compose up --build -d
```

### Dostępne interfejsy i dane logowania

| Usługa | Adres URL | Dane dostępowe |
| :--- | :--- | :--- |
| **Panel Użytkownika (Web UI)** | `http://localhost:8000` | Karta RFID: `A1:B2:C3:D4:E5` \| PIN: `4321` |
| **Dokumentacja API (Swagger)** | `http://localhost:8000/docs` | Brak (dostęp lokalny) |
| **Grafana Dashboard** | `http://localhost:3000` | Login: `admin` \| Hasło: `admin` |
| **InfluxDB UI** | `http://localhost:8086` | Login: `admin` \| Hasło: `adminpassword123` |

### Przydatne komendy administracyjne

* Podgląd logów węzła brzegowego (wirtualny wyświetlacz LCD) i API:

  ```bash
  docker compose logs -f labsentinel_app backend_api
  ```
* Zatrzymanie wszystkich usług:

  ```bash
  docker compose down
  ```

---

## Interaktywny Symulator Konsolowy (CLI)

Do ręcznego testowania przejść maszyny stanów, awarii pojedynczych czujników (`None`) oraz trybu offline służy skrypt `cli_simulator.py`:

```bash
pip install -r requirements.txt
python cli_simulator.py
```

Symulator pozwala m.in. na automatyczne przeprowadzenie maszyny przez stany pośrednie, odłączenie sieci (buforowanie zdarzeń w `buffer.db`) oraz ponowne połączenie z brokerem MQTT w celu obserwacji automatycznej synchronizacji kolejki.

---

## Bezpieczeństwo i Schemat Tematów MQTT

* **Szyfrowanie i autoryzacja:** Komunikacja odbywa się po TLS (`port 8883`) z weryfikacją certyfikatu CA (`certs/ca.crt`). Anonimowe połączenia są zablokowane.
* **Ochrona haseł i PIN-ów:** Kody PIN są przechowywane w pliku `auth_config.json` wyłącznie w postaci skrótów z solą (`salt$sha256`), weryfikowanych w czasie stałym (`hmac.compare_digest`), i nigdy nie są logowane jawnym tekstem.
* **Schemat tematów MQTT (zgodny z ACL):**
  * `labs/{lab_id}/hardware/environment` – cykliczna telemetria środowiskowa (QoS 0).
  * `labs/{lab_id}/hardware/rfid` oraz `.../pin` – zdarzenia autoryzacji (QoS 1).
  * `labs/{lab_id}/events/state` – zmiany stanów maszyny i aktuatorów (QoS 1, `retain=True`).
  * `labs/{lab_id}/events/alarm` – powiadomienie alarmowe wraz ze ścieżką do pliku MP4 i sumą kontrolną `SHA-256` (QoS 1).
  * `labs/{lab_id}/control` oraz `.../response/{cmd_id}` – zdalne sterowanie i potwierdzenia `ACK` (QoS 1).

---

## Testy Automatyczne i Weryfikacja Metryk

Projekt zawiera zestaw **19 testów automatycznych** (`test_labsentinel.py`) weryfikujących przejścia maszyny stanów, odporność na awarie czujników (`None`), okno czasowe 10 s dla kodu PIN, pojemność bufora offline SQLite ($\ge 500$ rekordów), spójność skrótów `SHA-256` klipów dowodowych oraz czas odpowiedzi `ACK`:

```bash
pytest -v
```

### Podsumowanie zmierzonych metryk

* **Czas reakcji na komendy zdalne (`ACK`):** End-to-end przez REST API $\rightarrow$ MQTT TLS $\rightarrow$ węzeł brzegowy $\rightarrow$ `ACK` mieści się typowo w przedziale **$15\text{–}65\text{ ms}$** (wymaganie: $\le 400\text{ ms}$). Wartość `latency_ms` oraz flaga `within_400ms_sla` są zwracane w odpowiedzi każdego żądania `POST /api/command`.
* **Pojemność bufora offline:** Lokalna baza SQLite (`buffer.db`) przechowuje do **1000 najnowszych wpisów telemetrii** (wymaganie: min. 500) oraz **100% zdarzeń krytycznych** (alarmy, zmiany stanów, próby autoryzacji), opróżniając kolejkę natychmiast po wznowieniu sesji MQTT.
* **Stabilność cyklu telemetrii:** Węzeł publikuje ramki środowiskowe w stałym interwale $2.0\text{ s}$ (z zachowaniem ciągłości zapisu lokalnego niezależnie od stanu sieci).
* **Czas wdrożenia na czystym środowisku:** Pełne uruchomienie komendą `docker compose up --build -d` zajmuje **\~3 minuty** (wymaganie: $\le 20\text{ min}$).