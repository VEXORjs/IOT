# LabSentinel — Autonomiczny System Kontroli Dostępu i Monitoringu

**LabSentinel** to mikroserwisowy system brzegowy (Edge IoT) realizujący nadzór środowiskowy, hybrydową detekcję obecności, dwuetapową kontrolę dostępu (RFID + PIN) oraz rejestrację dowodów wideo w stanie alarmowym. Projekt został zaprojektowany do uruchamiania w kontenerach Docker bez konieczności posiadania fizycznego sprzętu (emulacja czujników, aktuatorów i lokalnego wyświetlacza LCD).

---

##  Architektura Systemu

System składa się z 6 kontenerów zarządzanych przez **Docker Compose**:

1. **`init_setup`** – kontener inicjalizujący generujący certyfikaty TLS (CA + serwer) oraz pliki konfiguracyjne i reguły ACL dla brokera MQTT (`init_security.py`).
2. **`mqtt` (Eclipse Mosquitto)** – broker MQTT działający wyłącznie na szyfrowanym porcie `8883` (TLS 1.2), z wyłączonym dostępem anonimowym oraz separacją uprawnień ACL dla węzłów brzegowych i API.
3. **`labsentinel_app`** – autonomiczny węzeł brzegowy (`labsentinel_node.py`) realizujący maszynę stanów, odczyt czujników, detekcję ruchu OpenCV oraz buforowanie offline w bazie SQLite (`buffer.db`).
4. **`backend_api` (FastAPI)** – warstwa pośrednicząca (`backend_api.py`) subskrybująca tematy MQTT, zapisująca dane do InfluxDB, mierząca czas potwierdzeń `ACK` oraz udostępniająca REST API i interfejs webowy (`index.html`).
5. **`influxdb`** – baza danych szeregów czasowych przechowująca telemetrię środowiskową (`environment`), historię zdarzeń bezpieczeństwa (`security_events`) oraz analizę ruchu wideo (`video_motion`, `video_motion_intervals`).
6. **`grafana`** – platforma wizualizacji z automatycznym provisioningiem źródła danych InfluxDB; dashboard *LabSentinel - Monitoring* pokazuje telemetrię, katalog wszystkich 14 scenariuszy, ich wyniki i historię uruchomień oraz oś czasu i dokładne przedziały ruchu w nagraniu.

### Maszyna Stanów i Aktuatory

Węzeł brzegowy pracuje w oparciu o 6-stanową maszynę stanów (`transitions`), która zachowuje pełną autonomię również po utracie połączenia z brokerem MQTT:

Wszystkie wiadomości publikowane przez węzeł trafiają najpierw do trwałego outboxa SQLite (`app-data/buffer.db`), niezależnie od dostępności brokera. Rozmiar kolejki jest ograniczony do 64 MiB domyślnie i można go zmienić zmienną `BUFFER_MAX_SIZE_BYTES` w bajtach. Rozmiar oznacza sumę tematów i payloadów (z narzutem 32 B na wpis), a nie fizyczny rozmiar pliku SQLite. Po zapełnieniu bufora usuwana jest najstarsza telemetria, aby zrobić miejsce na nowe dane; zdarzenia krytyczne nie są automatycznie usuwane. Jeśli miejsca nie da się zwolnić bez usunięcia zdarzenia, nowy wpis jest odrzucany i błąd pojawia się w logu węzła. Normalnie wpisy są usuwane po ACK backendu potwierdzającym zapis do InfluxDB; brak ACK powoduje ponowienie, z wyjątkiem telemetrii odrzuconej przy przepełnieniu. Istniejący `buffer.db` jest migrowany bez usuwania zapisanych rekordów, ale przy starcie nadmiarowa telemetria może zostać usunięta, a zdarzenia są zachowywane. Zdarzenia RFID/PIN zapisują wyłącznie wynik weryfikacji — bez UID karty i jawnego PIN-u.

| Stan | Opis | Światło (przekaźnik / lx) | Hałas (dB) | Wentylacja | Bariera | Syrena |
| :--- | :--- | :---: | :---: | :---: | :---: | :---: |
| **`BOOT`** | Inicjalizacja podsystemów węzła | `OFF / 0` | `25` | `OFF` | `CLOSED` | `OFF` |
| **`DISARMED`** | Laboratorium otwarte (dostęp swobodny) | `ON / 400` | `45` | `ON` | `OPEN` | `OFF` |
| **`ARMED`** | System uzbrojony, aktywny nadzór czujników | `OFF / 0` | `15` | `OFF` | `CLOSED` | `OFF` |
| **`OCCUPIED`** | Wykryto obecność z kamery i PIR; po ustaniu ruchu obu czujników system automatycznie wraca do `ARMED` | `ON / 450` | `55` | `ON` | `CLOSED` | `OFF` |
| **`ALARM`** | Naruszenie strefy lub błąd autoryzacji + zapis MP4 | `ON / 500` | `92` | `OFF` | `LOCKED` | `ON` |
| **`LOCKDOWN`** | Blokada po 3 kolejnych błędnych PIN-ach lub komendzie zdalnej; poprawna karta i PIN przywracają `DISARMED` | `OFF / 0` | `70` przez 3 s, potem `22` | `OFF` | `LOCKED` | `ON` przez 3 s, potem `OFF` |

---

## Struktura Katalogów

```text
.
├── auth_config.json              # Biała lista kart RFID i zahashowane kody PIN (SHA-256 + sól)
├── backend_api.py                # Serwer FastAPI, klient MQTT i zapis do InfluxDB
├── docker-compose.yaml           # Orkiestracja całego stosu usług
├── Dockerfile                    # Obraz kontenera dla backend_api i labsentinel_app
├── index.html                    # Lokalny panel webowy kontroli dostępu i telemetrii
├── init_security.py              # Generator certyfikatów TLS i reguł ACL Mosquitto
├── labsentinel_node.py           # Główna logika węzła brzegowego i maszyny stanów
├── test_grafana_scenarios.py     # Pilnowanie spójności API z Backendem
├── people-detection.mp4          # Strumień wideo do detekcji ruchu OpenCV
├── requirements.txt              # Zależności Pythona
├── test_labsentinel.py           # Testy jednostkowe oraz test przepływu API -> ACK (pytest)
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
* Opcjonalnie `BUFFER_MAX_SIZE_BYTES` w `.env`, aby zmienić domyślny limit outboxa `67108864` B (64 MiB).

### Uruchomienie jednym poleceniem

Utwórz plik `.env` w katalogu głównym i skonfiguruj połączenie z InfluxDB. Plik `.env` jest ignorowany przez Git, więc nie dodawaj go do repozytorium.

Jeśli używasz już istniejącego katalogu `influxdb-data`, wartości `INFLUXDB_ORG` i `INFLUXDB_BUCKET` muszą dokładnie odpowiadać nazwom organizacji i bucketu zapisanym w tej bazie. Zmienne `DOCKER_INFLUXDB_INIT_*` działają tylko przy pierwszej inicjalizacji i nie zmieniają istniejącego wolumenu. Nie zakładaj, że nazwy to `a`, `labsentinel_org` lub `telemetry` — sprawdź je w UI InfluxDB (`http://localhost:8086`) i ustaw w lokalnym `.env`:

```dotenv
INFLUXDB_ORG=<istniejąca-nazwa-organizacji>
INFLUXDB_BUCKET=<istniejąca-nazwa-bucketu>
INFLUXDB_TOKEN=<lokalny-token-z-prawem-odczytu-i-zapisu>
EDGE_API_TOKEN=<losowy-token-do-wewnetrznego-api-wezla>
```

Jeśli log zawiera `organization name "..." not found`, skonfiguruj `INFLUXDB_ORG` zgodnie z nazwą istniejącej organizacji, a nie z nazwą bucketu. Po zmianie odtwórz API i Grafanę: `docker compose up -d --force-recreate backend_api grafana`. Nie usuwaj `influxdb-data` ani nie używaj `docker compose down -v`, aby zachować dane.

Po uzupełnieniu `.env` uruchom stos z katalogu głównego:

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

Każdy z 14 scenariuszy technicznych zapisuje próbki temperatury, wilgotności, światła oraz hałasu. Scenariusz **Pełny cykl ARMED -> OCCUPIED -> ARMED** wymusza oba sygnały ruchu na `1` przez 10 sekund, chroniąc je przed cyklicznymi odczytami czujników, a następnie ustawia je na `0` i sprawdza automatyczny powrót do `ARMED` bez komendy `ARM`. Wymuszenie wygasa automatycznie po 12 sekundach, jeśli scenariusz zostanie przerwany. Gdy MQTT działa, próbki zmieniają odczyty węzła przez `/api/command`; gdy broker jest niedostępny, backend wykonuje komendę przez tokenem chronione, wewnętrzne HTTP węzła. Węzeł działa wtedy lokalnie, a telemetria i zdarzenia są zachowywane w SQLite outbox i przekazywane do InfluxDB po odzyskaniu MQTT. Port `8001` nie jest publikowany na hoście; `EDGE_API_TOKEN` należy ustawić w `.env`, aby uwierzytelniać ruch między backendem i węzłem. Po zakończeniu każdego scenariusza rejestrowany jest odczyt przywracający.

W widoku **Scenariusze** uruchom **Analiza ruchu całego nagrania**, aby przetworzyć każdą klatkę `people-detection.mp4` i zapisać wynik w InfluxDB. Wykres krokowy z ostatnich 10 minut oraz tabela dokładnych czasów i indeksów klatek znajdują się w dashboardzie Grafany, w panelach **Ruch w nagraniu — oś czasu** i **Dokładne przedziały ruchu**. API udostępnia wynik pod `GET /api/video-motion-analysis`.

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

## Bezpieczeństwo i Schemat Tematów MQTT

* **Szyfrowanie i autoryzacja:** Komunikacja odbywa się po TLS (`port 8883`) z weryfikacją certyfikatu CA (`certs/ca.crt`). Anonimowe połączenia są zablokowane.
* **Ochrona haseł i PIN-ów:** Kody PIN są przechowywane w pliku `auth_config.json` wyłącznie w postaci skrótów z solą (`salt$sha256`), weryfikowanych w czasie stałym (`hmac.compare_digest`), i nigdy nie są logowane jawnym tekstem.
* **Schemat tematów MQTT (zgodny z ACL):**
  * `labs/{lab_id}/hardware/environment` – cykliczna telemetria środowiskowa (QoS 1; buforowana do ACK InfluxDB).
  * `labs/{lab_id}/hardware/rfid` oraz `.../pin` – zdarzenia autoryzacji (QoS 1).
  * `labs/{lab_id}/events/state` – zmiany stanów maszyny i aktuatorów (QoS 1, `retain=True`).
  * `labs/{lab_id}/events/alarm` – powiadomienie alarmowe wraz ze ścieżką do pliku MP4 i sumą kontrolną `SHA-256` (QoS 1).
  * `labs/{lab_id}/control` oraz `.../response/{cmd_id}` – zdalne sterowanie i potwierdzenia `ACK` (QoS 1).
  * `labs/{lab_id}/ingest/ack/{message_id}` – potwierdzenie API po udanym zapisie wiadomości z węzła do InfluxDB (QoS 1).

---

## Testy Automatyczne i Weryfikacja Metryk

Testy (`test_labsentinel.py`) obejmują maszynę stanów, odczyt kamery i PIR w pętli produkcyjnej, awarie czujników (`None`), uwierzytelnianie, bufor offline, dowody wideo oraz przepływ HTTP API → węzeł → ACK z symulacją warstwy MQTT:

```bash
pytest -v
```
