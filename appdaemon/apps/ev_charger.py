import appdaemon.plugins.hass.hassapi as hass
import tinytuya
import requests
import json
import datetime
import os
import time

# Dane urządzenia ładowarki — czytane z osobnego pliku secrets.
# UWAGA na mapowanie ścieżek AppDaemon: w środowisku add-onu "/config/"
# mapuje się na katalog add-onu (/addon_configs/a0d7b954_appdaemon/),
# NIE na główny katalog HA (/config/). Aktywny plik sekretów to:
#   /addon_configs/a0d7b954_appdaemon/ev_charger_secrets.json
# Zmienne środowiskowe EV_SECRETS_PATH / EV_DATA_PATH pozwalają podmienić
# ścieżki w testach jednostkowych (patrz tests/).
_SECRETS_PATH = os.environ.get("EV_SECRETS_PATH", "/config/ev_charger_secrets.json")
_PERSIST_PATH = os.environ.get("EV_DATA_PATH", "/config/ev_charger_data.json")
try:
    with open(_SECRETS_PATH) as _f:
        _secrets = json.load(_f)
    DEVICE_ID  = _secrets["device_id"]
    DEVICE_IP  = _secrets["device_ip"]
    DEVICE_KEY = _secrets["device_key"]
except FileNotFoundError:
    raise RuntimeError(f"Brak pliku {_SECRETS_PATH} — skopiuj .example i uzupełnij danymi!")
except KeyError as e:
    raise RuntimeError(f"Brakuje klucza {e} w {_SECRETS_PATH}")

PROTOCOL   = 3.5

DP_STATUS  = 109
DP_CURRENT = 150
DP_METRICS = 102
DP_SWITCH  = 140
DP_CHARGER_INFO = 106   # tabliczka + napięcie Control Pilot (pole "cp")

# --- Wykrywanie podłączonego auta (naprawa 2026-08-25) ---
# Powód: 25.08 auto stało odpięte od 10:25 do 15:34, a skrypt przez ten czas
# wysłał 72 komendy START do pustego gniazda i wygenerował DWA FAŁSZYWE ALARMY
# o awarii (pierwszy wisiał 5 godzin). Statusy IDLE i SLEEP figurowały w
# CHARGER_READY_STATES jako "gotowy do ładowania", a znaczą dokładnie odwrotnie:
# wallbox nikogo nie widzi. Fałszywy alarm jest groźniejszy niż zmarnowana
# energia — powiadomienie, które myli się przy każdym odpiętym aucie w słoneczny
# dzień, przestaje się czytać, i wtedy przepada to prawdziwe.
CP_CONNECTED_MAX_V = 10.0   # [V] poniżej = auto podłączone (patrz _car_connected)
CP_CHARGING_MAX_V  = 7.0    # [V] poniżej = stan C, auto chce prądu (5,6 V; samo podłączone 8,6 V)
#
# ZNANE OGRANICZENIE: gdyby zawieszenie zamroziło samo napięcie CP na wartości
# "brak auta", skrypt uwierzy wallboxowi i po podłączeniu auta nie zrobi nic ani
# nie zaalarmuje. Rozważałem siatkę czasową (alarm po godzinie mimo braku auta),
# ale odrzuciłem: DP 102 przy odpiętym aucie realnie stoi godzinami (25.08 ten
# sam odczyt trwał od 10:30 do 15:32), więc taka siatka produkowałaby dokładnie
# te fałszywe alarmy, które ta zmiana usuwa. Świadomie zostawiam ten scenariusz
# niepokryty — jest hipotetyczny, a fałszywy alarm był realny i kosztowny.

# --- Progi SOC baterii ---
SOC_THRESHOLD     = 95   # [%] poniżej - nie ładuj auta (ochrona baterii)
SOC_EMERGENCY_MIN = 20   # [%] w trybie EMERGENCY zatrzymaj gdy SOC spadnie poniżej

# --- Prąd ładowania ---
MIN_CURRENT_A       = 6    # [A] minimum wymagane przez ładowarkę
MAX_CURRENT_A       = 16   # [A] maksimum ładowarki
EMERGENCY_CURRENT_A = 13   # [A] tryb emergency (~9kW, bufor ~2kW na dom przy 11kW przyłączu)
# Ujemna cena: też zostaw bufor na dom — 16A = 11kW zjadłoby całe przyłącze.
NEGATIVE_PRICE_CURRENT_A = 13
PHASES              = 3
VOLTAGE             = 230

# --- Progi nadwyżki solarnej (z uwzględnieniem SURPLUS_BIAS_W) ---
START_SURPLUS_W = 1600   # [W] min nadwyżka (po doliczeniu biasu) do startu
STOP_SURPLUS_W  = 1200   # [W] poniżej - zatrzymaj ładowanie (histereza)

# Bufor zachęcający do startu: doliczany do realnej nadwyżki.
# Dzięki temu auto startuje już przy ~0.6 kW realnego eksportu (1.6 - 1.0)
# zamiast czekać na pełne 1.6 kW. Przy imporcie surplus_w jest UJEMNY
# (plus bias) — bez floora, żeby regulacja widziała wielkość deficytu.
SURPLUS_BIAS_W = 1000

# --- Uśrednianie nadwyżki (wygładzanie migotania PCC) ---
PCC_HISTORY_SIZE = 3     # ile ostatnich odczytów uśredniać (3 * 30s = 90s)

# --- Wygładzanie zmian prądu (ograniczenie "pikania" wallboxa) ---
# Bez strefy nieczułości sterownik gonił szum: przy nadwyżce oscylującej wokół
# granicy stopnia (1 A = 690 W) int() przerzucał cel tam i z powrotem —
# zaobserwowane 2026-07-28: 10A -> 11A -> 10A w ciągu 60 sekund.
# Drugi powód: auto dochodzi do zadanego prądu z opóźnieniem ~1 min, a jego
# pobór wraca do wyliczenia nadwyżki. Pętla szybsza niż obiekt, którym steruje,
# sama generuje oscylacje — dlatego zmianę trzeba potwierdzić przed wysłaniem.
CURRENT_STEP_MARGIN_W = 250   # [W] histereza wokół progu stopnia (w obie strony)
CURRENT_HOLD_ITERS    = 2     # ile iteracji nowy cel musi się utrzymać (2 x 30s)
# Duży spadek idzie natychmiast — chroni przyłącze 11 kW, gdy nagle ruszy
# pompa ciepła albo piekarnik. Małe redukcje wygładzamy: krótkie zejście
# w magazyn domowy jest akceptowalne (decyzja Tomka, 2026-07-28), a rzadsze
# zmiany oznaczają spokojniejszą ładowarkę.
CURRENT_FAST_DROP_A   = 3     # [A] spadek o tyle lub więcej -> bez czekania
# Weryfikacja sprzężenia zwrotnego: DP 150 mówi, jaki prąd wallbox faktycznie
# ma ustawiony. Bez porównania z tym, co wysłaliśmy, komenda do zawieszonego
# urządzenia wygląda jak sukces (set_value nie rzuca wyjątkiem). 2 iteracje
# tolerancji, bo wallbox raportuje nową wartość z opóźnieniem.
CURRENT_VERIFY_ITERS  = 2

# Ile razy czyścić harmonogram DP 151 wpychany przez chmurę Tuya, zanim
# odpuścimy. Limit chroni przed ping-pongiem komend co 30 s, gdyby chmura
# uparcie wracała ze swoim ustawieniem.
SCHEDULE_CLEAR_MAX    = 5
# Po tylu iteracjach z czystym harmonogramem uznajemy sprawę za załatwioną
# i licznik czyszczeń rusza od zera — inaczej jedno wpychanie dziennie
# wyczerpałoby limit po kilku dniach pracy AppDaemona.
SCHEDULE_CLEAR_RESET_ITERS = 20

# --- Ponowienia komendy switch (START/STOP) ---
# Dedup po _last_sent_switch chroni przed spamem (Problem 13), ale bez
# ponowień jedna zgubiona/nieskuteczna komenda blokowała sterowanie na stałe.
SWITCH_RETRY_ITERATIONS  = 4   # co ile iteracji ponawiać przy niezgodności (4 x 30s = 2 min)
SWITCH_MAX_START_RETRIES = 3   # ile razy ponawiać START zanim odpuścimy (auto może być pełne)
# STOP ponawiamy dłużej (ochrona magazynu), ale też z limitem — każdy STOP to
# cykl stycznika wallboxa, a wieczne klikanie było oryginalnym Problemem 13.
SWITCH_MAX_STOP_RETRIES  = 5   # 5 x 2 min = 10 minut prób, potem głośny ERROR
# Odpuszczenie prób STARTu nie może być wieczne. 2026-08-10: po trzech
# nieudanych próbach skrypt zamilkł na resztę dnia, choć nadwyżka sięgała
# 8,6 kW. Reset licznika był osiągalny wyłącznie przez gałąź nieaktywnego
# trybu, w którą przy trwałej nadwyżce w ogóle się nie wchodzi.
START_RETRY_COOLDOWN_ITERS = 60   # 30 min ciszy, potem kolejna seria prób

# --- Budzenie sesji, gdy wallbox pracuje, a auto nie pobiera ---
# Status WORKING mówi tylko tyle, że wallbox ma otwartą sesję — nie że auto
# bierze prąd. Gdy auto zaśnie (Stellantis po STOPie zamyka sesję i sam jej
# nie wznawia), warunek `not charger_working` nigdy nie jest prawdziwy, więc
# skrypt nie ma jak wysłać STARTu. Jedyne wyjście to cykl STOP -> START, który
# przerywa sygnał na Control Pilot i zmusza auto do nowej negocjacji.
WAKE_CYCLE_AFTER_ITERS  = 30   # 15 min WORKING+0W przy aktywnej chęci ładowania
WAKE_CYCLE_MAX_ATTEMPTS = 2    # twardy limit — każdy STOP to cykl stycznika (Problem 13)

# --- Cena energii ---
NEGATIVE_PRICE_THRESHOLD = 0.0
# Opcjonalny przełącznik w HA (brak encji = włączony, "off" = wyłączony).
# Pozwala wyłączyć ładowanie z ujemnych cen Pstryk po przejściu na PGE G12W
# bez edycji skryptu.
NEGATIVE_PRICE_ENTITY = "input_boolean.ev_ujemne_ceny"

# --- Interwał pętli, całkowanie energii i ograniczenie szumu ---
UPDATE_INTERVAL_S   = 30
MAX_ENERGY_DT_S     = 120.0  # górny limit dt dla całkowania (ochrona przed skokiem czasu)
PERSIST_FLUSH_ITERS = 10     # co ile iteracji ładowania zapisywać liczniki na dysk (5 min)
LOG_HEARTBEAT_ITERS = 20     # co ile iteracji logować stan mimo braku zmian (10 min)

# --- Watchdog zamrożonego DP 102 (firmware quirk dé EV v2.9.4) ---
# Gdy w aktywnym trybie ładowania status=WORKING ale moc=0W przez N
# iteracji — wallbox prawdopodobnie zamroził pomiar. Lekarstwo:
# Reboot z aplikacji Smart Life. Watchdog tylko ostrzega w logach.
WATCHDOG_FROZEN_DP_THRESHOLD = 20  # 20 × 30s = 10 minut
# Po ilu iteracjach WORKING+0W przestajemy wierzyć w zero i do obliczenia
# nadwyżki podstawiamy ostatnią znaną moc. Bez tego zamrożony pomiar wygląda
# jak wielki deficyt i skrypt STOPuje realnie trwającą sesję (zamiast dać
# watchdogowi dojść do progu i ostrzec). 2 iteracje = 1 min, czyli więcej niż
# normalna chwila negocjacji auto-wallbox tuż po starcie.
FROZEN_DP_FALLBACK_ITERS = 2

# --- Wykrywanie zawieszenia wallboxa (awaria 2026-08-11) ---
# Firmware dé EV potrafi zawiesić się tak, że urządzenie odpowiada w sieci
# (ping OK, tinytuya czyta bez błędu), ale nie aktualizuje DPS i nie wykonuje
# ŻADNYCH komend — ani START, ani STOP. Trwało to 36 godzin, bo skrypt patrzył
# wyłącznie na power_w == 0, co wygląda identycznie jak auto, które legalnie
# nie pobiera. Sygnatura rozstrzygająca leżała w danych przez cały czas:
# DP 102 identyczny CO DO BITU w kolejnych odczytach. Realne napięcie sieci
# i temperatura obudowy zawsze drgają, a trzy fazy nigdy nie mają dokładnie
# tej samej wartości — zamrożona próbka z awarii to
# {"L1":[2430,0,0],"L2":[2430,0,0],"L3":[2430,0,0],"t":330,...} przez 36 h.
FROZEN_METRICS_THRESHOLD = 10   # 10 × 30 s = 5 min bez zmiany DP 102
# Alarmujemy tylko gdy skrypt w ogóle chce ładować — inaczej spokojny postój
# (auto odpięte, noc) wyglądałby jak awaria. To OKNO tolerancji, nie warunek
# "tryb aktywny w tej iteracji": nadwyżka stojąca na granicy progu przerzuca
# tryb SOLAR/IDLE co kilka iteracji i twardy warunek kasowałby wykrycie
# (2026-08-11 12:27: licznik wyzerował się przy stanie 40).
HEALTH_ACTIVE_GRACE_ITERS = 6   # 3 min od ostatniej chęci ładowania
# Komendy bez efektu — wspólny licznik dla START i STOP. Osobne liczniki nie
# łączyły kropek: wallbox ignorował START (2026-08-10) i STOP (2026-08-11),
# a każdy licznik z osobna mieścił się w swoim limicie i milkł.
UNRESPONSIVE_CMD_THRESHOLD = 4
HEALTH_NOTIFY_ID = "ev_charger_awaria"

# Push na telefon. Panel HA zostaje jako drugi kanał: awaria 18-19.08 przeleżała
# tam 22 godziny niezauważona, więc telefon jest teraz kanałem podstawowym.
# "notify/notify" to grupa rozsyłająca na WSZYSTKIE zarejestrowane telefony
# (u nas dwa) — i tak ma być, decyzja Tomka 2026-08-20: im więcej par oczu, tym
# mniejsza szansa, że awaria znów przeleży dobę. Gdyby kiedyś miało trafiać
# tylko do jednej osoby, dostępne są też usługi per urządzenie:
# notify/mobile_app_tomek_vivo_x300_pro, notify/mobile_app_ola_pixel_10_pro.
# Od 2026-11-22 push idzie przez script.powiadomienie (homeassistant/script_powiadomienie.yaml):
# wpis w dzienniku HA (widok „Powiadomienia”) i klik w push otwiera to archiwum, bo zwykły
# klik w Androidzie otwierał HA i treść ginęła. Odbiorcy: Tomek i Ola (od 2026-12-26
# jej nowy telefon, Pixel 10 Pro).
# Gdy skryptu nie ma albo wywołanie padnie, zapas: bezpośrednio notify/notify.
NOTIFY_SERVICE = "script/powiadomienie"
NOTIFY_FALLBACK_SERVICE = "notify/notify"
NOTIFY_ODBIORCY = ["mobile_app_tomek_vivo_x300_pro", "mobile_app_ola_pixel_10_pro"]

# Tryby, w których skrypt świadomie chce ładować.
ACTIVE_CHARGING_MODES = ("SOLAR", "EMERGENCY", "NEGATIVE_PRICE", "WINTER_NIGHT")

# --- Praca wyspowa / brak sieci (EPS) ---
# Gdy falownik przechodzi na zasilanie awaryjne z magazynu (Encor SwitchBox),
# nie wolno ładować auta (ryzyko przeciążenia EPS 8 kW lub drenażu magazynu 15 kWh).
SENSOR_INVERTER_STATUS = "sensor.sofar_logger_inverter_status"
EPS_INVERTER_STATUS    = "Emergency power supply"
GRID_OUTAGE_ENTITY     = "input_boolean.brak_sieci"
EPS_MODE               = "EPS_BACKUP"

# --- Wyłącznik automatyki (2026-09-22) ---
# Powód: 22.09 rano magazyn miał 18% SOC, tryb awaryjny był włączony, ale
# wstrzymany progiem SOC_EMERGENCY_MIN. Ładowanie uruchomione ręcznie ze Smart
# Life (07:34, 7,9 kW) skrypt zatrzymywał STOPem w 30 sekund. Jesienią, przy
# słabym słońcu, auto trzeba czasem po prostu naładować - a nie było sposobu,
# żeby powiedzieć skryptowi "teraz steruję ja".
# Wyłączony = skrypt nie wysyła do wallboxa NICZEGO (START/STOP, prąd,
# czyszczenie harmonogramu, restart), tylko mierzy i publikuje dane.
# Brak encji (get_state -> None) oznacza "włączona" - kod wdrożony przed
# utworzeniem pomocnika działa jak dotąd.
AUTOMATION_ENTITY = "input_boolean.ev_automatyka"
MANUAL_MODE       = "MANUAL"

# --- Tryb zimowy: ładowanie z sieci w tanich strefach G12W (2026-10-22) ---
# Do 10.2026 tryb zimowy znał tylko okno 22-6. Dystrybucja jest już w G12W
# (PGE Dystrybucja), od 1.12.2026 także sprzedaż - a G12W ma tanią całą dobę
# w soboty, niedziele i święta oraz drugie okno w dzień. Sezon taryfy wyznaczają
# daty (lato 1.04-30.09, zima 1.10-31.03), nie zmiana czasu. Godziny lokalne.
WINTER_MODE_ENTITY  = "input_boolean.ev_tryb_zimowy"
# Wallbox daje ok. 90% zadanego prądu, więc 10 A to realnie 6,2 kW. Decyzja
# z 2026-11-06: nie podnosimy, zostaje rezerwa na mroźniejsze noce.
WINTER_MAX_CURRENT  = 10      # [A] górny pułap; ogranicznik przyłącza może zejść niżej
G12W_SUMMER_MONTHS  = range(4, 10)            # kwiecień-wrzesień
G12W_CHEAP_WINTER   = ((22, 6), (13, 15))     # (od, do) - "do" wyłącznie
G12W_CHEAP_SUMMER   = ((22, 6), (15, 17))
# Święta ustawowo wolne (MM-DD). 24.12 jest dniem wolnym od 2025 r. - zakładam,
# że taryfa PGE traktuje go jak inne święta (zapis "dni ustawowo wolne od pracy");
# niesprawdzone w samej taryfie.
G12W_FIXED_HOLIDAYS = ("01-01", "01-06", "05-01", "05-03", "08-15", "11-01",
                       "11-11", "12-24", "12-25", "12-26")

# --- Ochrona przyłącza przy ładowaniu z sieci (2026-10-22) ---
# Powód: tryb zimowy dawał stałe 10 A (6,9 kW) bez patrzenia na dom. Zimą
# w nocy falownik ładuje magazyn z sieci (ToU od 18.12.2026: 22-6 1,8 kW, 13-15 pn-pt 5 kW;
# reguły są w falowniku, opis w README, sekcja „Magazyn domowy zimą”),
# a pompy ciepła przy mrozie biorą kilka kW - razem łatwo wyjść ponad 11 kW.
# Pompy są jednofazowe, więc pilnujemy też najbardziej obciążonej fazy.
GRID_LIMIT_W          = 11000   # [W] moc przyłączeniowa
GRID_LIMIT_MARGIN_W   = 500     # [W] zapas na skoki między odczytami
PHASE_LIMIT_A         = 16      # [A] 11 kW / 3 fazy
PHASE_LIMIT_MARGIN_A  = 1       # [A]
# Prąd w górę dopiero z zapasem i po potwierdzeniu - w dół od razu.
GRID_UP_MARGIN_A      = 0.5
# Gdy na auto nie zostaje nawet MIN_CURRENT_A: najpierw schodzimy do minimum,
# STOP dopiero po tylu iteracjach (czajnik nie powinien klikać stycznikiem),
# a wznowienie wymaga zapasu ponad minimum.
GRID_STOP_CONFIRM_ITERS = 2
GRID_RESUME_MARGIN_A  = 1.5
GRID_LIMIT_MODE       = "GRID_LIMIT"
# Po START wallbox zgłasza 0 W jeszcze 60-90 s, a auto już ciągnie prąd, więc
# pobór auta wyglądał jak dom: zapas spadał, skrypt dawał STOP, zapas wracał
# i tak w kółko, 72 cykle na noc (noce 4/5 i 5/6.11.2026). Przez ten czas prąd
# zostaje taki, jaki pozwalał zapas sprzed startu. Realne przekroczenie limitu
# na sieci albo fazie dalej schodzi do minimum od razu.
START_SETTLE_ITERS    = 8       # 8 × 30 s = 4 min, rampa auta z logu to ok. 3,5 min
# Noc 4/5.11.2026: wallbox stał w PAUSE, a auto ładowało się aż do odpięcia.
# Moc > 0 w DP 102 razem ze stanem C na Control Pilot przez tyle odczytów znaczy
# ładowanie mimo statusu. Mniej to może być ogon po STOP.
HIDDEN_CHARGE_ITERS   = 4       # 4 × 30 s = 2 min
# Prąd na fazie z miernika PCC falownika (bez znaku) oraz podpisana moc czynna
# na każdej fazie (dodatni = eksport, ujemny = import). Moc pozwala odróżnić
# eksport PV od obciążenia sieci, żeby słoneczny weekend G12W albo ujemna cena
# nie dusiły ładowania fałszywym GRID_LIMIT.
SENSOR_PCC_CURRENTS = ("sensor.sofar_logger_current_pcc_r",
                       "sensor.sofar_logger_current_pcc_s",
                       "sensor.sofar_logger_current_pcc_t")
SENSOR_PCC_PHASE_POWERS = ("sensor.sofar_logger_activepower_pcc_r",
                           "sensor.sofar_logger_activepower_pcc_s",
                           "sensor.sofar_logger_activepower_pcc_t")

# --- Auto naładowane (2026-10-22) ---
# Powód: audyt trybu zimowego. Auto, które skończyło ładowanie w nocy, zostawia
# wallbox w PAUSE. Skrypt wysyłał wtedy START co 2 minuty, po czterech liczył
# "komendy bez efektu" i budził oba telefony pushem o awarii. Gdy auto już
# w tym podłączeniu pobierało prąd i samo przestało, to nie jest awaria, tylko
# pełna bateria (albo limit/harmonogram w aucie). Wtedy przestajemy prosić
# o ładowanie do odpięcia kabla, z rzadką ponowną próbą na wypadek pomyłki.
CAR_FULL_MODE          = "CAR_FULL"
CAR_FULL_RECHECK_ITERS = 360    # 360 × 30 s = 3 h
# Weekend 7-9.11.2026: próba co 3 h, po 2 komendy START, całą noc, bez efektu.
# Zostaje jedna próba z jednym START. Licznik kasują: odpięcie kabla, ponowny
# pobór auta, tryb awaryjny i przełącznik automatyki.
CAR_FULL_MAX_RECHECKS  = 1

# --- Tryb EMERGENCY ---
EMERGENCY_MODE_ENTITY  = "input_boolean.ev_tryb_awaryjny"
EMERGENCY_HOURS_ENTITY = "input_number.ev_awaryjny_godziny"

# --- Ręczna archiwizacja (przycisk testowy/podglądowy) ---
# Naciśnięcie archiwizuje bieżący miesiąc z aktualnymi danymi, bez resetu
# liczników. Wpis jest idempotentny po "YYYY-MM" — przy realnym przełomie
# miesiąca zostanie nadpisany wartością końcową.
ARCHIVE_NOW_ENTITY = "input_button.ev_archiwizuj_teraz"

# --- Sensory Sofar ---
# Wszystkie z integracji Solarman (ha-solarman, profil sofar_g3hyd.yaml).
# Do 10.2026 czytaliśmy SolaX Modbus, ale obie integracje łączyły się z tym
# samym loggerem 192.168.50.15:8899 i dostawały nawzajem swoje odpowiedzi;
# 1-2.10.2026 SolaX leżał przez to 21 h (SOC=0 -> skrypt nie ładował z PV).
# Moc Solarman podaje w W - przeliczamy na kW w _get_ha_data po jednostce.
# PCC: ten sam rejestr 0x0488 co w SolaX, ten sam znak (dodatni = eksport).
SENSOR_SOC        = "sensor.sofar_logger_battery"
SENSOR_PV_POWER   = "sensor.sofar_logger_pv_power"
SENSOR_LOAD_POWER = "sensor.sofar_logger_activepower_load_sys"
SENSOR_GRID_POWER = "sensor.sofar_logger_activepower_pcc_total"
SENSOR_PRICE      = "sensor.pstryk_energy_pstryk_current_buy_price"

# --- Archiwum historii miesięcznej ---
# Liczniki utility_meter (zerują się 1. dnia miesiąca). Snapshot ich
# wartości robimy w każdej iteracji — przy przełomie miesiąca archiwizujemy
# snapshot z POPRZEDNIEJ iteracji (czyli stan na koniec starego miesiąca),
# co uniezależnia nas od kolejności resetu utility_meter względem pętli AppDaemon.
SENSOR_UM_PRODUKCJA = "sensor.produkcja_pv_miesiac"
SENSOR_UM_ZUZYCIE   = "sensor.zuzycie_domu_miesiac"
SENSOR_UM_IMPORT    = "sensor.import_z_sieci_miesiac"
SENSOR_UM_EKSPORT   = "sensor.eksport_do_sieci_miesiac"

# Sensor publikowany przez AppDaemon — atrybut "months" zawiera całe archiwum.
HISTORY_SENSOR     = "sensor.ev_historia_miesieczna"
HISTORY_MAX_MONTHS = 120   # ile miesięcy trzymamy (10 lat)

# Stany ładowarki
# IDLEINS złapany snifferem 2026-08-19 15:04:49 — stan przejściowy w sekwencji
# startu sesji: PAUSE -> IDLE -> IDLEINS -> WORKING, trwał 9 sekund
# (najpewniej "idle, cable inserted"). Nie było go na żadnej liście, więc
# _decide() widział status spoza obu zbiorów i zwracał "auto niepodłączone".
# Skutek przy trafieniu pętli w to okno: iteracja bez sterowania, a gdyby
# wallbox zawiesił się właśnie tutaj — watchdog milczy, bo zamrożenie liczy
# się tylko wtedy, gdy skrypt w ogóle chce ładować.
CHARGER_READY_STATES   = {"PAUSE", "SLEEP", "IDLE", "IDLEINS", "UNKNOWN"}
CHARGER_WORKING_STATES = {"WORKING"}


def _easter(year):
    """Niedziela wielkanocna (algorytm Gaussa/Meeusa) jako (miesiąc, dzień)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    return (h + l - 7 * m + 114) // 31, (h + l - 7 * m + 114) % 31 + 1


def is_holiday(now):
    """Święto ustawowo wolne. Ruchome liczone od Wielkanocy: niedziela,
    poniedziałek (+1), Zielone Świątki (+49), Boże Ciało (+60).

    Daty budujemy z `now` (replace), a nie z datetime.date - testy podmieniają
    moduł datetime na atrapę z samym zegarem.
    """
    today = now.date()
    if today.strftime("%m-%d") in G12W_FIXED_HOLIDAYS:
        return True
    em, ed = _easter(today.year)
    easter = today.replace(month=em, day=ed)
    return (today - easter).days in (0, 1, 49, 60)


def g12w_cheap(now):
    """Czy `now` (czas lokalny) wypada w tańszej strefie G12W."""
    if now.weekday() >= 5 or is_holiday(now):
        return True
    windows = G12W_CHEAP_SUMMER if now.month in G12W_SUMMER_MONTHS else G12W_CHEAP_WINTER
    h = now.hour
    for start, end in windows:
        if (start <= h < end) if start < end else (h >= start or h < end):
            return True
    return False


class EVChargerControl(hass.Hass):

    def _init_runtime_state(self):
        """Cały stan runtime w jednym miejscu.

        Wydzielone z initialize(), żeby testy jednostkowe startowały z dokładnie
        tym samym stanem co żywy HA — wcześniej testy powielały tę listę ręcznie
        i rozjeżdżały się z produkcją przy każdym nowym polu.
        """
        self._persist_cache       = self._read_persistent_file()
        self._persist_dirty_iters = 0
        self._current_session_kwh = 0.0
        self._month_energy_kwh    = self._load_persistent("ev_month_energy_kwh", 0.0)
        self._total_energy_kwh    = self._load_persistent("ev_total_energy_kwh", 0.0)
        # Znacznik miesiąca "YYYY-MM" — trwały, by archiwizacja zadziałała nawet
        # gdy AppDaemon wstanie dopiero po przełomie miesiąca (np. reboot NAS 1.dnia).
        self._last_ym             = self._load_persistent_raw(
            "ev_last_ym", datetime.datetime.now().strftime("%Y-%m"))
        self._um_snapshot         = {}   # ostatnio widziane wartości utility_meter
        self._last_update_mono    = None
        self._last_nonzero_power_w = 0.0   # do kompensacji przy zamrożonym DP 102
        self._session_start_time  = None
        self._device_error_count  = 0
        self._last_sent_current   = -1
        self._pending_current     = -1   # cel oczekujący na potwierdzenie
        self._pending_iters       = 0    # ile iteracji już się utrzymuje
        self._last_sent_switch    = None
        self._switch_mismatch_iters = 0   # iteracje niezgodności stan vs wysłana komenda
        self._start_retries         = 0   # ile razy ponowiono START w bieżącym podejściu
        self._stop_retries          = 0   # jw. dla STOP
        self._start_giveup_iters    = 0   # ile iteracji trwa cooldown po odpuszczeniu
        self._wake_attempts         = 0   # cykle budzenia w bieżącej sesji
        self._last_charger_status   = None
        self._current_mismatch_iters = 0  # iteracje niezgodności DP 150 vs wysłany prąd
        self._schedule_clears       = 0   # ile razy czyściliśmy wepchnięty harmonogram
        self._iters_schedule_empty  = 0
        self._emergency_end_time  = self._load_emergency_end_time()
        self._surplus_history         = []
        # --- Ochrona przyłącza (2026-10-22) ---
        self._grid_limited          = False   # STOP z braku miejsca w przyłączu
        self._grid_low_iters        = 0       # iteracje z zapasem poniżej minimum
        self._grid_up_iters         = 0       # potwierdzenie podniesienia prądu
        self._grid_start_headroom   = None    # zapas z tej iteracji, gdy wallbox stoi
        self._grid_settle_left      = 0       # iteracje rampy po START
        self._grid_settle_a         = 0.0     # zapas zamrożony na czas rampy
        self._grid_settle_overload_iters = 0  # kolejne przeciążenia mimo MIN_CURRENT_A w rampie
        self._hidden_charge_iters   = 0       # odczyty: moc i stan C przy statusie innym niż WORKING
        self._cp_c_logged           = False   # stan C bez WORKING już zalogowany
        # --- Auto naładowane (2026-10-22) ---
        self._car_drew_power        = False   # auto pobierało prąd w tym podłączeniu
        self._car_full              = False
        self._car_full_iters        = 0
        self._car_full_rechecks     = 0
        # --- Diagnostyka: WORKING+0W (fallback kompensacji) i zmiany DP 151 ---
        self._working_zero_power_streak = 0
        self._last_schedule_seen        = None
        # --- Zdrowie wallboxa (awaria 2026-08-11) ---
        self._last_metrics_raw       = None
        self._frozen_metrics_streak  = 0
        self._iters_since_active_mode = HEALTH_ACTIVE_GRACE_ITERS + 1
        self._unresponsive_cmds      = 0
        self._health_notified        = False
        # Czy auto jest na końcu kabla (z napięcia Control Pilot). None = jeszcze
        # nie wiadomo. Trzyma stan między iteracjami, bo _is_charger_frozen musi
        # wiedzieć, czy stojący pomiar to awaria, czy zwyczajnie puste gniazdo.
        self._last_car_connected     = None
        # --- Ograniczenie szumu (HA helpery + logi) ---
        self._last_helper_values     = {}
        self._last_logged_summary    = None
        self._iters_since_log        = 0
        self._last_decide_mode       = None

    def initialize(self):
        self.log("EV Charger Control startuje...")
        self._init_runtime_state()

        # Odtwórz sensor historii z trwałego pliku (po restarcie HA/AppDaemon)
        self._publish_history()
        # Ręczna archiwizacja na żądanie (przycisk w HA)
        self.listen_state(self._on_archive_now, ARCHIVE_NOW_ENTITY)

        self._device = tinytuya.Device(
            DEVICE_ID, DEVICE_IP, DEVICE_KEY, version=PROTOCOL
        )
        self._device.set_socketTimeout(6)
        # 1 retry, nie 3 — pętla i tak ponawia co 30 s, a 3 retry x 6 s timeout
        # (plus drugi odczyt) potrafiły blokować wątek dłużej niż interwał pętli.
        self._device.set_socketRetryLimit(1)

        try:
            init_raw = self._device.status()
            init_dps = init_raw.get("dps", {})
            self.log(f"INIT: pelny DPS = {json.dumps(init_dps, ensure_ascii=False)}")
        except Exception as e:
            self.log(f"INIT: nie udalo sie pobrac pelnego DPS: {e}", level="WARNING")

        if self._automation_enabled():
            self._clear_schedule()
        else:
            self.log(f"Automatyka wylaczona ({AUTOMATION_ENTITY}) - "
                     f"nie dotykam ladowarki, tylko mierze")
        self.listen_state(self._on_emergency_toggle, EMERGENCY_MODE_ENTITY)
        self.listen_state(self._on_automation_toggle, AUTOMATION_ENTITY)
        self.run_every(self._main_loop, "now", UPDATE_INTERVAL_S)
        self.log("EV Charger Control zainicjalizowany")

    # ------------------------------------------------------------------
    # WYŁĄCZNIK AUTOMATYKI I PRZEŁĄCZNIKI TRYBÓW
    # ------------------------------------------------------------------

    def _automation_enabled(self):
        """Czy skrypt steruje wallboxem. Brak encji (None) znaczy "tak"."""
        return self.get_state(AUTOMATION_ENTITY) != "off"

    def _negative_price_enabled(self):
        """Czy tryb ujemnych cen (Pstryk) jest aktywny. Brak encji znaczy "tak"."""
        return self.get_state(NEGATIVE_PRICE_ENTITY) != "off"

    def _is_grid_outage(self):
        """Czy dom pracuje wyspowo z magazynu (brak prądu z sieci)."""
        return (self.get_state(SENSOR_INVERTER_STATUS) == EPS_INVERTER_STATUS
                or self.get_state(GRID_OUTAGE_ENTITY) == "on")

    def _reset_car_full(self):
        """Wyzeruj wniosek 'auto pełne' i licznik ponownych prób."""
        self._car_full          = False
        self._car_full_iters    = 0
        self._car_full_rechecks = 0

    def _reset_switch_retries(self):
        """Wyzeruj liczniki ponowień komend START/STOP."""
        self._switch_mismatch_iters = 0
        self._start_retries         = 0
        self._stop_retries          = 0
        self._start_giveup_iters    = 0

    def _on_automation_toggle(self, entity, attribute, old, new, kwargs):
        if new not in ("on", "off") or new == old:
            return
        if new == "off":
            self.log("AUTOMATYKA WYLACZONA: ladowarka w rekach czlowieka "
                     "(Smart Life / przycisk). Skrypt nie wysyla zadnych komend.")
            if self.get_state(EMERGENCY_MODE_ENTITY) == "on":
                # Tryb awaryjny to część automatyki. Zostawiony włączony
                # odpaliłby się sam po jej powrocie, bez niczyjej decyzji.
                self._clear_emergency_end_time()
                self.call_service("input_boolean/turn_off",
                                  entity_id=EMERGENCY_MODE_ENTITY)
        else:
            self.log("AUTOMATYKA WLACZONA: skrypt przejmuje sterowanie ladowarka")
        # W obie strony pamięć wysłanych komend jest nieaktualna: człowiek
        # zmieniał prąd i START/STOP w aplikacji. Bez wyzerowania dedup uznałby
        # po powrocie, że komendy już poszły, i czekał na cykl ponowień.
        self._forget_sent_commands()
        self._reset_car_full()
        # Od razu, nie za 30 s - przełącznik ma działać natychmiast: dashboard
        # pokazuje nowy tryb, a po włączeniu skrypt od razu obejmuje stery.
        self._main_loop({})

    def _forget_sent_commands(self):
        """Zapomnij, co wysłaliśmy wallboxowi - jego stan zmienił się bez nas
        (restart urządzenia albo ręczne sterowanie z aplikacji)."""
        self._last_sent_switch       = None
        self._last_sent_current      = -1
        self._pending_current        = -1
        self._pending_iters          = 0
        self._current_mismatch_iters = 0
        self._wake_attempts          = 0
        self._reset_switch_retries()

    # ------------------------------------------------------------------
    # EMERGENCY
    # ------------------------------------------------------------------

    def _load_emergency_end_time(self):
        """Odczytaj zapisany koniec trybu awaryjnego, żeby przeżył restart AppDaemona."""
        raw = self._load_persistent_raw("ev_emergency_end", None)
        if not raw or not isinstance(raw, str):
            return None
        try:
            end_dt = datetime.datetime.fromisoformat(raw)
        except (ValueError, TypeError):
            return None
        if datetime.datetime.now() < end_dt:
            return end_dt
        return None

    def _clear_emergency_end_time(self):
        self._emergency_end_time = None
        if self._persist_cache.get("ev_emergency_end") is not None:
            self._save_persistent("ev_emergency_end", None)

    def _on_emergency_toggle(self, entity, attribute, old, new, kwargs):
        if new not in ("on", "off") or new == old:
            return
        if new == "on":
            if not self._automation_enabled():
                # Nic by nie zrobił, a udawałby, że działa. Odbija na "off",
                # żeby było widać, że przy ręcznym sterowaniu go nie ma.
                self.log("Tryb awaryjny zignorowany: automatyka wylaczona. "
                         "Laduj recznie ze Smart Life albo wlacz automatyke.",
                         level="WARNING")
                self._clear_emergency_end_time()
                self.call_service("input_boolean/turn_off",
                                  entity_id=EMERGENCY_MODE_ENTITY)
                return
            hours = self._get_emergency_hours()
            self._emergency_end_time = datetime.datetime.now() + datetime.timedelta(hours=hours)
            self._save_persistent("ev_emergency_end", self._emergency_end_time.isoformat())
            self.log(f"EMERGENCY START: {hours}h, koniec o {self._emergency_end_time.strftime('%H:%M')}")
            self._clear_schedule()
            self._last_sent_switch  = None
            self._last_sent_current = -1
            self._wake_attempts     = 0
            # Człowiek mówi "ładuj" - wcześniejszy wniosek "auto pełne" nie wiąże.
            self._reset_car_full()
        else:
            self._clear_emergency_end_time()
            self.log("EMERGENCY STOP: powrót do trybu normalnego")
            self._last_sent_switch = None

    def _get_emergency_hours(self):
        try:
            val = self.get_state(EMERGENCY_HOURS_ENTITY)
            return float(val) if val not in (None, "unknown", "unavailable") else 2.0
        except (TypeError, ValueError):
            return 2.0

    def _is_emergency_active(self):
        if self.get_state(EMERGENCY_MODE_ENTITY) != "on":
            return False
        if self._emergency_end_time is None:
            self.call_service("input_boolean/turn_off", entity_id=EMERGENCY_MODE_ENTITY)
            return False
        if datetime.datetime.now() > self._emergency_end_time:
            self.log("EMERGENCY: czas minął, wyłączam tryb awaryjny")
            self.call_service("input_boolean/turn_off", entity_id=EMERGENCY_MODE_ENTITY)
            self._clear_emergency_end_time()
            return False
        return True

    # ------------------------------------------------------------------
    # GŁÓWNA PĘTLA
    # ------------------------------------------------------------------

    def _main_loop(self, kwargs):
        charger_data = self._get_charger_data()
        self._update_energy_counters(charger_data)
        ha_data = self._get_ha_data(charger_data)
        mode, target_current = self._decide(ha_data, charger_data)
        self._apply_decision(mode, target_current, charger_data)
        self._update_diag(charger_data, mode)
        self._update_health(charger_data, mode)
        self._ensure_history_published()
        self._update_sensors(charger_data, ha_data, mode, target_current)
        self._update_ha_helpers(charger_data, ha_data, mode, target_current)

    # ------------------------------------------------------------------
    # WATCHDOG / DIAGNOSTYKA
    # ------------------------------------------------------------------

    def _update_diag(self, charger_data, mode):
        """Streak WORKING+0W (zasila fallback kompensacji) + ślad zmian DP 151.

        Streak celowo NIE zależy od trybu. Wcześniej liczył się tylko w trybie
        aktywnym i każde zejście do IDLE zerowało go — przy nadwyżce stojącej
        na granicy progu tryb przerzuca się co kilka iteracji, więc licznik
        gubił się w połowie (2026-08-11 12:27: reset przy stanie 40). Traciły
        na tym dwie rzeczy naraz: wykrywanie awarii i fallback kompensacji,
        który bez streaka przestawał podstawiać ostatnią znaną moc i skrypt
        STOPował realnie trwającą sesję.
        """
        if not charger_data["online"]:
            return   # brak łączności nie kasuje streaka ani stanu harmonogramu

        worker_no_power = (charger_data["status"] in CHARGER_WORKING_STATES
                           and charger_data["power_w"] == 0)

        if worker_no_power:
            self._working_zero_power_streak += 1
            if self._working_zero_power_streak == WATCHDOG_FROZEN_DP_THRESHOLD:
                # Sam fakt braku poboru nie jest jeszcze diagnozą — auto może
                # być pełne. Rozstrzyga _update_health() po zawartości DP 102.
                self.log(
                    f"Brak poboru mimo statusu WORKING przez "
                    f"{WATCHDOG_FROZEN_DP_THRESHOLD * UPDATE_INTERVAL_S}s "
                    f"(tryb {mode}). DP102_raw={charger_data.get('metrics_raw')!r}",
                    level="WARNING"
                )
        else:
            if self._working_zero_power_streak >= WATCHDOG_FROZEN_DP_THRESHOLD:
                self.log(
                    f"Koniec WORKING+0W "
                    f"({self._working_zero_power_streak} iteracji)"
                )
            self._working_zero_power_streak = 0

        # DP 151 — historia: chmura Tuya potrafi wpychać harmonogram
        # (zauważone po reboocie 2026-05-21: pojawił się "ss":"15:00","se":"17:00").
        # m:0 oznacza nieaktywny harmonogram, więc na razie nie blokuje.
        # Logujemy każdą zmianę żeby mieć ślad.
        schedule_now = charger_data.get("schedule")
        if schedule_now != self._last_schedule_seen:
            self.log(
                f"DIAG: DP151 zmiana: {self._last_schedule_seen!r} -> {schedule_now!r}"
            )
            self._last_schedule_seen = schedule_now

        # Przy ręcznym sterowaniu harmonogram ustawiony w Smart Life to decyzja
        # człowieka, a nie śmieć wepchnięty przez chmurę - nie ruszamy go.
        if mode == MANUAL_MODE:
            return

        # Chmura Tuya wpycha harmonogram po każdym reboocie wallboxa
        # (2026-05-21 i 2026-08-11: "ss":"15:00","se":"17:00"). Dotąd czyściliśmy
        # DP 151 tylko w initialize() i _send_start(), więc gdy wallbox siedział
        # w WORKING, harmonogram zostawał i mógł wprowadzić PAUSE o swojej porze.
        if self._schedule_is_set(schedule_now):
            self._iters_schedule_empty = 0
            if self._schedule_clears < SCHEDULE_CLEAR_MAX:
                self._schedule_clears += 1
                self.log(
                    f"Chmura Tuya wepchnela harmonogram {schedule_now!r} — czyszcze "
                    f"({self._schedule_clears}/{SCHEDULE_CLEAR_MAX})", level="WARNING")
                self._clear_schedule()
            elif self._schedule_clears == SCHEDULE_CLEAR_MAX:
                self._schedule_clears += 1   # żeby zalogować tylko raz
                self.log(
                    "Harmonogram wraca mimo czyszczenia — przestaje probowac. "
                    "Sprawdz ustawienia ladowarki w Smart Life.", level="ERROR")
        else:
            self._iters_schedule_empty += 1
            if self._iters_schedule_empty >= SCHEDULE_CLEAR_RESET_ITERS:
                self._schedule_clears = 0

    @staticmethod
    def _schedule_is_set(schedule_raw):
        """Czy DP 151 zawiera realny harmonogram (a nie nasz wyczyszczony wzorzec)."""
        if not schedule_raw:
            return False
        try:
            s = (json.loads(schedule_raw) if isinstance(schedule_raw, str)
                 else schedule_raw)
        except (json.JSONDecodeError, TypeError):
            return False
        if not isinstance(s, dict):
            return False
        return (bool(s.get("m"))
                or s.get("ss", "00:00") != "00:00"
                or s.get("se", "00:00") != "00:00")

    def _update_health(self, charger_data, mode):
        """Czy wallbox w ogóle żyje — i powiadomienie, gdy nie.

        Awaria 2026-08-10/11 trwała 36 godzin, bo jedyną reakcją na zawieszony
        wallbox był WARNING w logu, którego nikt nie czyta. Tu wykrywamy dwie
        niezależne sygnatury i mówimy o nich człowiekowi:

        1. Zamrożony DP 102 — identyczny co do bitu przez FROZEN_METRICS_THRESHOLD
           odczytów. Realny pomiar tak nie wygląda.
        2. Komendy bez efektu — wallbox potwierdza wysyłkę, ale status się nie
           zmienia, niezależnie czy prosimy o START czy o STOP.
        """
        # Stan podłączenia auta — potrzebny w _is_charger_frozen, a przy okazji
        # w logu widać wreszcie, o której kabel wszedł i wyszedł. Do 25.08.2026
        # trzeba to było zgadywać z pośrednich objawów.
        polaczone = charger_data.get("car_connected")
        if polaczone != self._last_car_connected:
            cp = charger_data.get("cp_volts")
            if polaczone is True:
                self.log(f"Auto podlaczone do ladowarki (Control Pilot {cp}V)")
            elif polaczone is False:
                self.log(f"Auto odlaczone od ladowarki (Control Pilot {cp}V)")
            self._last_car_connected = polaczone

        if mode in (MANUAL_MODE, CAR_FULL_MODE, EPS_MODE):
            # MANUAL: skrypt nie steruje. CAR_FULL: auto nie chce prądu.
            # EPS_BACKUP: brak sieci, ładowanie celowo wstrzymane.
            # Liczniki jak po długim postoju - po powrocie diagnostyka startuje
            # od zera, zamiast alarmować w pierwszej iteracji. Ewentualne
            # wcześniejsze powiadomienie o awarii zostaje: nie wiemy, czy minęła.
            self._iters_since_active_mode = HEALTH_ACTIVE_GRACE_ITERS + 1
            self._frozen_metrics_streak   = 0
            self._unresponsive_cmds       = 0
            return

        if mode in ACTIVE_CHARGING_MODES:
            self._iters_since_active_mode = 0
        else:
            self._iters_since_active_mode += 1

        # Offline ma własną obsługę (_get_charger_data) — nie mieszamy zamrożenia
        # z brakiem łączności, bo lekarstwo jest inne.
        raw = charger_data.get("metrics_raw")
        if charger_data["online"] and raw:
            if raw != self._last_metrics_raw:
                # Ten odczyt otwiera nową serię, więc 1 a nie 0 — streak liczy
                # odczyty, nie porównania.
                self._frozen_metrics_streak = 1
                self._last_metrics_raw = raw
            elif self._iters_since_active_mode > HEALTH_ACTIVE_GRACE_ITERS:
                # Dłuższy postój (noc, PAUSE w oczekiwaniu na słońce): prąd nie
                # płynie, więc stały pomiar niczego nie dowodzi. Gdyby streak
                # rósł także tutaj, pierwsza iteracja po powrocie nadwyżki
                # dawałaby natychmiastowy fałszywy alarm — a powiadomienie,
                # które myli się co rano, przestaje cokolwiek znaczyć.
                self._frozen_metrics_streak = 0
            else:
                self._frozen_metrics_streak += 1

        frozen       = self._is_charger_frozen()
        unresponsive = self._unresponsive_cmds >= UNRESPONSIVE_CMD_THRESHOLD
        chory        = frozen or unresponsive

        if chory:
            powody = []
            if frozen:
                powody.append(
                    f"pomiar DP 102 nie zmienił się od "
                    f"{(self._frozen_metrics_streak - 1) * UPDATE_INTERVAL_S // 60} min"
                )
            if unresponsive:
                powody.append(
                    f"{self._unresponsive_cmds} komend bez efektu "
                    f"(status trzyma się na {charger_data['status']})"
                )
            opis = ", ".join(powody)

            if not self._health_notified:
                self._health_notified = True
                # Skutek zależy od trybu: w nocy nie ma żadnej nadwyżki PV.
                skutek = ("Nadwyżka PV idzie do sieci zamiast do auta. "
                          if mode == "SOLAR" else "Auto się nie ładuje. ")
                # Auto, które w tym podłączeniu nie wzięło jeszcze prądu, mogło
                # przyjechać pełne albo mieć własny limit - tego wallbox nie
                # odróżni od zawieszenia, więc mówimy to wprost.
                if (not self._car_drew_power
                        and charger_data.get("car_connected") is True
                        and charger_data["status"] not in CHARGER_WORKING_STATES):
                    skutek += ("Jeśli auto jest naładowane albo ma limit lub "
                               "harmonogram ładowania, to nie awaria. ")
                tekst = (
                    "Ładowarka nie reaguje: " + opis + ". " + skutek
                    + "Lekarstwo: Smart Life -> ładowarka -> Settings -> Reboot "
                    + "(NIE Reset to Factory)."
                )
                self.log(f"AWARIA WALLBOXA: {tekst} "
                         f"DP102_raw={raw!r}", level="ERROR")
                self._notify_problem(tekst)
                self._notify_push("EV: ładowarka nie reaguje", tekst)
        elif self._health_notified:
            self._health_notified = False
            self.log("Wallbox wrócił do pracy — kasuję powiadomienie o awarii")
            self._dismiss_problem()

    def _is_charger_frozen(self):
        """Zamrożony wallbox: DP 102 stoi, a my w ostatnich minutach chcieliśmy ładować.

        Drugi warunek odsiewa spokojny postój (auto odpięte, noc) — wtedy stały
        DP 102 niczego złego nie oznacza. Okno HEALTH_ACTIVE_GRACE_ITERS zamiast
        "tryb aktywny teraz", bo tryb potrafi migotać przy nadwyżce na granicy.

        Trzeci warunek to nauczka z 25.08.2026: przy odpiętym aucie pomiar stoi
        z definicji, bo prąd nie płynie. Tamtego dnia dało to dwa fałszywe
        alarmy, pierwszy wiszący pięć godzin — skrypt "chciał ładować" (bo IDLE
        uchodziło za gotowość), więc okno tolerancji nigdy nie wygasło.
        """
        if self._last_car_connected is False:
            return False
        return (self._frozen_metrics_streak >= FROZEN_METRICS_THRESHOLD
                and self._iters_since_active_mode <= HEALTH_ACTIVE_GRACE_ITERS)

    def _notify_push(self, tytul, tresc):
        """Push na telefon. Panel HA zostaje jako drugi kanał — awaria
        18-19.08 przeleżała tam 22 godziny, zanim ktokolwiek ją zobaczył."""
        try:
            self.call_service(NOTIFY_SERVICE, tytul=tytul, tresc=tresc,
                              odbiorcy=NOTIFY_ODBIORCY, tag="ev_ladowarka",
                              kanal="Ładowarka EV", ikona="mdi:ev-station")
            return
        except Exception as e:
            self.log(f"Push przez {NOTIFY_SERVICE} nie poszedl: {e}; "
                     f"probuje {NOTIFY_FALLBACK_SERVICE}", level="WARNING")
        try:
            self.call_service(NOTIFY_FALLBACK_SERVICE, title=tytul, message=tresc)
        except Exception as e:
            self.log(f"Push nie poszedl ({NOTIFY_FALLBACK_SERVICE}): {e}", level="WARNING")

    def _notify_problem(self, message):
        try:
            self.call_service("persistent_notification/create",
                              title="EV: ładowarka nie reaguje",
                              message=message,
                              notification_id=HEALTH_NOTIFY_ID)
        except Exception as e:
            self.log(f"Blad wysylki powiadomienia: {e}", level="WARNING")

    def _dismiss_problem(self):
        try:
            self.call_service("persistent_notification/dismiss",
                              notification_id=HEALTH_NOTIFY_ID)
        except Exception as e:
            self.log(f"Blad kasowania powiadomienia: {e}", level="WARNING")

    # ------------------------------------------------------------------
    # ODCZYT DANYCH
    # ------------------------------------------------------------------

    def _get_charger_data(self):
        try:
            raw = self._device.status()
            # tinytuya przy problemach sieciowych często NIE rzuca wyjątku,
            # tylko zwraca dict {"Error": ..., "Err": "9xx"} — bez tej detekcji
            # pusty dps dawał status "UNKNOWN", traktowany jako "gotowy do ładowania".
            if (not isinstance(raw, dict) or "Error" in raw
                    or not raw.get("dps", {}).get(str(DP_STATUS))):
                raw = self._device.status()
            if not isinstance(raw, dict) or "Error" in raw:
                raise RuntimeError(f"tinytuya zwrocil blad: {raw!r}")
            dps     = raw.get("dps", {})
            status  = str(dps.get(str(DP_STATUS), "unknown")).upper()
            current = int(dps.get(str(DP_CURRENT), 0))
            schedule_raw = dps.get("151", "")
            metrics_raw = dps.get(str(DP_METRICS), "{}")
            try:
                metrics = json.loads(metrics_raw) if isinstance(metrics_raw, str) else metrics_raw
            except (json.JSONDecodeError, TypeError):
                metrics = {}
            l1 = metrics.get("L1", [0, 0, 0])
            l2 = metrics.get("L2", [0, 0, 0])
            l3 = metrics.get("L3", [0, 0, 0])
            p1 = l1[2] if len(l1) > 2 else 0
            p2 = l2[2] if len(l2) > 2 else 0
            p3 = l3[2] if len(l3) > 2 else 0
            cp_volts = self._read_cp_volts(dps.get(str(DP_CHARGER_INFO), "{}"))
            status = self._detect_hidden_charge(status, (p1 + p2 + p3) * 100,
                                                cp_volts, metrics_raw)
            power_w = (p1 + p2 + p3) * 100 if status in CHARGER_WORKING_STATES else 0
            self._device_error_count = 0
            return {"status": status, "current_a": current, "power_w": power_w,
                    "online": True, "schedule": schedule_raw,
                    "metrics_raw": metrics_raw,
                    "cp_volts": cp_volts,
                    "car_connected": self._car_connected(cp_volts)}
        except Exception as e:
            self._device_error_count += 1
            if self._device_error_count <= 3:
                self.log(f"Blad polaczenia z ladowarka: {e}", level="WARNING")
            return {"status": "offline", "current_a": 0, "power_w": 0,
                    "online": False, "schedule": None,
                    "metrics_raw": None,
                    "cp_volts": None, "car_connected": None}

    def _detect_hidden_charge(self, status, raw_power_w, cp_volts, metrics_raw):
        """Status do dalszej logiki: WORKING także przy ładowaniu mimo PAUSE."""
        in_state_c = cp_volts is not None and cp_volts < CP_CHARGING_MAX_V
        if status in CHARGER_WORKING_STATES or not in_state_c:
            self._hidden_charge_iters = 0
            self._cp_c_logged = False
            return status
        if not self._cp_c_logged:
            self._cp_c_logged = True
            self.log(f"DIAG: status={status} przy Control Pilot {cp_volts}V (stan C), "
                     f"DP102_raw={metrics_raw!r}")
        if raw_power_w <= 0:
            self._hidden_charge_iters = 0
            return status
        self._hidden_charge_iters += 1
        if self._hidden_charge_iters < HIDDEN_CHARGE_ITERS:
            return status
        if self._hidden_charge_iters == HIDDEN_CHARGE_ITERS:
            self.log(f"Auto laduje mimo statusu {status}: {raw_power_w}W, Control Pilot "
                     f"{cp_volts}V - traktuje jak WORKING. DP102_raw={metrics_raw!r}",
                     level="WARNING")
        return next(iter(CHARGER_WORKING_STATES))

    @staticmethod
    def _read_cp_volts(charger_info_raw):
        """Napięcie Control Pilot [V] z DP 106, albo None gdy nie da się odczytać."""
        try:
            info = (json.loads(charger_info_raw)
                    if isinstance(charger_info_raw, str) else charger_info_raw)
            cp = info.get("cp")
            return float(cp) if cp not in (None, "") else None
        except (json.JSONDecodeError, TypeError, ValueError, AttributeError):
            return None

    @staticmethod
    def _car_connected(cp_volts):
        """Czy auto siedzi na końcu kabla. None = nie wiadomo.

        Wallbox mówi to wprost napięciem Control Pilot (stany wg IEC 61851),
        tylko dotąd tego nie czytaliśmy — zmierzone na tym egzemplarzu:
        11,7 V = brak auta (stan A), 8,6 V = podłączone (B), 5,6 V = ładuje (C).
        Próg w połowie między A i B, więc szum kilkuset miliwoltów nic nie zmienia.

        None zwracamy, gdy odczyt zawiódł — i wtedy NIE blokujemy ładowania.
        Brak danych nie może unieruchomić sterowania; gorzej wysłać zbędną
        komendę niż przegapić realną nadwyżkę.
        """
        if cp_volts is None:
            return None
        return cp_volts < CP_CONNECTED_MAX_V

    def _get_ha_data(self, charger_data):
        def safe_float(entity_id, default=0.0):
            try:
                val = self.get_state(entity_id)
                return float(val) if val not in (None, "unknown", "unavailable") else default
            except (TypeError, ValueError):
                return default

        def power_kw_or_none(entity_id):
            # Solarman: W, SolaX: kW. Jednostka z atrybutu, brak = kW.
            val = safe_float(entity_id, default=None)
            if val is None:
                return None
            unit = self.get_state(entity_id, attribute="unit_of_measurement")
            return val / 1000.0 if unit == "W" else val

        soc            = safe_float(SENSOR_SOC)
        pv_power_opt   = power_kw_or_none(SENSOR_PV_POWER)
        load_power_opt = power_kw_or_none(SENSOR_LOAD_POWER)
        grid_power_opt = power_kw_or_none(SENSOR_GRID_POWER)  # dodatni = eksport, ujemny = import
        grid_data_valid = (load_power_opt is not None and grid_power_opt is not None)
        pv_power       = pv_power_opt if pv_power_opt is not None else 0.0
        load_power     = load_power_opt if load_power_opt is not None else 0.0
        grid_power     = grid_power_opt if grid_power_opt is not None else 0.0
        price          = safe_float(SENSOR_PRICE, default=9.99)

        # Nadwyżka bez auta [kW] = min(eksport PCC, PV - dom).
        # Sofar: dodatni PCC = eksport do sieci, ujemny = import.
        # Samo PCC nie wystarcza: falownik w trybie self-use trzyma PCC~0
        # rozładowując magazyn — deficyt byłby niewidoczny i regulacja
        # podkręcałaby prąd kosztem baterii. PV-dom widzi ten deficyt
        # (wychodzi ujemne), a przy pełnej baterii jest równe PCC.
        # min() bierze wariant konserwatywny: nadwyżka dostępna bez ruszania magazynu.
        surplus_without_ev_kw = min(grid_power, pv_power - load_power)

        # Pobór ładowarki siedzi już w load_power — doliczamy go z powrotem,
        # żeby dostać "ile w ogóle jest do dyspozycji dla auta".
        # KOLEJNOŚĆ MA ZNACZENIE: kompensacja PRZED uśrednianiem. Odwrotnie
        # (średnia z próbek mierzonych przy różnej mocy ładowania + bieżąca moc)
        # daje przeszacowanie i skok prądu tuż po starcie sesji.
        available_kw = surplus_without_ev_kw
        ev_power_w = 0.0
        if charger_data["status"] in CHARGER_WORKING_STATES:
            power_w = charger_data["power_w"]
            if (power_w == 0
                    and self._working_zero_power_streak >= FROZEN_DP_FALLBACK_ITERS
                    and self._last_nonzero_power_w > 0):
                power_w = self._last_nonzero_power_w
            ev_power_w = power_w
            available_kw += power_w / 1000.0

        # Najbardziej obciążona faza bez auta [A] - dla ogranicznika przyłącza.
        # Prądy PCC z Sofara są bez znaku; jeśli mamy też podpisaną moc fazy
        # (dodatni = eksport), faza eksportująca ma import 0 A, żeby słoneczny
        # weekend G12W albo ujemna cena nie blokowały startu przez GRID_LIMIT.
        # Brak któregokolwiek odczytu prądu = None, wtedy liczy się sama moc łączna.
        phase_a = [safe_float(e, default=None) for e in SENSOR_PCC_CURRENTS]
        phase_p = [power_kw_or_none(e) for e in SENSOR_PCC_PHASE_POWERS]
        house_phase_a = None
        phase_now_a = None
        if all(a is not None for a in phase_a):
            import_phase_a = [
                0.0 if (p is not None and p > 0) else a
                for a, p in zip(phase_a, phase_p)
            ]
            phase_now_a = max(import_phase_a)
            house_phase_a = phase_now_a - ev_power_w / (PHASES * VOLTAGE)

        # Uśrednianie — wygładzamy migotanie ±0.x kW przez ostatnie 3 odczyty (90s)
        self._surplus_history.append(available_kw)
        if len(self._surplus_history) > PCC_HISTORY_SIZE:
            self._surplus_history.pop(0)
        avg_available_kw = sum(self._surplus_history) / len(self._surplus_history)

        # SURPLUS_BIAS_W to bufor zachęcający do startu (patrz definicja stałej).
        # Bez floora: przy imporcie surplus_w schodzi poniżej zera, dzięki czemu
        # regulacja w trybie SOLAR widzi wielkość deficytu i redukuje prąd / STOPuje.
        surplus_w = avg_available_kw * 1000 + SURPLUS_BIAS_W

        return {
            "soc":              soc,
            "pv_power":         pv_power * 1000,
            "load_power":       load_power * 1000,
            "grid_power":       grid_power,
            "grid_data_valid":  grid_data_valid,
            "avg_available_kw": avg_available_kw,
            # Bieżąca próbka obok średniej: ogranicznik przyłącza bierze
            # gorszą z dwóch, bo średnia z 90 s spóźnia się z nagłym poborem.
            "available_now_kw": available_kw,
            "house_phase_a":    house_phase_a,
            # Faza razem z autem - realne obciążenie (import), bez kompensacji.
            "phase_now_a":      phase_now_a,
            "surplus_w":        surplus_w,
            "price":            price,
        }

    # ------------------------------------------------------------------
    # DECYZJA
    # ------------------------------------------------------------------

    def _decide(self, ha_data, charger_data):
        self._track_car(charger_data)
        self._grid_start_headroom = None
        if self._grid_settle_left > 0:
            self._grid_settle_left -= 1
            if self._grid_settle_left == 0:
                self._grid_settle_overload_iters = 0

        # 0. Automatyka wyłączona - steruje człowiek. Przed wszystkim innym,
        # także przed EPS, trybem awaryjnym i zimowym: wyłącznik znaczy "nic".
        if not self._automation_enabled():
            self._last_decide_mode = MANUAL_MODE
            return (MANUAL_MODE, 0)

        if not charger_data["online"]:
            return ("OFFLINE", 0)

        # 0b. Brak prądu z sieci (praca wyspowa EPS z magazynu).
        # Ładowanie auta z 15 kWh magazynu (falownik 8 kW EPS) grozi
        # przeciążeniem falownika i zgaszeniem domu albo szybkim drenażem.
        if self._is_grid_outage():
            if self._last_decide_mode != EPS_MODE:
                self.log("Tryb EPS_BACKUP: brak pradu z sieci (dom na magazynie) - zatrzymuje ladowanie",
                         level="WARNING")
                self._last_decide_mode = EPS_MODE
            return (EPS_MODE, 0)

        charger_status = charger_data["status"]

        # Auto niepodłączone — wallbox mówi to wprost napięciem Control Pilot.
        # Statusy IDLE/SLEEP tego nie rozstrzygają (znaczą "nie widzę auta", ale
        # siedzą w CHARGER_READY_STATES), więc bez tego warunku skrypt startował
        # ładowanie do pustego gniazda: 25.08.2026 zrobił tak 72 razy.
        if charger_data.get("car_connected") is False:
            self._last_decide_mode = "IDLE"
            return ("IDLE", 0)

        # Status spoza obu zbiorów — nieznany stan urządzenia
        if (charger_status not in CHARGER_READY_STATES
                and charger_status not in CHARGER_WORKING_STATES):
            self._last_decide_mode = "IDLE"
            return ("IDLE", 0)

        # Auto naładowane — nie prosimy o prąd, aż kabel wyjdzie. Co
        # CAR_FULL_RECHECK_ITERS jedna ponowna próba, gdyby to była pomyłka.
        if self._car_full:
            self._car_full_iters += 1
            if (self._car_full_iters < CAR_FULL_RECHECK_ITERS
                    or self._car_full_rechecks >= CAR_FULL_MAX_RECHECKS):
                self._last_decide_mode = CAR_FULL_MODE
                return (CAR_FULL_MODE, 0)
            self._car_full       = False
            self._car_full_iters = 0
            self._car_full_rechecks += 1
            self.log("CAR_FULL: ponowna proba - czy auto przyjmie ladowanie")

        price   = ha_data["price"]
        soc     = ha_data["soc"]
        surplus = ha_data["surplus_w"]

        # 1. EMERGENCY — najwyższy priorytet
        if self._is_emergency_active():
            remaining_min = int(
                (self._emergency_end_time - datetime.datetime.now()).total_seconds() / 60
            )
            if soc < SOC_EMERGENCY_MIN:
                if self._last_decide_mode != "BATTERY_PRIORITY":
                    self.log(f"EMERGENCY: SOC={soc:.0f}% < {SOC_EMERGENCY_MIN}% — zatrzymuję")
                    self._last_decide_mode = "BATTERY_PRIORITY"
                return ("BATTERY_PRIORITY", 0)
            if self._last_decide_mode != "EMERGENCY":
                self.log(f"Tryb EMERGENCY: pulap={EMERGENCY_CURRENT_A}A, pozostalo={remaining_min}min")
                self._last_decide_mode = "EMERGENCY"
            return self._limit_to_grid("EMERGENCY", EMERGENCY_CURRENT_A,
                                       ha_data, charger_data)

        # 2. Ujemna cena energii (opcjonalnie wyłączane po przejściu z Pstryk na G12W)
        if self._negative_price_enabled() and price < NEGATIVE_PRICE_THRESHOLD:
            if self._last_decide_mode != "NEGATIVE_PRICE":
                self.log(f"Tryb NEGATIVE_PRICE: cena={price:.2f} zl/kWh")
                self._last_decide_mode = "NEGATIVE_PRICE"
            return self._limit_to_grid("NEGATIVE_PRICE", NEGATIVE_PRICE_CURRENT_A,
                                       ha_data, charger_data)

        # 3. Tryb zimowy — ładowanie z sieci w tańszej strefie G12W.
        # Nazwa trybu WINTER_NIGHT zostaje (dashboard, historia), choć od
        # 2026-10-22 obejmuje też okno dzienne, weekendy i święta.
        if self.get_state(WINTER_MODE_ENTITY) == "on":
            now = datetime.datetime.now()
            if g12w_cheap(now):
                if self._last_decide_mode != "WINTER_NIGHT":
                    self.log(f"Tryb WINTER_NIGHT: tania strefa G12W "
                             f"({now.strftime('%a %H:%M')}), pulap={WINTER_MAX_CURRENT}A")
                    self._last_decide_mode = "WINTER_NIGHT"
                return self._limit_to_grid("WINTER_NIGHT", WINTER_MAX_CURRENT,
                                           ha_data, charger_data)

        # 4. Ochrona baterii
        if soc < SOC_THRESHOLD:
            if self._last_decide_mode != "BATTERY_PRIORITY":
                self.log(f"Tryb BATTERY_PRIORITY: SOC={soc:.0f}% < {SOC_THRESHOLD}%")
                self._last_decide_mode = "BATTERY_PRIORITY"
            return ("BATTERY_PRIORITY", 0)

        # 5. Tryb solarny
        # surplus zawiera już kompensację poboru ładowarki (patrz _get_ha_data)
        charger_working   = charger_status in CHARGER_WORKING_STATES
        available_surplus = surplus

        if charger_working:
            if available_surplus < STOP_SURPLUS_W:
                self.log(f"SOLAR->IDLE: nadwyzka={available_surplus:.0f}W < {STOP_SURPLUS_W}W "
                         f"(PV={ha_data['pv_power']:.0f}W, PCC={ha_data['grid_power']:.2f}kW)")
                self._last_decide_mode = "IDLE"
                return ("IDLE", 0)
            target = self._smooth_current(available_surplus)
            if self._last_decide_mode != "SOLAR" or target != self._last_sent_current:
                self.log(f"SOLAR: cel={target}A (SOC={soc:.0f}%, PV={ha_data['pv_power']:.0f}W, "
                         f"PCC={ha_data['grid_power']:.2f}kW, nadwyzka={available_surplus:.0f}W)")
                self._last_decide_mode = "SOLAR"
            return ("SOLAR", target)
        else:
            if available_surplus >= START_SURPLUS_W:
                # Start sesji — bez wygładzania, bierzemy pełną dostępną moc
                self._pending_current, self._pending_iters = -1, 0
                target = self._surplus_to_current(available_surplus)
                self.log(f"SOLAR: startuję {target}A (nadwyzka={available_surplus:.0f}W, "
                         f"PV={ha_data['pv_power']:.0f}W, PCC={ha_data['grid_power']:.2f}kW)")
                self._last_decide_mode = "SOLAR"
                return ("SOLAR", target)
            self._last_decide_mode = "IDLE"
            return ("IDLE", 0)

    def _track_car(self, charger_data):
        """Co auto robiło w bieżącym podłączeniu kabla (dla stanu CAR_FULL)."""
        if charger_data.get("car_connected") is False:
            if self._car_full:
                self.log("Auto odpiete - koniec stanu CAR_FULL")
            self._car_drew_power = False
            self._reset_car_full()
            self._wake_attempts  = 0
            return
        if charger_data["power_w"] > 0:
            self._car_drew_power = True
            if self._car_full:
                self.log("Auto znow pobiera prad - koniec stanu CAR_FULL")
            self._reset_car_full()

    def _set_car_full(self, powod):
        self._car_full       = True
        self._car_full_iters = 0
        proba = (f"ponowna proba za {CAR_FULL_RECHECK_ITERS * UPDATE_INTERVAL_S // 3600} h"
                 if self._car_full_rechecks < CAR_FULL_MAX_RECHECKS
                 else "bez kolejnych prob")
        self.log(f"Auto nie przyjmuje pradu ({powod}) - uznaje, ze jest naladowane "
                 f"(albo dziala limit/harmonogram w aucie). Nie wysylam START do "
                 f"odpiecia kabla; {proba}.")

    def _grid_headroom_a(self, ha_data):
        """Ile amperów na fazę zostaje dla auta w granicach przyłącza.

        Pobór domu bez auta bierzemy z tej samej nadwyżki co tryb SOLAR
        (ujemna = dom ciągnie z sieci; ładowanie magazynu z sieci też się w niej
        mieści), z gorszej z dwóch: średniej i bieżącej próbki. Faza: najbardziej
        obciążona, gdy falownik podaje prądy PCC.
        """
        available_kw = min(ha_data["avg_available_kw"],
                           ha_data.get("available_now_kw", ha_data["avg_available_kw"]))
        headroom = ((GRID_LIMIT_W - GRID_LIMIT_MARGIN_W + available_kw * 1000)
                    / (PHASES * VOLTAGE))
        house_phase_a = ha_data.get("house_phase_a")
        if house_phase_a is not None:
            headroom = min(headroom, PHASE_LIMIT_A - PHASE_LIMIT_MARGIN_A - house_phase_a)
        return headroom

    def _limit_to_grid(self, mode, cap_a, ha_data, charger_data):
        """Prąd ładowania z sieci przycięty do tego, co zostawia dom.

        W dół od razu (chroni zabezpieczenie), w górę z zapasem i po
        potwierdzeniu (CURRENT_HOLD_ITERS), żeby szum poboru nie pikał
        wallboxem. Poniżej minimum ładowarki: najpierw minimum, STOP dopiero
        po GRID_STOP_CONFIRM_ITERS, wznowienie z zapasem GRID_RESUME_MARGIN_A.
        Przez START_SETTLE_ITERS po START liczy się zapas sprzed startu.
        """
        if self._grid_settle_left > 0:
            return self._hold_during_settle(mode, cap_a, ha_data)

        # Fail-safe: gdy Solarman nie daje danych mocy (unavailable/unknown),
        # nie zakładamy 0 W domu i nie puszczamy pełnego prądu na ślepo.
        if not ha_data.get("grid_data_valid", True):
            self._grid_up_iters = 0
            if self._grid_limited:
                return (GRID_LIMIT_MODE, 0)
            self.log(f"Przylacze: brak danych mocy z falownika - ograniczam {mode} "
                     f"do {MIN_CURRENT_A}A", level="WARNING")
            return (mode, min(cap_a, MIN_CURRENT_A))

        headroom = self._grid_headroom_a(ha_data)

        # Wallbox zaczął sam (kabel włożony przy aktywnym trybie): ten sam
        # problem co po naszym START, tylko bez naszej komendy. _last_charger_status
        # to tu jeszcze status z poprzedniej iteracji.
        previous = self._last_charger_status
        if (charger_data["status"] in CHARGER_WORKING_STATES
                and previous is not None
                and previous not in CHARGER_WORKING_STATES):
            self._grid_limited      = False
            self._grid_settle_a     = headroom
            self._grid_settle_left  = START_SETTLE_ITERS
            self._grid_settle_overload_iters = 0
            self.log(f"Przylacze: sesja bez START-u ze skryptu - rampa z zapasu {headroom:.1f}A")
            return self._hold_during_settle(mode, cap_a, ha_data)

        if self._grid_limited:
            if headroom < MIN_CURRENT_A + GRID_RESUME_MARGIN_A:
                return (GRID_LIMIT_MODE, 0)
            self._grid_limited = False
            self._grid_low_iters = 0
            self.log(f"Przylacze: zapas {headroom:.1f}A - wznawiam ladowanie ({mode})")

        if headroom < MIN_CURRENT_A:
            self._grid_low_iters += 1
            if self._grid_low_iters >= GRID_STOP_CONFIRM_ITERS:
                self._grid_limited = True
                self.log(f"Przylacze pelne: dla auta zostaje {headroom:.1f}A "
                         f"< {MIN_CURRENT_A}A - wstrzymuje {mode}", level="WARNING")
                return (GRID_LIMIT_MODE, 0)
            return (mode, MIN_CURRENT_A)
        self._grid_low_iters = 0

        want = min(cap_a, int(headroom))
        last = self._last_sent_current
        charging = charger_data["status"] in CHARGER_WORKING_STATES
        if not charging or last <= 0 or want <= last:
            self._grid_up_iters = 0
            if not charging:
                self._grid_start_headroom = headroom   # dla _send_start
            if charging and 0 < want < last:
                self.log(f"Przylacze: redukcja {last}A -> {want}A "
                         f"(zapas {headroom:.1f}A)")
            return (mode, want)

        # W górę: tylko z zapasem ponad kolejny stopień i po potwierdzeniu.
        if headroom < last + 1 + GRID_UP_MARGIN_A:
            self._grid_up_iters = 0
            return (mode, last)
        self._grid_up_iters += 1
        if self._grid_up_iters < CURRENT_HOLD_ITERS:
            return (mode, last)
        self._grid_up_iters = 0
        return (mode, want)

    def _hold_during_settle(self, mode, cap_a, ha_data):
        """Rampa po START: prąd z zapasu sprzed startu, chyba że sieć jest pełna.

        Tu nie da się oddzielić auta od domu, więc patrzymy na całość z licznika:
        to, co widzi zabezpieczenie, razem z autem. Gdy przeciążenie nie znika
        nawet przy MIN_CURRENT_A przez GRID_STOP_CONFIRM_ITERS, kończymy rampę
        i przechodzimy w GRID_LIMIT (STOP).
        """
        self._grid_low_iters = 0
        self._grid_up_iters = 0
        if not ha_data.get("grid_data_valid", True):
            self._grid_settle_a = min(self._grid_settle_a, MIN_CURRENT_A)
            return (mode, min(cap_a, MIN_CURRENT_A))
        import_w = -ha_data.get("grid_power", 0.0) * 1000
        phase_a = ha_data.get("phase_now_a")
        overloaded = (import_w > GRID_LIMIT_W - GRID_LIMIT_MARGIN_W
                      or (phase_a is not None
                          and phase_a > PHASE_LIMIT_A - PHASE_LIMIT_MARGIN_A))
        if overloaded:
            if self._grid_settle_a > MIN_CURRENT_A:
                self._grid_settle_a = MIN_CURRENT_A
                self._grid_settle_overload_iters = 1
                self.log(f"Przylacze: pelne w czasie rampy (import {import_w:.0f}W, "
                         f"faza {phase_a}A) - schodze do {MIN_CURRENT_A}A")
            else:
                self._grid_settle_overload_iters += 1
                if self._grid_settle_overload_iters >= GRID_STOP_CONFIRM_ITERS:
                    self._grid_settle_left = 0
                    self._grid_settle_overload_iters = 0
                    self._grid_limited = True
                    self.log(f"Przylacze: pelne w czasie rampy mimo {MIN_CURRENT_A}A "
                             f"(import {import_w:.0f}W, faza {phase_a}A) - wstrzymuje {mode}",
                             level="WARNING")
                    return (GRID_LIMIT_MODE, 0)
        else:
            self._grid_settle_overload_iters = 0
        return (mode, min(cap_a, max(MIN_CURRENT_A, int(self._grid_settle_a))))

    def _surplus_to_current(self, surplus_w, last_a=None):
        """Nadwyżka [W] -> prąd [A], opcjonalnie z histerezą wokół progu stopnia.

        Bez `last_a` to gołe przeliczenie (używane przy starcie sesji).
        Z `last_a` dokładamy strefę nieczułości ±CURRENT_STEP_MARGIN_W: żeby
        podnieść prąd, nadwyżka musi przekroczyć próg stopnia z zapasem, i tak
        samo w dół. To zabija przeskoki 10 -> 11 -> 10 przy nadwyżce stojącej
        dokładnie na granicy.
        """
        def step(w):
            return max(MIN_CURRENT_A, min(MAX_CURRENT_A, int(w / (PHASES * VOLTAGE))))

        if last_a is None or last_a <= 0:
            return step(surplus_w)
        up   = step(surplus_w - CURRENT_STEP_MARGIN_W)   # w górę trudniej
        down = step(surplus_w + CURRENT_STEP_MARGIN_W)   # w dół też trudniej
        if up > last_a:
            return up
        if down < last_a:
            return down
        return last_a                                     # wewnątrz strefy nieczułości

    def _smooth_current(self, surplus_w):
        """Wygładzony cel prądu: histereza + potwierdzenie zmiany w czasie.

        Zmianę wysyłamy dopiero, gdy nowy cel utrzyma się CURRENT_HOLD_ITERS
        iteracji z rzędu. Wyjątek: spadek o CURRENT_FAST_DROP_A lub więcej idzie
        natychmiast, bo chroni przyłącze przed przekroczeniem mocy.
        """
        last = self._last_sent_current
        raw  = self._surplus_to_current(surplus_w, last)

        if last <= 0:                      # start sesji — bez wygładzania
            self._pending_current, self._pending_iters = raw, 0
            return raw
        if raw == last:                    # nic się nie zmienia
            self._pending_current, self._pending_iters = last, 0
            return last
        if last - raw >= CURRENT_FAST_DROP_A:
            self._pending_current, self._pending_iters = raw, 0
            self.log(f"Prad: szybka redukcja {last}A -> {raw}A (ochrona przylacza)")
            return raw

        if raw == self._pending_current:
            self._pending_iters += 1
        else:
            self._pending_current, self._pending_iters = raw, 1
        if self._pending_iters >= CURRENT_HOLD_ITERS:
            self._pending_iters = 0
            return raw
        return last                        # jeszcze nie potwierdzone

    # ------------------------------------------------------------------
    # WYKONANIE DECYZJI
    # ------------------------------------------------------------------

    def _apply_decision(self, mode, target_current, charger_data):
        # Brak łączności = brak wiedzy o stanie wallboxa. Nie nadpisujemy
        # _last_charger_status, _last_sent_switch ani liczników awarii, żeby
        # chwilowy zanik Wi-Fi nie udawał startu nowej sesji ani nie kasował
        # nieodpowiadających komend.
        if not charger_data["online"] or mode == "OFFLINE":
            return

        charger_status  = charger_data["status"]
        charger_working = charger_status in CHARGER_WORKING_STATES

        # Zmiana statusu to zmiana warunków (przepięty kabel, wallbox wrócił
        # po reboocie) — liczniki prób ruszają od nowa. _last_sent_switch
        # celowo zostaje: wallbox przeskakuje SLEEP/IDLE całymi blokami i
        # kasowanie go przy każdym przeskoku dałoby lawinę komend.
        if charger_status != self._last_charger_status:
            if self._last_charger_status is not None:
                self._reset_switch_retries()
                # Sesja ruszyła bez naszej komendy: zapamiętany STOP jest
                # nieaktualny. Inaczej pierwszy STOP czekał 90 s na ścieżkę
                # ponowień, z fałszywym "STOP bez efektu" (7.11 i 8.11.2026).
                if (charger_status in CHARGER_WORKING_STATES
                        and self._last_charger_status not in CHARGER_WORKING_STATES
                        and self._last_sent_switch is False):
                    self._last_sent_switch = None
            self._last_charger_status = charger_status

        if mode == MANUAL_MODE:
            return   # ręczne sterowanie: do wallboxa nie wysyłamy nic

        if mode in ACTIVE_CHARGING_MODES:
            if target_current > 0 and target_current != self._last_sent_current:
                # _last_sent_current tylko przy sukcesie — porażka wysyłki
                # zostawia różnicę wartości, więc ponowienie wyjdzie za 30 s.
                if self._set_current(target_current):
                    self._last_sent_current      = target_current
                    self._current_mismatch_iters = 0
            else:
                self._verify_current(charger_data)
            if not charger_working:
                if self._last_sent_switch is not True:
                    # Pierwsza próba (albo ponowienie po nieudanej wysyłce).
                    self._send_start()
                elif self._start_retries > SWITCH_MAX_START_RETRIES:
                    # Odpuszczone — ale tylko na czas cooldownu. Warunki mogą
                    # się zmienić same (auto się obudzi, wallbox wróci), więc
                    # po przerwie wracamy do prób zamiast milczeć do wieczora.
                    self._start_giveup_iters += 1
                    if self._start_giveup_iters >= START_RETRY_COOLDOWN_ITERS:
                        self._reset_switch_retries()
                        self.log(
                            f"Cooldown {START_RETRY_COOLDOWN_ITERS * UPDATE_INTERVAL_S // 60} "
                            f"min minal — wracam do prob STARTu")
                else:
                    # START poszedł, ale wallbox wciąż nie ładuje — ponów
                    # z backoffem, z limitem prób (auto może być po prostu pełne).
                    self._switch_mismatch_iters += 1
                    if self._switch_mismatch_iters >= SWITCH_RETRY_ITERATIONS:
                        self._switch_mismatch_iters = 0
                        # Auto ładowało się w tym podłączeniu i nie wraca nawet
                        # po ponowionym START: pełne, a nie awaria. Bez tego
                        # pełne auto w nocy kończyło się pushem o awarii.
                        if (self._car_drew_power
                                and (self._start_retries >= 1 or self._car_full_rechecks > 0)
                                and charger_data.get("car_connected") is True):
                            self._set_car_full(
                                f"po ladowaniu stoi w {charger_status} mimo START")
                            return
                        # Liczymy niezależnie od tego, czy jeszcze ponawiamy —
                        # po wyczerpaniu limitu wallbox dalej nie reaguje i to
                        # jest właśnie sygnał, który ma dotrzeć do człowieka.
                        self._unresponsive_cmds += 1
                        if self._start_retries < SWITCH_MAX_START_RETRIES:
                            self._start_retries += 1
                            self.log(
                                f"START bez efektu (status={charger_status}) — "
                                f"ponawiam ({self._start_retries}/{SWITCH_MAX_START_RETRIES})",
                                level="WARNING")
                            self._send_start()
                        elif self._start_retries == SWITCH_MAX_START_RETRIES:
                            self._start_retries += 1   # żeby zalogować tylko raz
                            self._start_giveup_iters = 0
                            self.log(
                                f"START ponawiany {SWITCH_MAX_START_RETRIES}x bez efektu "
                                f"(status={charger_status}) — pauza "
                                f"{START_RETRY_COOLDOWN_ITERS * UPDATE_INTERVAL_S // 60} min "
                                f"(auto pelne / odlaczone?)", level="WARNING")
            else:
                if self._try_wake_session(charger_data):
                    return   # cykl budzenia zajął tę iterację
                # Stan zgadza się z intencją — wyzeruj liczniki ponowień.
                self._reset_switch_retries()
                self._unresponsive_cmds = 0

        elif mode in ("BATTERY_PRIORITY", "IDLE", GRID_LIMIT_MODE,
                      CAR_FULL_MODE, EPS_MODE):
            if charger_working:
                if self._last_sent_switch is not False:
                    if self._set_switch(False):
                        self._last_sent_switch      = False
                        self._switch_mismatch_iters = 0
                    # porażka wysyłki: _last_sent_switch bez zmian -> retry za 30 s
                else:
                    # STOP poszedł, ale wallbox dalej ładuje — ponawiaj co
                    # SWITCH_RETRY_ITERATIONS, ale z limitem: każdy STOP to cykl
                    # stycznika, a wieczne klikanie było Problemem 13.
                    self._switch_mismatch_iters += 1
                    if self._switch_mismatch_iters >= SWITCH_RETRY_ITERATIONS:
                        self._switch_mismatch_iters = 0
                        self._unresponsive_cmds += 1
                        if self._stop_retries < SWITCH_MAX_STOP_RETRIES:
                            self._stop_retries += 1
                            self.log(
                                f"STOP bez efektu (status={charger_status}) — ponawiam "
                                f"({self._stop_retries}/{SWITCH_MAX_STOP_RETRIES})",
                                level="WARNING")
                            self._set_switch(False)
                        elif self._stop_retries == SWITCH_MAX_STOP_RETRIES:
                            self._stop_retries += 1   # żeby zalogować tylko raz
                            self.log(
                                f"STOP ponawiany {SWITCH_MAX_STOP_RETRIES}x bez efektu — "
                                f"wallbox laduje mimo trybu {mode}. Przestaje klikac "
                                f"stycznikiem; sprawdz wallboxa (Reboot z Smart Life?)",
                                level="ERROR")
                self._session_start_time = None
                # Sesja zamknięta — nie przenoś oczekującej zmiany prądu na następną
                self._pending_current, self._pending_iters = -1, 0
            else:
                # Ładowarka stoi i o to nam chodziło — stan spójny z intencją
                # "wyłączone". Zapamiętanie tego sprawia, że po powrocie nadwyżki
                # START pójdzie od razu, a nie dopiero po cyklu ponowień.
                # Wyjątek: ostatni był START. Noc 4/5.11.2026: START o 23:53, status
                # został PAUSE, STOP nie poszedł i auto ładowało się do 7:46, rano
                # z magazynu. W PAUSE cofamy START raz, także gdy status mówi, że stoi.
                if (self._last_sent_switch is True and charger_status == "PAUSE"
                        and charger_data.get("car_connected") is not False
                        and not self._set_switch(False)):
                    return   # porażka wysyłki: retry za 30 s
                self._last_sent_switch  = False
                self._reset_switch_retries()
                self._unresponsive_cmds = 0

    def _verify_current(self, charger_data):
        """Czy wallbox faktycznie przyjął zadany prąd (DP 150).

        Bez tego komenda do martwego urządzenia wygląda jak sukces — 2026-08-11
        skrypt wysłał 6A, 9A, 7A i 8A do zawieszonego wallboxa i każdą uznał za
        wykonaną, bo set_value nie zgłosił błędu.
        """
        # Tylko gdy wallbox realnie pracuje. Stojący potrafi raportować co
        # innego niż ostatnio zadane i weryfikowanie go dawałoby ponowienia
        # co minutę — czyli dokładnie to pikanie, które usuwał Problem 23.
        if (not charger_data["online"]
                or charger_data["status"] not in CHARGER_WORKING_STATES
                or self._last_sent_current <= 0):
            return
        if charger_data["current_a"] == self._last_sent_current:
            self._current_mismatch_iters = 0
            return
        self._current_mismatch_iters += 1
        if self._current_mismatch_iters >= CURRENT_VERIFY_ITERS:
            self._current_mismatch_iters = 0
            self._unresponsive_cmds += 1
            self.log(
                f"Prad {self._last_sent_current}A nie przyjal sie — wallbox "
                f"raportuje {charger_data['current_a']}A. Ponawiam.",
                level="WARNING")
            self._set_current(self._last_sent_current)

    def _try_wake_session(self, charger_data):
        """Wallbox pracuje, ale auto nie pobiera — przerwij i wznów sesję.

        Zwraca True, gdy cykl budzenia zajął tę iterację. START nie jest tu
        wysyłany: po skutecznym STOPie wallbox schodzi z WORKING i normalna
        ścieżka `not charger_working` wyśle START w następnej iteracji.
        """
        if charger_data["power_w"] > 0:
            self._wake_attempts = 0          # realny pobór — sesja żyje
            return False
        if self._working_zero_power_streak < WAKE_CYCLE_AFTER_ITERS:
            return False                     # auto negocjuje, to jeszcze norma
        if self._wake_attempts >= WAKE_CYCLE_MAX_ATTEMPTS:
            # Dwa cykle budzenia i dalej zero: auto nie chce prądu. Bez tego
            # skrypt trzymał tryb aktywny przy WORKING+0W do rana.
            if charger_data.get("car_connected") is not False:
                self._set_car_full("WORKING bez poboru mimo cykli budzenia")
            return False                     # limit wyczerpany, nie klikamy dalej

        self._wake_attempts += 1
        minutes = self._working_zero_power_streak * UPDATE_INTERVAL_S // 60
        self.log(
            f"Auto nie pobiera od {minutes} min mimo statusu WORKING — "
            f"cykl budzenia {self._wake_attempts}/{WAKE_CYCLE_MAX_ATTEMPTS} "
            f"(STOP teraz, START w nastepnej iteracji)", level="WARNING")
        if self._set_switch(False):
            self._last_sent_switch          = False
            self._switch_mismatch_iters     = 0
            # Zeruj streak, żeby druga próba przyszła po pełnym oknie
            # obserwacji, a nie w następnej iteracji.
            self._working_zero_power_streak = 0
        return True

    def _send_start(self):
        """Wyślij START (z czyszczeniem harmonogramu). _last_sent_switch
        aktualizowany tylko przy udanej wysyłce — inaczej ponowimy za 30 s."""
        self._clear_schedule()
        if not self._set_switch(True):
            return False
        if self._grid_start_headroom is not None:
            self._grid_settle_a              = self._grid_start_headroom
            self._grid_settle_left           = START_SETTLE_ITERS
            self._grid_settle_overload_iters = 0
            self._grid_start_headroom        = None
        self._last_sent_switch      = True
        self._switch_mismatch_iters = 0
        if self._session_start_time is None:
            self._session_start_time  = datetime.datetime.now()
            self._current_session_kwh = 0.0
        return True

    # ------------------------------------------------------------------
    # KOMUNIKACJA Z ŁADOWARKĄ
    # ------------------------------------------------------------------

    def _clear_schedule(self):
        """Czyść harmonogram ładowarki — zapobiega PAUSE."""
        try:
            self._device.set_value("151", json.dumps(
                {"m": 0, "dt": 0, "ss": "00:00", "se": "00:00"}
            ))
            self.log("Harmonogram ladowarki wyczyszczony")
        except Exception as e:
            self.log(f"Blad czyszczenia harmonogramu: {e}", level="WARNING")

    def _set_current(self, current_a):
        try:
            self._device.set_value(DP_CURRENT, current_a)
            self.log(f"Ustawiono prad: {current_a}A")
            return True
        except Exception as e:
            self.log(f"Blad ustawiania pradu: {e}", level="ERROR")
            return False

    def _set_switch(self, on: bool):
        try:
            self._device.set_value(DP_SWITCH, on)
            self.log(f"Ladowarka: {'START' if on else 'STOP'}")
            return True
        except Exception as e:
            self.log(f"Blad przelaczania: {e}", level="ERROR")
            return False

    # ------------------------------------------------------------------
    # LICZNIKI ENERGII
    # ------------------------------------------------------------------

    def _update_energy_counters(self, charger_data):
        now = datetime.datetime.now()
        now_mono = time.monotonic()
        current_ym = now.strftime("%Y-%m")
        if current_ym != self._last_ym:
            # Przełom miesiąca — zarchiwizuj zamknięty miesiąc PRZED wyzerowaniem.
            # _um_snapshot wciąż trzyma wartości z poprzedniej iteracji (stary miesiąc).
            self._archive_month(self._last_ym, self._month_energy_kwh)
            self.log(
                f"Nowy miesiac! Reset: {self._month_energy_kwh:.2f} kWh "
                f"(zarchiwizowano {self._last_ym})"
            )
            self._month_energy_kwh = 0.0
            self._last_ym = current_ym
            self._save_persistent_many({
                "ev_last_ym":          current_ym,
                "ev_month_energy_kwh": self._month_energy_kwh,
                "ev_total_energy_kwh": self._total_energy_kwh,
            }, flush=True)
        # Sesja rozpoczęta bez naszego START-u (Smart Life, przycisk na
        # wallboxie). Dotąd sesję otwierał tylko _send_start(), więc przy
        # ładowaniu z ręki licznik ciągnął energię poprzednich sesji (22.09
        # dashboard pokazywał 53 kWh "sesji"). Zbocze statusu, a nie sam
        # WORKING: po naszym STOPie wallbox potrafi ładować jeszcze ~2 min,
        # i to jest ogon tej samej sesji, a nie nowa.
        if (charger_data["online"]
                and charger_data["status"] in CHARGER_WORKING_STATES
                and self._session_start_time is None
                and self._last_charger_status is not None
                and self._last_charger_status not in CHARGER_WORKING_STATES):
            self._session_start_time  = now
            self._current_session_kwh = 0.0
            self.log("Nowa sesja bez START-u ze skryptu (Smart Life / przycisk)")
        if self._last_update_mono is not None and charger_data["online"]:
            # Zegar monotoniczny + górny limit dt: zmiana czasu (DST w marcu:
            # 02:00 -> 03:00 w sezonie zimowym G12W) albo skok NTP nie może
            # wstrzyknąć godziny widmowej energii w jednej iteracji.
            dt_s = max(0.0, min(now_mono - self._last_update_mono, MAX_ENERGY_DT_S))
            dt_hours = dt_s / 3600.0
            energy_kwh = (charger_data["power_w"] * dt_hours) / 1000.0
            if energy_kwh > 0:
                self._current_session_kwh += energy_kwh
                self._month_energy_kwh    += energy_kwh
                self._total_energy_kwh    += energy_kwh
                self._save_persistent_many({
                    "ev_month_energy_kwh": self._month_energy_kwh,
                    "ev_total_energy_kwh": self._total_energy_kwh,
                }, flush=False)
            if (charger_data["status"] not in CHARGER_WORKING_STATES
                    and self._session_start_time is not None):
                duration = (now - self._session_start_time).total_seconds() / 60.0
                self.log(
                    f"Sesja zakonczona: {self._current_session_kwh:.2f} kWh, "
                    f"czas: {duration:.0f} min"
                )
                self._session_start_time = None
                self._flush_persistent()
        self._last_update_mono = now_mono
        if charger_data["online"]:
            if charger_data["power_w"] > 0:
                self._last_nonzero_power_w = charger_data["power_w"]
            elif charger_data["status"] not in CHARGER_WORKING_STATES:
                # Sesja realnie stoi — nie ma czego kompensować przy następnym starcie.
                self._last_nonzero_power_w = 0.0
        # Zapamiętaj stan liczników miesięcznych — posłuży za snapshot
        # "koniec miesiąca" przy najbliższym przełomie.
        self._um_snapshot = self._read_um_snapshot()

    # ------------------------------------------------------------------
    # ARCHIWUM HISTORII MIESIĘCZNEJ
    # ------------------------------------------------------------------

    def _on_archive_now(self, entity, attribute, old, new, kwargs):
        """Ręczny trigger z przycisku: zarchiwizuj bieżący miesiąc TERAZ.

        Nie resetuje liczników — to tylko snapshot bieżącego (niezamkniętego)
        miesiąca do podglądu. Czyta świeże wartości utility_meter, więc działa
        poprawnie niezależnie od momentu w pętli.
        """
        ym = datetime.datetime.now().strftime("%Y-%m")
        self._um_snapshot = self._read_um_snapshot()
        self.log(f"Reczna archiwizacja biezacego miesiaca {ym} "
                 f"({self._month_energy_kwh:.2f} kWh)")
        self._archive_month(ym, self._month_energy_kwh)

    def _archive_month(self, ym, ev_kwh):
        """Zapisz zamknięty miesiąc do trwałego archiwum i opublikuj sensor."""
        # Preferuj snapshot z poprzedniej iteracji, ale TYLKO jeśli zawiera
        # realne wartości (słownik z samymi None w Pythonie ma bool == True!).
        # Po restarcie AppDaemona albo przy unavailable HA sięgamy po last_period.
        has_snap = bool(self._um_snapshot) and any(
            v is not None for v in self._um_snapshot.values()
        )
        snap = self._um_snapshot if has_snap else self._read_um_last_period()
        produkcja = snap.get("produkcja")
        zuzycie   = snap.get("zuzycie")
        imp       = snap.get("import")
        eksport   = snap.get("eksport")
        samowyst  = None
        if isinstance(zuzycie, (int, float)) and zuzycie > 0 and isinstance(imp, (int, float)):
            # Zimą ładowanie magazynu z sieci potrafi dać import > zużycie domu;
            # ograniczamy wynik do sensownego zakresu 0–100%.
            raw_pct = (zuzycie - imp) / zuzycie * 100.0
            samowyst = round(max(0.0, min(100.0, raw_pct)), 1)
        record = {
            "ym":                 ym,
            "ev_kwh":             round(ev_kwh, 2),
            "produkcja_kwh":      self._round_or_none(produkcja, 1),
            "zuzycie_kwh":        self._round_or_none(zuzycie, 1),
            "import_kwh":         self._round_or_none(imp, 1),
            "eksport_kwh":        self._round_or_none(eksport, 1),
            "samowystarczalnosc": samowyst,
        }
        history = self._load_persistent_raw("ev_history", [])
        if not isinstance(history, list):
            history = []
        # Idempotencja: nadpisz wpis dla tego miesiąca, gdyby już istniał.
        history = [h for h in history if h.get("ym") != ym]
        history.append(record)
        history.sort(key=lambda h: h.get("ym", ""))
        history = history[-HISTORY_MAX_MONTHS:]
        self._save_persistent("ev_history", history)
        self.log(f"Archiwum miesiaca {ym}: {record}")
        self._publish_history(history)

    def _read_um_snapshot(self):
        """Bieżące wartości liczników miesięcznych (stan w trakcie miesiąca)."""
        return {
            "produkcja": self._safe_float_state(SENSOR_UM_PRODUKCJA),
            "zuzycie":   self._safe_float_state(SENSOR_UM_ZUZYCIE),
            "import":    self._safe_float_state(SENSOR_UM_IMPORT),
            "eksport":   self._safe_float_state(SENSOR_UM_EKSPORT),
        }

    def _read_um_last_period(self):
        """Fallback po restarcie: utility_meter trzyma poprzedni cykl w last_period."""
        out = {}
        for key, ent in (("produkcja", SENSOR_UM_PRODUKCJA),
                         ("zuzycie",   SENSOR_UM_ZUZYCIE),
                         ("import",    SENSOR_UM_IMPORT),
                         ("eksport",   SENSOR_UM_EKSPORT)):
            try:
                lp = self.get_state(ent, attribute="last_period")
                out[key] = float(lp) if lp not in (None, "unknown", "unavailable") else None
            except Exception:
                out[key] = None
        return out

    def _ensure_history_published(self):
        """Odtwórz sensor historii, jeśli zniknął po restarcie samego HA Core."""
        if not os.environ.get("SUPERVISOR_TOKEN"):
            return
        if self.get_state(HISTORY_SENSOR) in (None, "unknown", "unavailable"):
            self._publish_history()

    def _publish_history(self, history=None):
        """Opublikuj sensor.ev_historia_miesieczna z całym archiwum w atrybutach.

        UWAGA architektoniczna: AppDaemon `set_state()` na encji `sensor.*` zwraca
        w HA 2026.x błąd 400 (patrz docs, Problem 11 i 18). Archiwum (do 120 miesięcy
        / 10 lat) nie zmieści się też w `input_text` (limit 255 znaków). Dlatego
        publikujemy bezpośrednim POST-em do REST API rdzenia przez proxy supervisora
        — to przyjmuje pełen payload (zweryfikowane: HTTP 201). Encja jest odtwarzana
        przy każdym initialize() oraz automatycznie w pętli, jeśli zniknie po
        restarcie HA Core. Źródłem prawdy pozostaje `ev_history` w pliku persistent.
        """
        if history is None:
            history = self._load_persistent_raw("ev_history", [])
            if not isinstance(history, list):
                history = []
        try:
            token = os.environ.get("SUPERVISOR_TOKEN")
            if not token:
                self.log("Brak SUPERVISOR_TOKEN — pomijam publikacje sensora historii",
                         level="WARNING")
                return
            last_kwh = history[-1]["ev_kwh"] if history else 0
            resp = requests.post(
                "http://supervisor/core/api/states/" + HISTORY_SENSOR,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type":  "application/json",
                },
                json={
                    "state": last_kwh,
                    "attributes": {
                        "friendly_name": "EV Historia miesięczna",
                        "icon":          "mdi:chart-bar",
                        "months":        history,
                        "months_count":  len(history),
                    },
                },
                timeout=10,
            )
            if resp.status_code not in (200, 201):
                self.log(f"Publikacja historii: HTTP {resp.status_code} "
                         f"{resp.text[:200]}", level="WARNING")
        except Exception as e:
            self.log(f"Blad publikacji historii: {e}", level="WARNING")

    def _safe_float_state(self, entity):
        try:
            v = self.get_state(entity)
            return float(v) if v not in (None, "unknown", "unavailable") else None
        except Exception:
            return None

    @staticmethod
    def _round_or_none(v, n):
        return round(v, n) if isinstance(v, (int, float)) else None

    # ------------------------------------------------------------------
    # AKTUALIZACJA HELPERÓW HA
    # ------------------------------------------------------------------

    def _update_sensors(self, charger_data, ha_data, mode, target_current):
        # streak pokazujemy dopiero od progu watchdoga (10 min) — pojedyncze
        # iteracje WORKING+0W są normalne (np. tuż po STOP), nie zaśmiecamy logu
        streak = self._working_zero_power_streak
        streak_str = (f", streak0W={streak}({streak * UPDATE_INTERVAL_S}s)"
                      if streak >= WATCHDOG_FROZEN_DP_THRESHOLD else "")
        # W czasie rampy surowy DP 102, żeby było widać opóźnienie pomiaru.
        ramp_str = (f", rampa={self._grid_settle_left}, "
                    f"DP102_raw={charger_data.get('metrics_raw')!r}"
                    if self._grid_settle_left > 0 else "")
        # Logujemy od razu przy zmianie stanu/trybu/prądu/mocy (krok 500 W)
        # lub w trakcie rampy, a w spoczynku jako heartbeat co LOG_HEARTBEAT_ITERS.
        summary_key = (
            charger_data["status"], mode, target_current,
            int(round(charger_data["power_w"] / 500.0)), bool(streak_str),
        )
        self._iters_since_log += 1
        if (summary_key != self._last_logged_summary
                or ramp_str
                or self._iters_since_log >= LOG_HEARTBEAT_ITERS):
            self._last_logged_summary = summary_key
            self._iters_since_log = 0
            self.log(
                f"Sensory: status={charger_data['status']}, moc={charger_data['power_w']:.0f}W, "
                f"tryb={mode}, prad_cel={target_current}A, sesja={self._current_session_kwh:.3f}kWh, "
                f"cp={charger_data.get('cp_volts')}V{streak_str}{ramp_str}"
            )

    def _update_ha_helpers(self, charger_data, ha_data, mode, target_current):
        try:
            emergency_remaining_min = 0
            if self._emergency_end_time and self._is_emergency_active():
                emergency_remaining_min = int(
                    (self._emergency_end_time - datetime.datetime.now()).total_seconds() / 60
                )
            # separators + int — input_text ma limit 255 znaków, margines był wąski
            data = json.dumps({
                "status":                  charger_data["status"],
                "mode":                    mode,
                "power":                   int(round(charger_data["power_w"])),
                "current":                 charger_data["current_a"],
                "target_current":          target_current,
                "session":                 round(self._current_session_kwh, 3),
                "month":                   round(self._month_energy_kwh, 3),
                "total":                   round(self._total_energy_kwh, 3),
                "surplus_w":               int(round(ha_data["surplus_w"])),
                "soc":                     ha_data["soc"],
                "emergency_remaining_min": emergency_remaining_min,
            }, separators=(",", ":"))
            # Wysyłamy tylko zmienione wartości — w spoczynku oszczędza ~85%
            # wywołań serwisów na szynie zdarzeń HA.
            for entity_id, value in (
                ("input_text.ev_charger_status", charger_data["status"]),
                ("input_text.ev_charger_mode",   mode),
                ("input_text.ev_data",           data),
            ):
                if self._last_helper_values.get(entity_id) != value:
                    self.call_service("input_text/set_value",
                                      entity_id=entity_id, value=value)
                    self._last_helper_values[entity_id] = value
        except Exception as e:
            self.log(f"Blad zapisu helperow: {e}", level="WARNING")

    # ------------------------------------------------------------------
    # PERSISTENT STORAGE
    # ------------------------------------------------------------------

    def _read_persistent_file(self):
        """Wczytaj cały plik persistent. Uszkodzony JSON (np. crash w trakcie
        zapisu starym kodem) odkładamy jako .corrupt i startujemy od pustego —
        inaczej każdy kolejny zapis padał w nieskończoność na json.load."""
        try:
            if not os.path.exists(_PERSIST_PATH):
                return {}
            with open(_PERSIST_PATH, "r") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except ValueError as e:
            corrupt = _PERSIST_PATH + ".corrupt"
            try:
                os.replace(_PERSIST_PATH, corrupt)
                self.log(f"Uszkodzony {_PERSIST_PATH} ({e}) — kopia w {corrupt}, "
                         f"zaczynam od pustego", level="ERROR")
            except OSError as e2:
                self.log(f"Blad odczytu persistent: {e}; nie udalo sie odlozyc kopii: {e2}",
                         level="ERROR")
            return {}
        except Exception as e:
            self.log(f"Blad odczytu persistent: {e}", level="WARNING")
            return {}

    def _write_persistent_file(self, data):
        """Zapis atomowy (tmp + os.replace) — crash w trakcie zapisu nie może
        zniszczyć pliku z licznikami i 10-letnim archiwum."""
        try:
            tmp = _PERSIST_PATH + ".tmp"
            with open(tmp, "w") as f:
                json.dump(data, f)
            os.replace(tmp, _PERSIST_PATH)
        except Exception as e:
            self.log(f"Blad zapisu persistent: {e}", level="WARNING")

    def _flush_persistent(self):
        """Zapisz zaległe zmiany z cache na dysk (np. na końcu sesji)."""
        if self._persist_dirty_iters > 0:
            self._write_persistent_file(self._persist_cache)
            self._persist_dirty_iters = 0

    def _save_persistent(self, key, value):
        self._save_persistent_many({key: value}, flush=True)

    def _save_persistent_many(self, updates, flush=True):
        """Zaktualizuj cache w RAM i zapisz na dysk (natychmiast lub co N iteracji)."""
        self._persist_cache.update(updates)
        if flush:
            self._write_persistent_file(self._persist_cache)
            self._persist_dirty_iters = 0
        else:
            self._persist_dirty_iters += 1
            if self._persist_dirty_iters >= PERSIST_FLUSH_ITERS:
                self._write_persistent_file(self._persist_cache)
                self._persist_dirty_iters = 0

    def _load_persistent(self, key, default):
        try:
            return float(self._persist_cache.get(key, default))
        except (TypeError, ValueError):
            return default

    def _load_persistent_raw(self, key, default):
        """Jak _load_persistent, ale bez rzutowania na float — dla stringów/list/dictów."""
        return self._persist_cache.get(key, default)
