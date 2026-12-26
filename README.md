# ha-ev-charger

Inteligentne ładowanie samochodu elektrycznego z nadwyżek fotowoltaiki — Home Assistant + AppDaemon + TinyTuya.

## Co to robi

Skrypt AppDaemon steruje ładowarką EV (protokół Tuya 3.5) lokalnie przez sieć domową. Co 30 sekund sprawdza stan instalacji i podejmuje decyzję:

| Tryb | Warunek | Działanie |
|------|---------|-----------|
| `MANUAL` | Automatyka wyłączona (`input_boolean.ev_automatyka` = off, suwak w nagłówku karty) | Skrypt nie wysyła do ładowarki **nic** - sterujesz ze Smart Life albo przyciskiem na wallboxie. Pomiary i liczniki energii dalej się aktualizują |
| `EPS_BACKUP` | Brak prądu z sieci — dom jedzie z magazynu (`Emergency power supply` lub `input_boolean.brak_sieci` = on) | Ładowarka natychmiast zatrzymana (ochrona falownika EPS 8 kW i magazynu awaryjnego) |
| `CAR_FULL` | Auto pobierało prąd w tym podłączeniu i samo przestało, nie wraca nawet po START | Auto uznane za naładowane: bez komend START i bez alarmu do odpięcia kabla, jedna ponowna próba po 3 h |
| `EMERGENCY` | Włączony ręcznie przez toggle w HA | Ładuj natychmiast na 13A (~9 kW), niezależnie od PV i cen - ale nie przy SOC magazynu poniżej 20% (`SOC_EMERGENCY_MIN`) |
| `NEGATIVE_PRICE` | Cena Pstryk < 0 zł/kWh (gdy `input_boolean.ev_ujemne_ceny` nie jest `off`) | Ładuj na 13A (~9 kW, bufor ~2 kW na dom przy przyłączu 11 kW) |
| `WINTER_NIGHT` | Tryb zimowy włączony i tańsza strefa G12W: dni robocze 22-6 i 13-15 (latem 15-17), soboty, niedziele i święta całą dobę | Ładuj do 10A z sieci |
| `GRID_LIMIT` | Tryb z ładowaniem z sieci, ale dom zajmuje przyłącze tak, że na auto nie zostaje 6A | Ładowarka wstrzymana, wraca przy zapasie 7,5A |
| `SOLAR` | SOC baterii ≥ 95% i nadwyżka ≥ 1,6 kW | Ładuj proporcjonalnie do nadwyżki (6–16A); nadwyżka = min(eksport PCC, PV − zużycie domu) + bias |
| `BATTERY_PRIORITY` | SOC < 95% | Czekaj, priorytet ładowania baterii |
| `IDLE` | Brak nadwyżek lub auto niepodłączone | Ładowarka wyłączona |

Tryby sprawdzane są w kolejności od góry. Wyłącznik automatyki ma pierwszeństwo przed wszystkim, a spośród trybów automatycznych najwyższy priorytet ma EMERGENCY.

**Ochrona przyłącza.** W trybach ładujących z sieci (`EMERGENCY`, `NEGATIVE_PRICE`, `WINTER_NIGHT`) prąd z tabeli jest tylko pułapem. Skrypt odejmuje od 11 kW (z zapasem 0,5 kW) to, co bierze dom bez auta, razem z ładowaniem magazynu z sieci, a na najbardziej obciążonej fazie (prądy PCC z falownika) pilnuje 16A z zapasem 1A. W dół schodzi od razu, w górę po minucie potwierdzenia. Gdy na auto nie zostaje minimum 6A, ładowanie staje (`GRID_LIMIT`). Przez 4 minuty po START, także gdy wallbox zacznie ładować sam po włożeniu kabla, prąd wynika z zapasu sprzed startu, bo wallbox zgłasza moc z opóźnieniem; realne przekroczenie limitu dalej schodzi do minimum od razu.

**Magazyn domowy zimą - reguły falownika.** Ładowanie magazynu z sieci nie jest w tym repo: ustawia je falownik w trybie Time of Use (reguły na wyświetlaczu, Home Assistant ich nie zmienia). Od 18.12.2026:

| Godziny | Moc ładowania magazynu | Dni | Okres |
|---|---:|---|---|
| 22-6 | 1800 W | wszystkie | 1.10-31.03 |
| 13-15 | 5000 W | pn-pt | 1.10-31.03 |
| 6-22 | 1000 W (magazyn stoi pełny) | so, nd | 1.11-28.02 |

W oknie reguły falownik ładuje do 100%, a potem magazyn stoi i nie oddaje prądu. Dla auta oznacza to, że w weekendy od listopada do lutego ładuje się ono prosto z sieci, a magazyn zostaje pełny na poniedziałek. W dzień roboczy w 13-15 ładowanie magazynu zajmuje część przyłącza i ogranicznik przycina auto, nie magazyn. Skrypt niczego tu nie zakłada na sztywno, bo zapas przyłącza liczy z pomiarów. Uzasadnienie wartości z danych zużycia jest w osobnym, prywatnym repo z analizami energii.

### Sterowanie ręczne - wyłącznik automatyki

Jesienią, przy słabym słońcu, auto trzeba czasem po prostu naładować. Tryb awaryjny tego nie załatwia, gdy magazyn domowy ma mniej niż 20% (skrypt chroni go przed drenażem), a ładowanie uruchomione ręcznie ze Smart Life skrypt zatrzymywał STOPem w ciągu 30 sekund. Dlatego jest wyłącznik:

- **Wyłączony** - skrypt nie wysyła do wallboxa niczego: ani START/STOP, ani prądu, nie czyści harmonogramu ustawionego w Smart Life, nie restartuje urządzenia i nie alarmuje. Tylko mierzy. Tryb awaryjny gaśnie razem z automatyką, żeby nie odpalił się sam godziny później. Sesja uruchomiona z aplikacji liczy energię od zera.
- **Włączony** - skrypt od razu (nie za 30 s) przejmuje stery i zapomina, co wysłał przed przerwą, bo prąd i START/STOP mogły zostać zmienione w aplikacji. Uwaga: przy SOC < 95% i braku nadwyżki oznacza to STOP ręcznie uruchomionej sesji.
- Brak encji `input_boolean.ev_automatyka` oznacza „włączona" - kod działa jak dawniej, zanim pomocnik powstanie.

Przy wyłączonej automatyce skrypt nie chroni magazynu domowego - falownik może pokrywać pobór auta z baterii aż do własnego progu rozładowania.

## Instalacja

### Wymagania

- Home Assistant (HAOS lub supervised)
- Add-on AppDaemon
- Ładowarka EV z protokołem Tuya 3.5
- Falownik Sofar HYD przez integrację [Solarman](https://github.com/davidrapan/ha-solarman) (profil `sofar_g3hyd.yaml`). **Jedna integracja na logger** - patrz pułapki
- Integracja [ha_Pstryk](https://github.com/balgerion/ha_Pstryk_card) (dynamiczne ceny energii, opcjonalna)

### Krok 1 — AppDaemon

W konfiguracji AppDaemon dodaj TinyTuya do `python_packages`:

```yaml
appdaemon:
  python_packages:
    - tinytuya
```

### Krok 2 — Secrets

Skopiuj `appdaemon/ev_charger_secrets.json.example` jako `ev_charger_secrets.json` do katalogu add-onu AppDaemon i uzupełnij danymi urządzenia:

```
/addon_configs/a0d7b954_appdaemon/ev_charger_secrets.json
```

> **Ważne:** AppDaemon mapuje `/config/` na swój własny katalog add-onu (`/addon_configs/a0d7b954_appdaemon/`), **nie** na główny `/config/` HA. Plik sekretów musi leżeć w katalogu add-onu, a nie w `/config/`.

```json
{
  "device_id": "TWOJ_DEVICE_ID",
  "device_ip": "192.168.X.X",
  "device_key": "TWOJ_LOCAL_KEY"
}
```

Jak pobrać Local Key — [instrukcja w dokumentacji TinyTuya](https://github.com/jasonacox/tinytuya#setup-wizard---getting-local-keys).

> **Jeśli masz plik w obu lokalizacjach** (`/config/ev_charger_secrets.json` i `/addon_configs/.../ev_charger_secrets.json`) — ten w `/config/` jest martwym artefaktem i można go usunąć. AppDaemon go nie widzi.

### Krok 3 — Skrypt

Skopiuj `appdaemon/apps/ev_charger.py` i `appdaemon/apps.yaml` do:
```
/addon_configs/a0d7b954_appdaemon/apps/
```

### Krok 4 — Helpery w HA

Utwórz przez UI (Settings → Helpers) — **nie przez YAML**:

| Typ | Entity ID | Opis |
|-----|-----------|------|
| Text | `input_text.ev_charger_status` | Status ładowarki |
| Text | `input_text.ev_charger_mode` | Aktywny tryb |
| Text | `input_text.ev_data` | JSON z danymi sesji |
| Toggle | `input_boolean.ev_tryb_zimowy` | Tryb zimowy (ładowanie z sieci w tańszej strefie G12W) |
| Toggle | `input_boolean.ev_tryb_awaryjny` | Tryb awaryjny (ładuj na maksa teraz) |
| Number | `input_number.ev_awaryjny_godziny` | Czas trybu awaryjnego (min: 0,5 / max: 8 / step: 0,5 / unit: h) |
| Button | `input_button.ev_archiwizuj_teraz` | Ręczna archiwizacja bieżącego miesiąca (opcjonalny, do testów/podglądu) |
| Toggle | `input_boolean.ev_ujemne_ceny` | Włącznik trybu ujemnych cen Pstryk (opcjonalny — brak encji oznacza „włączone"; ustaw `off` po przejściu na G12W) |
| Toggle | `input_boolean.ev_automatyka` | Wyłącznik automatyki: off = skrypt nie steruje ładowarką (opcjonalny - brak encji oznacza „włączona") |

### Krok 5 — Template sensory i utility meters

Dodaj zawartość `homeassistant/configuration.yaml` do swojego `/config/configuration.yaml` i zrestartuj HA.

Tworzone są m.in.:
- `sensor.ev_status_opis` — status ładowarki po polsku
- `sensor.ev_tryb_opis` — aktywny tryb po polsku
- `sensor.samowystarczalnosc_dzis` — samowystarczalność energetyczna dziś [%]
- `sensor.samowystarczalnosc_miesiac` — samowystarczalność energetyczna miesiąc [%]
- utility meters miesięczne: zużycie domu, produkcja PV, import, eksport

> Sensor `sensor.ev_historia_miesieczna` (archiwum miesiąc do miesiąca) jest publikowany przez AppDaemon, nie definiujesz go w YAML. Patrz sekcja [Historia miesięczna](#historia-miesiczna).

### Krok 6 — Dashboard

Dla archiwum miesiąc do miesiąca dodaj karty z `homeassistant/lovelace_ev_history_card.yaml` (wykres słupkowy + tabela + przycisk ręcznej archiwizacji). Wykres słupkowy wymaga karty `apexcharts-card` z HACS; tabela Markdown działa natywnie, bez HACS.

**Wyłącznik automatyki w nagłówku karty.** Suwak w nagłówku karty `entities` przełącza **wszystkie** przełączniki z karty naraz - u mnie był więc kopią „Ładuj na maksa" i „Tryb zimowy", a włączony włączał oba tryby jednocześnie. Frontend HA bierze do niego tylko wiersze z kluczem `entity` na najwyższym poziomie (sprawdzone w źródle `hui-entities-card.ts`, frontend 20260826.6). Wystarczy więc zostawić tam jedynie wyłącznik, a pozostałe przełączniki owinąć w wiersz warunkowy, który przy okazji chowa je, gdy automatyka jest wyłączona - i tak nic by wtedy nie robiły:

```yaml
type: entities
title: System EV i Magazyn
show_header_toggle: true          # przy jednym przełączniku domyślnie byłby ukryty
entities:
  - type: simple-entity           # podpis pod suwakiem; stan zamiast drugiego przełącznika
    entity: input_boolean.ev_automatyka
    name: Automat ładowania
  # ... sensory ...
  - type: conditional             # brak "entity" na górze = suwak nagłówka go nie widzi
    conditions:
      - condition: state
        entity: input_boolean.ev_automatyka
        state: "on"
    row:
      entity: input_boolean.ev_tryb_awaryjny
      name: ⚡ Ładuj na maksa
  - type: conditional
    conditions:
      - condition: state
        entity: input_boolean.ev_automatyka
        state: "on"
    row:
      entity: input_boolean.ev_tryb_zimowy
      name: ❄️ Tryb zimowy (tania strefa G12W)
```

Panel sterowania (toggle trybu awaryjnego/zimowego, status, statystyki) złóż z sensorów opisowych (`sensor.ev_status_opis`, `sensor.ev_tryb_opis`, `sensor.ev_moc_ladowania` itd.) w dowolnej karcie Entities — repo nie narzuca gotowego layoutu.

## Historia miesięczna

Utility meters i wewnętrzny licznik energii ładowarki zerują się 1. dnia miesiąca — bez archiwizacji dane poprzedniego miesiąca przepadały (trafiały tylko do logu). Skrypt zapisuje teraz zamknięty miesiąc do trwałego archiwum, dzięki czemu można cofać się w czasie i porównywać miesiąc do miesiąca.

**Jak to działa:**

- W każdej iteracji (co 30 s) skrypt zapamiętuje bieżące wartości liczników miesięcznych (`_um_snapshot`).
- Przy przełomie miesiąca — **zanim** wyzeruje licznik — archiwizuje snapshot z poprzedniej iteracji (stan na koniec starego miesiąca). Dzięki temu wynik nie zależy od tego, czy utility_meter zdążył się już zresetować.
- Po restarcie AppDaemona (pusty snapshot) używany jest fallback: atrybut `last_period` liczników utility_meter.
- Znacznik miesiąca (`ev_last_ym`) jest trwały, więc archiwizacja zadziała nawet, gdy serwer wstanie dopiero po 1. dniu miesiąca.

**Gdzie trzymane są dane:** plik `ev_charger_data.json` w katalogu add-onu AppDaemon, klucz `ev_history` (lista do 120 miesięcy ≈ 10 lat). To samo źródło, co liczniki energii — przeżywa restarty HA.

**Sensor:** AppDaemon publikuje `sensor.ev_historia_miesieczna` bezpośrednim POST-em do REST API rdzenia HA (AppDaemon `set_state` na `sensor.*` zwraca 400 w HA 2026.x — patrz docs, Problem 18). Stan = energia EV ostatniego zarchiwizowanego miesiąca, a atrybut `months` zawiera całe archiwum:

```json
{
  "ym": "2026-05",
  "ev_kwh": 142.6,
  "produkcja_kwh": 890.3,
  "zuzycie_kwh": 612.1,
  "import_kwh": 78.4,
  "eksport_kwh": 410.2,
  "samowystarczalnosc": 87.2
}
```

Wizualizacja (wykres + tabela) — patrz `homeassistant/lovelace_ev_history_card.yaml`.

**Ręczna archiwizacja (opcjonalna):** pierwszy wpis pojawia się dopiero przy najbliższym przełomie miesiąca. Aby zobaczyć/przetestować archiwum od razu, utwórz pomocnik `input_button.ev_archiwizuj_teraz` (przez UI) i dodaj kartę przycisku z `lovelace_ev_history_card.yaml`. Naciśnięcie archiwizuje bieżący (niezamknięty) miesiąc z aktualnymi danymi, bez resetu liczników — wpis jest idempotentny po `YYYY-MM`, więc przy realnym przełomie zostanie nadpisany wartością końcową.

## Poza ładowarką - inne automatyzacje domu

Repo trzyma też kilka automatyzacji Home Assistanta, które nie sterują ładowarką, ale korzystają z tych samych danych falownika. Wdraża się je przez `POST /api/config/automation/config/<id>` (treść YAML jako JSON); opis i powody są w nagłówku każdego pliku.

### Napięcie i pobór na fazach (`automation_napiecie.yaml`)

Zeszłej zimy napięcie na fazach potrafiło odjechać tak, że urządzenia przestawały działać, a o krótkich wyłączeniach prądu nie wiedziałem, bo dom jedzie wtedy z magazynu. Automatyzacja `napiecie_alarm` wysyła push na telefon:

| Sytuacja | Warunek | Push |
|----------|---------|------|
| Brak prądu z sieci | wszystkie fazy < 100 V przez 30 s | jeden komunikat, napięcia faz i SOC magazynu |
| Napięcie poza normą | faza < 207 V albo > 253 V przez 30 s (PN-EN 50160, 230 V ±10%) | która faza, ile V i co jest na niej podłączone |
| Powrót | 212-248 V przez 2 min | tylko po wcześniejszym alarmie (flagi `input_boolean.napiecie_alarm_l1/l2/l3`) |

Źródło to `sensor.sofar_logger_voltage_phase_r/s/t` z Solarmana (odczyt co ok. 6 s, więc krótszych szpilek nie widać). Histereza 207/212 i 253/248 V nie pozwala alarmowi migać przy granicy.

**Pobór domu na fazie.** Do sprawdzania, co jest podłączone na której fazie, służą pomocniki szablonowe `sensor.pobor_fazy_l1/l2/l3` = moc wyjścia falownika na fazie minus moc PCC na tej fazie (PCC dodatni = eksport). Sama strona sieci nic tu nie pokaże: Sofar HYD oddaje moc na każdą fazę osobno (np. 70 / 740 / 410 W) i sprowadza PCC każdej fazy prawie do zera. Suma trzech faz zgadza się z `sensor.sofar_logger_activepower_load_sys` co do kilkudziesięciu watów. Włączenie urządzenia o znanym obwodzie (bojler, pompa ciepła) potwierdziło, że L1/L2/L3 z rozdzielnicy to R/S/T falownika.

### Brak prądu z sieci - dom na magazynie (`automation_siec_eps.yaml`)

Przy zaniku sieci przełącznik Encor SwitchBox przepina dom na falownik i w domu tego nie widać, a to właśnie moment, żeby oszczędzać prąd. Pewnym sygnałem jest stan pracy falownika `sensor.sofar_logger_inverter_status` (rejestr 0x0404): `On-grid` przy sieci, `Emergency power supply` przy pracy wyspowej. Automatyzacja `siec_eps` wysyła push na oba telefony domowników: po 10 s pracy awaryjnej (SOC, pobór domu i szacunek czasu: (SOC - rezerwa EPS) × 15 kWh / pobór), przy spadku SOC poniżej 50, 30 i 15% oraz po powrocie sieci, z czasem trwania przerwy. Alarm napięcia przy zasilaniu awaryjnym milczy całkowicie.

**Pierwszy prawdziwy zanik (22.11.2026, 15:51).** Napięcie faz spadło do 0,3 V w tej samej sekundzie, w której falownik przeszedł na `Emergency power supply`, więc `voltage_phase_r/s/t` mierzy stronę sieci, nie szynę domu. Sieć wróciła po ok. 34 s, a falownik podłączył się do niej ponownie po kolejnych ~70 s (wymagany czas obserwacji sieci przed ponownym podłączeniem). Pushe `siec_eps` przyszły po 10 s od zaniku i po powrocie. Alarm napięcia wysłał wtedy trzy zbędne „Brak napięcia na fazie”: po 30 s napięcie było w połowie powrotu (148 V), więc warunek „wszystkie fazy < 100 V” nie zachodził. Stąd zasada: przy zasilaniu awaryjnym decyduje stan falownika, nie napięcie.

### Przeciążenie wyjścia falownika (`automation_falownik_przeciazenie.yaml`)

26.12.2026 dwa razy zgasł cały dom, choć sieć działała, a bezpieczniki zostały w górze. Na fazie L1 pracowały naraz duże urządzenia. Dom jest zasilany przez wyjście LOAD falownika także przy pracy z siecią, a Sofar HYD 8KTL-3PH ma na nim 11,6 A na fazę (maks. 12,8 A). Historia zdarzeń falownika pokazała `ID111` i `ID112` w minutach wybić oraz `ID110` wcześniej, bez gaszenia domu.

Automatyzacja `falownik_przeciazenie` ostrzega przy `ID110` albo gdy faza na wyjściu LOAD przekracza 3200 W przez minutę (najwyżej raz na 30 min, nie w godz. 23-6). Przy `ID111` i `ID112` wysyła push zawsze. Moc pochodzi z `sensor.sofar_logger_activepower_load_r/s/t_eps`, bo `sensor.pobor_fazy_*` liczy też ładowarkę auta. Kody zdarzeń zapisuje recorder.

### Odciążenie L1 bojlerem (`automation_bojler_odciazenie.yaml`)

Bojler (ok. 1460 W, faza L1) stoi na gniazdku Wi-Fi Tuya, więc HA może go wyłączyć, zanim falownik odetnie dom. `bojler_odciazenie` wyłącza gniazdko, gdy L1 ma ponad 3200 W przez 10 s, od razu ponad 3800 W albo przy `ID110` z L1 ponad 3000 W. Robi to także wtedy, gdy bojler nie grzeje, bo jego termostat mógłby się włączyć w trakcie. `bojler_wznowienie` włącza go po 10 minutach L1 poniżej 1600 W. Bojler wyłączony ręcznie zostaje wyłączony (flaga `input_boolean.bojler_wylaczony_przez_ha`). Po 3 godzinach bez włączenia przychodzi push. Sterowanie wymaga internetu (chmura Tuya), a przy nagłym dużym skoku może nie zdążyć.

### Archiwum powiadomień (`script_powiadomienie.yaml`)

Kliknięcie w powiadomienie na Androidzie otwiera aplikację HA i treść znika z telefonu. Dlatego wszystkie pushe (alarmy napięcia i braku sieci, szambo, watchdog falownika, powiadomienia o energii, a z AppDaemona alarmy ładowarki: `NOTIFY_SERVICE = "script/powiadomienie"` z zapasem `notify/notify`) idą przez wspólny skrypt `script.powiadomienie`: każdy push trafia też do dziennika HA (`logbook.log` na `input_text.archiwum_powiadomien`), a kliknięcie otwiera widok z kartą dziennika z 30 dni (`clickAction`).

**Pułapka: recorder z listą `include`.** Gdy w `recorder:` jest `include`, zapisywane są **tylko** wymienione encje, a wpisy `logbook.log` z `entity_id` spoza listy przepadają po cichu. Wykresy historii pokazują wtedy tylko bieżący stan. Nowe encje do historii trzeba dopisać do listy i zrestartować rdzeń HA. Napięcie i pobór na fazach zmieniają się co ok. 6 s, więc ich surowe stany przycina do 14 dni `automation_recorder_przytnij_fazy.yaml` (`recorder.purge_entities`); statystyki 5-min i godzinowe zostają.

### Szambo (`automation_szambo*.yaml`, `szambo_historia.py`, `szambo_zapis.sh`)

Alarm zapełnienia z odbiornika Aquilo w sieci lokalnej (bez chmury), watchdog ciszy czujnika (48 h) i trwała historia wywozów w CSV z podsumowaniem kosztów.

## Konfiguracja — ważne stałe

```python
SOC_THRESHOLD     = 95   # [%] poniżej - nie ładuj auta (ochrona baterii)
SOC_EMERGENCY_MIN = 20   # [%] w trybie EMERGENCY zatrzymaj gdy SOC < tej wartości
MIN_CURRENT_A     = 6    # [A] minimum ładowarki
MAX_CURRENT_A     = 16   # [A] maksimum ładowarki
EMERGENCY_CURRENT_A      = 13  # [A] tryb emergency (~9 kW, bufor 2 kW na dom)
NEGATIVE_PRICE_CURRENT_A = 13  # [A] ujemna cena — też z buforem na dom
START_SURPLUS_W   = 1600 # [W] min nadwyżka do startu (razem z SURPLUS_BIAS_W)
STOP_SURPLUS_W    = 1200 # [W] poniżej - zatrzymaj ładowanie (histereza)
SURPLUS_BIAS_W    = 1000 # [W] bufor doliczany do nadwyżki — start już przy ~0,6 kW eksportu
PCC_HISTORY_SIZE  = 3    # ile odczytów uśredniać (3 * 30s = 90s)
WATCHDOG_FROZEN_DP_THRESHOLD = 20  # iteracji WORKING+0W zanim watchdog ostrzeże (=10 min)
SWITCH_RETRY_ITERATIONS  = 4  # co ile iteracji ponawiać START/STOP przy niezgodności stanu
SWITCH_MAX_START_RETRIES = 3  # ile razy ponawiać START zanim skrypt odpuści (auto pełne?)
CURRENT_STEP_MARGIN_W = 250   # [W] histereza wokół progu stopnia prądu (w obie strony)
CURRENT_HOLD_ITERS    = 2     # ile iteracji nowy cel musi się utrzymać przed wysłaniem
CURRENT_FAST_DROP_A   = 3     # [A] spadek o tyle lub więcej idzie natychmiast (ochrona przyłącza)
CURRENT_VERIFY_ITERS  = 2     # ile iteracji tolerancji, zanim uznamy że prąd się nie przyjął
FROZEN_METRICS_THRESHOLD   = 10  # identycznych odczytów DP 102 = zawieszony wallbox (=5 min)
HEALTH_ACTIVE_GRACE_ITERS  = 6   # okno tolerancji migotania trybu przy wykrywaniu awarii
UNRESPONSIVE_CMD_THRESHOLD = 4   # ile komend bez efektu zanim powiadomimy o awarii
START_RETRY_COOLDOWN_ITERS = 60  # pauza po serii nieudanych STARTów (=30 min), potem próba znowu
WAKE_CYCLE_AFTER_ITERS     = 30  # WORKING bez poboru przez 15 min -> cykl budzenia sesji
WAKE_CYCLE_MAX_ATTEMPTS    = 2   # twardy limit budzeń (każdy STOP to cykl stycznika)
NOTIFY_SERVICE = "script/powiadomienie"  # push + archiwum w dzienniku HA (zapas: notify/notify)
CP_CONNECTED_MAX_V = 10.0    # [V] napiecie Control Pilot ponizej progu = auto podlaczone
```

Nadwyżka dla trybu SOLAR to `min(eksport PCC, PV − zużycie domu) + pobór ładowarki`, uśredniona przez 3 odczyty i powiększona o `SURPLUS_BIAS_W`. Samo PCC nie wystarcza, bo falownik hybrydowy w trybie self-use trzyma PCC blisko zera rozładowując magazyn i deficyt byłby niewidoczny (skrypt podkręcałby prąd kosztem baterii domowej). Przy imporcie nadwyżka jest ujemna (bez podłogi), dzięki czemu regulacja redukuje prąd i histereza STOP faktycznie działa. Pobór ładowarki doliczany jest **przed** uśrednianiem — inaczej średnia miesza próbki mierzone przy różnej mocy ładowania i prąd skacze tuż po starcie sesji (szczegóły: docs, Problem 19).

Sam prąd jest dodatkowo **wygładzany**, żeby ładowarka nie zmieniała nastawy co 30 sekund: histereza ±250 W wokół progu stopnia plus wymóg, by nowy cel utrzymał się przez 2 iteracje. Spadek o 3 A lub więcej idzie natychmiast, bo chroni przyłącze 11 kW. Bez tego wystarczało wahanie ±30 W przy nadwyżce stojącej na granicy stopnia, żeby prąd skakał w każdej iteracji (szczegóły: docs, Problem 23).

## Struktura plików

```
ha-ev-charger/
├── README.md
├── deploy.sh                          ← deploy przez SSH (backup + restart + rollback)
├── appdaemon/
│   ├── apps/ev_charger.py             ← główny skrypt sterujący
│   ├── apps.yaml                      ← rejestr aplikacji AppDaemon
│   └── ev_charger_secrets.json.example ← szablon danych urządzenia
├── homeassistant/
│   ├── configuration.yaml             ← template sensory + utility meters
│   ├── lovelace_ev_history_card.yaml  ← karty archiwum (wykres + tabela + przycisk)
│   ├── migracja_sofar.py              ← przejście z SolaX Modbus na Solarman (i wycofanie)
│   ├── automation_napiecie.yaml       ← push przy zaniku prądu i napięciu poza normą
│   ├── automation_siec_eps.yaml       ← push, gdy dom jedzie z magazynu (brak sieci)
│   ├── automation_recorder_przytnij_fazy.yaml ← przycinanie historii faz do 14 dni
│   ├── script_powiadomienie.yaml      ← wspólna wysyłka pushy z archiwum w dzienniku HA
│   ├── automation_szambo*.yaml        ← alarm, watchdog i historia szamba
│   ├── szambo_historia.py             ← podsumowanie historii wywozów
│   └── szambo_zapis.sh                ← dopisywanie zdarzeń do CSV
├── tests/
│   └── test_ev_charger.py             ← lekkie testy jednostkowe (bez zależności)
└── docs/
    └── ladowanie_ev_z_nadwyzek_pv.md  ← artykuł techniczny
```

## Sprzęt

- **Ładowarka:** dé EV Charger 11 kW WiFi Typ 2 (~1150 zł)
- **Falownik:** Sofar HYD 8 KTL-X G3
- **Magazyn:** Sofar BTS E15-DS5 (15 kWh)
- **Auto:** Citroën Spacetourer Electric 75 kWh
- **HA:** Synology NAS DS920+

## Kluczowe pułapki techniczne

- **Protokół Tuya 3.5** — Local Tuya nie obsługuje, jedyna droga to TinyTuya przez AppDaemon
- **Klucze DP jako stringi** — `dps.get("109")`, nie `dps.get(109)`
- **DP 151 (harmonogram) blokuje START** — skrypt czyści go przy każdym starcie i przed każdym START
- **Stan PAUSE** — gdy auto podłączone ale harmonogram wstrzymał ładowanie, ładowarka raportuje PAUSE zamiast IDLE; skrypt obsługuje oba stany jako "gotowy do ładowania"
- **Znak PCC Sofara** — w tej instalacji dodatni = eksport, ujemny = import; może być odwrotnie — weryfikuj empirycznie po każdej zmianie trybu falownika
- **Jeden logger falownika = jeden klient** - logger Solarman (192.168.50.15:8899) wpuszcza kilka połączeń naraz, ale odpowiedzi trafiają do wszystkich. Do 10.2026 czytały go jednocześnie SolaX Inverter Modbus i Solarman: SolaX dostawał ok. 60 cudzych ramek na minutę (`request ask for transaction_id=N but got id=M, Skipping`), a po restarcie HA 1.10.2026 nie postawił platformy sensorów (błąd `range(0, None)` w jego `sensor.py`) i przez 21 h encje SOC/PCC były niedostępne, choć wpis miał stan „loaded". Wyłączenie Solarmana na 27 min zbiło te błędy do zera. Skrypt czyta teraz tylko Solarmana; moc przychodzi w W i jest przeliczana na kW po atrybucie `unit_of_measurement`. Automatyzacja `sofar_watchdog` przeładowuje wpis Solarman po 10 min bez danych i wysyła push. Migracja HA: `homeassistant/migracja_sofar.py` (na sucho, `--apply`, `--rollback`)
- **Migotanie PCC** — wartość PCC oscyluje ±0,2 kW nawet przy stabilnej pracy; bez uśredniania skrypt niepotrzebnie zmienia prąd co 30 sekund
- **Samo PCC nie wystarcza do regulacji** — falownik hybrydowy w trybie self-use kompensuje deficyt z magazynu, trzymając PCC blisko zera; nadwyżkę liczymy jako `min(PCC, PV − dom)`, inaczej regulacja podkręca prąd kosztem baterii domowej
- **Dedup komend wymaga ponowień** — zapamiętywanie ostatnio wysłanego START/STOP chroni przed spamem, ale bez retry jedna zgubiona komenda blokuje sterowanie na stałe (patrz Problem 19)
- **Moc DP 102 × 100** — wartości mocy per faza są mnożone przez 100, `32` oznacza 3200W
- **DP 102 potrafi się „zamrozić"** — firmware dé EV Charger v2.9.4 czasami przestaje aktualizować cały blok pomiarów (L1/L2/L3 + pola `p`/`e`/`t`); status nadal `WORKING`, ale moc zwracana to 0 W mimo realnego ładowania. Lekarstwo: **Reboot z aplikacji Smart Life** (Settings → Reboot, nie Reset to Factory).
- **Ten sam firmware potrafi zawiesić się głębiej** — urządzenie odpowiada w sieci (ping OK, TinyTuya czyta bez błędu), ale zamrożone są też status DP 109 i wykonywanie komend DP 140: ani START, ani STOP nie robią nic. Trwało to 36 godzin (2026-08-10/11). Sygnatura rozstrzygająca: **surowy DP 102 identyczny co do bitu w kolejnych odczytach** — realne napięcie sieci i temperatura zawsze drgają, a trzy fazy nigdy nie mają tej samej wartości. Skrypt wykrywa to po 5 minutach, tworzy powiadomienie w HA **i wysyła push na telefon** (patrz Problem 24)
- **Samo wykrycie nie wystarcza** — awaria 18-19.08.2026 trwała 22,5 godziny mimo sześciu poprawnych alarmów, bo powiadomienie w panelu HA nikt nie oglądał; zmarnowane minimum 12,2 kWh nadwyżki. Dlatego alarm idzie teraz też pushem przez `script.powiadomienie` na oba telefony, ze wskazówką ręcznego Rebootu ze Smart Life
- **Dlaczego nie ma automatycznego restartu po LAN ani przez chmurę** — protokół lokalny TinyTuya nie zna komendy „reboot", a **DP 142** (`x_do_reboot`) zadziałał w testach tylko raz na sześć prób (1/6 to za mało na automat). Chmura Tuya z kolei nie ma publicznego modelu tego urządzenia (`{"category": "", "functions": [], "status": []}`), więc `xtend_tuya.call_api` zwraca `success` bez efektu — Smart Life używa prywatnego panelu producenta. Nieużywany kod auto-restartu został usunięty ze skryptu; zostaje wykrywanie zawieszenia + push → ręczny Reboot w Smart Life
- **Ręczny Reboot ze Smart Life nie restartuje całego urządzenia** — moduł WiFi/Tuya pracuje nieprzerwanie (nasłuch co 0,7 s nie zanotował ani jednej przerwy), resetowany jest wyłącznie moduł mocy. Sygnatura: `cp` w DP 106 spada z ~11,7 V do 0,0 V i wraca po ~3 sekundach. To pole to **napięcie Control Pilot**, nie wersja firmware: ~12 V = brak auta, ~9 V = podłączone, ~6 V = ładowanie
- **`IDLE` i `SLEEP` znaczą „nie widzę auta", a nie „gotowy do ładowania"** — i to jest najdroższa pomyłka w tym projekcie. 25.08.2026 auto stało odpięte od 10:25 do 15:34, a skrypt wysłał w tym czasie **72 komendy START do pustego gniazda** i rzucił **dwa fałszywe alarmy o awarii** (pierwszy wisiał pięć godzin). Watchdog zadziałał zgodnie z literą kodu: skrypt „chciał ładować", pomiar stał w miejscu (bo prąd nie płynął), więc uznał zawieszenie. **Fałszywy alarm jest groźniejszy niż zmarnowana energia** — powiadomienie mylące się przy każdym odpiętym aucie w słoneczny dzień przestaje być czytane, i wtedy przepada to prawdziwe
- **Rozstrzyga napięcie Control Pilot, nie status** — wallbox cały czas mówi, czy kabel siedzi w aucie (pole `cp` w DP 106). Próg `CP_CONNECTED_MAX_V` = 10 V leży w połowie między stanem A (~11,7 V, brak auta) i B (~8,6 V, podłączone). Gdy `cp` nie da się odczytać, skrypt zachowuje się jak dawniej — brak danych nie może zablokować ładowania
- **Tryb awaryjny ma próg SOC magazynu** - poniżej `SOC_EMERGENCY_MIN` (20%) nie ładuje, choć przełącznik świeci na „włączony", a na dashboardzie widać „Priorytet baterii". 22.09.2026 tak właśnie nie dało się naładować auta, a ładowanie uruchomione ręcznie skrypt zatrzymywał. Na takie sytuacje jest wyłącznik automatyki
- **Suwak w nagłówku karty `entities` to nie wyłącznik, tylko „przełącz wszystko"** - obejmuje każdy przełącznik z karty; jak zrobić z niego wyłącznik jednej encji, opisuje Krok 6
- **Tryb awaryjny przeżywa restart AppDaemona** — termin zakończenia (`ev_emergency_end`) jest zapisywany w `ev_charger_data.json`, więc restart AppDaemona (w tym `deploy.sh`) nie przerywa aktywnej sesji awaryjnej
- **Status `IDLEINS`** — stan przejściowy przy starcie sesji (`PAUSE → IDLE → IDLEINS → WORKING`, trwa ok. 9 s, znaczy „kabel włożony"). Nie był na żadnej liście stanów, więc `_decide()` widział go jako „auto niepodłączone", a zawieszenie w tym stanie byłoby dla watchdoga niewidoczne. Naprawione 20.08.2026
- **Status `WORKING` to deklaracja, nie fakt** — znaczy tylko tyle, że wallbox ma otwartą sesję, nie że auto pobiera prąd. Nie używać go jako jedynego dowodu, że ładowanie trwa; konfrontować ze świeżością danych, sprzężeniem zwrotnym z komend (DP 150) i realnym przepływem mocy
- **Auto po STOP-ie zamyka sesję i samo jej nie wznawia** — Stellantis (Citroën Spacetourer) wyświetla wtedy „ładowanie zakończone" i czeka na nową negocjację; przy wallboxie tkwiącym w `WORKING` trzeba wymusić cykl STOP → START, żeby przerwać sygnał na Control Pilot
- **DP 107 = `[6, 8, 10, 13, 16]`** — lista poziomów prądu; nierozstrzygnięte, czy to realne ograniczenie API, czy tylko presety w Smart Life. Skrypt zadaje dowolne 6-16 A, a `_verify_current` zaloguje WARNING, jeśli wallbox nie przyjmie wartości spoza tej listy
- **DP 102 ma ukryte pole `e` = energia sesji × 0,1 kWh** — niezależny od naszego liczenia `power × dt`, można użyć jako kontrolny licznik energii sesji
- **DP 105 = historia ostatniej sesji** — JSON z `t` (timestamp), `s/e` (start/end), `d` (duration), `c` (kWh × 10); aktualizowany przez wallbox po zakończeniu sesji
- **DP 151 a chmura Tuya** — wallbox po reboocie potrafi pobrać z chmury Tuya niezerowy harmonogram (`m:0` znaczy nieaktywny); skrypt czyści przy starcie sesji, dla bezpieczeństwa też przy każdym `initialize()` AppDaemona
- **Moc w DP 102 spóźnia się po START** - wallbox zgłasza 0 W jeszcze 60-90 s, a auto już pobiera prąd. Licznik sieci widzi auto od razu, więc regulator liczący dom z sieci bierze je za dom i sam się zatrzymuje (72 cykle START/STOP na noc, listopad 2026). Stąd rampa `START_SETTLE_ITERS`
- **`PAUSE` nie zawsze znaczy, że stoi** - po START status potrafi zostać `PAUSE`, a auto ładuje się dalej (bilans energii z nocy 4/5.11.2026). Dlatego w `PAUSE` ostatni START jest cofany jednym STOP, a moc w DP 102 razem ze stanem C na Control Pilot (5,6 V) przez 2 minuty liczy się jak `WORKING`
- **Helpery tylko przez UI** — encje zdefiniowane w YAML są read-only dla serwisów HA
- **Serwery Tuya dla Polski** — region "Central Europe", serwer Frankfurt AWS (nie Chiny)

Szczegóły w `docs/ladowanie_ev_z_nadwyzek_pv.md`.

## Deploy

Po każdej zmianie kodu użyj skryptu deploy (wymaga Git Bash lub WSL, SSH alias `ha` w `~/.ssh/config`):

```bash
./deploy.sh            # deploy z potwierdzeniem
./deploy.sh --force    # bez pytania (np. w skryptach)
./deploy.sh --dry-run  # podgląd planu bez zmian
```

Skrypt automatycznie: sprawdza składnię Python, tworzy backup z timestampem w `/addon_configs/a0d7b954_appdaemon/_backups/`, wgrywa pliki przez `scp`, restartuje AppDaemon i weryfikuje logi. W razie błędu oferuje rollback.

> **Uwaga:** backupy muszą leżeć **poza** folderem `apps/` — AppDaemon skanuje go rekurencyjnie i załadowałby stare pliki YAML z backupu jako dodatkowe aplikacje.

## Testy

Lekki runner bez zewnętrznych zależności (stubuje AppDaemon, TinyTuya i `requests`):

```bash
python tests/test_ev_charger.py
```

Pokrywa logikę decyzyjną (`_decide`, `_surplus_to_current`), liczenie nadwyżki przy deficycie i maskowaniu przez magazyn, ponowienia komend START/STOP, detekcję błędów TinyTuya, atomowość persystencji, limit 255 znaków `input_text.ev_data`, a także wykrywanie zawieszonego wallboxa, cykl budzenia sesji, weryfikację zadanego prądu i wyłącznik automatyki (zero komend przy sterowaniu ręcznym, natychmiastowy powrót sterowania). `./deploy.sh` uruchamia je automatycznie i przerywa wdrożenie, gdy któryś nie przejdzie.

Każdy test regresyjny nosi w komentarzu datę i opis zdarzenia, które go wymusiło — dzięki temu widać, przed czym konkretnie chroni dana asercja.

## Konfiguracja środowiskowa

Plik `appdaemon.yaml` nie jest w repo (konfiguracja środowiskowa). Po instalacji ustaw lokalizację i strefę czasową na wartości ze swojego HA (Settings → System → General):

```yaml
appdaemon:
  latitude: 52.1234       # Twoja szerokość geograficzna
  longitude: 20.5678      # Twoja długość geograficzna
  elevation: 95           # Wysokość n.p.m. [m]
  time_zone: Europe/Warsaw
```

Domyślna konfiguracja AppDaemon może mieć ustawione Amsterdam (`latitude: 52.38`, `longitude: 4.90`, `time_zone: Europe/Amsterdam`) — to błędne wartości dla Polski, które mogą wpłynąć na obliczenia astronomiczne (wschód/zachód słońca) jeśli je kiedyś używasz.

## Debugowanie

Logi AppDaemon (terminal HA lub SSH):

```bash
ha apps logs a0d7b954_appdaemon
```

> **Uwaga:** AppDaemon loguje przez supervisor HA, **nie** do pliku `.log` na dysku. Komenda powyżej to jedyna pewna droga do logów.

Domyślnie zwracane jest tylko ostatnie ~100 linii — do analizy historii trzeba podać `-n`:

```bash
ha apps logs a0d7b954_appdaemon -n 3000
```

Gdy ładowanie nie rusza mimo nadwyżki, najszybszy test to sprawdzenie, czy pomiary wallboxa **w ogóle się zmieniają**. Jeśli wszystkie odczyty są identyczne co do bitu, urządzenie jest zawieszone i żadna zmiana w skrypcie nie pomoże — potrzebny jest Reboot ze Smart Life:

```bash
ha apps logs a0d7b954_appdaemon -n 20000 | grep -oE "DP102_raw=.*" | sort | uniq -c
```

## Licencja

MIT
