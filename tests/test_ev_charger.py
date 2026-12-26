# -*- coding: utf-8 -*-
"""Lekkie testy jednostkowe ev_charger.py — bez frameworka, bez zależności.

Uruchomienie:  python tests/test_ev_charger.py
Stubujemy appdaemon/tinytuya/requests w sys.modules, a ścieżki secrets
i persystencji podmieniamy przez EV_SECRETS_PATH / EV_DATA_PATH.
"""
import atexit
import json
import os
import shutil
import sys
import tempfile
import types

# ── Środowisko: temp katalog na secrets i dane persystentne ──────────────────
TMP = tempfile.mkdtemp(prefix="ev_charger_test_")
atexit.register(shutil.rmtree, TMP, ignore_errors=True)
_secrets_path = os.path.join(TMP, "secrets.json")
with open(_secrets_path, "w") as f:
    json.dump({"device_id": "test", "device_ip": "127.0.0.1", "device_key": "k"}, f)
os.environ["EV_SECRETS_PATH"] = _secrets_path
DATA_PATH = os.path.join(TMP, "ev_charger_data.json")
os.environ["EV_DATA_PATH"] = DATA_PATH


# ── Stub AppDaemon Hass ──────────────────────────────────────────────────────
class FakeHass:
    def __init__(self, *args, **kwargs):
        self.states = {}
        self.service_calls = []
        self.logs = []

    def log(self, msg, level="INFO"):
        self.logs.append((level, str(msg)))

    def get_state(self, entity, attribute=None):
        if attribute is not None:
            return self.states.get((entity, attribute))
        return self.states.get(entity)

    def call_service(self, service, **kwargs):
        self.service_calls.append((service, kwargs))

    def listen_state(self, cb, entity, **kwargs):
        pass

    def run_every(self, cb, start, interval, **kwargs):
        pass


_mod_ad  = types.ModuleType("appdaemon")
_mod_pl  = types.ModuleType("appdaemon.plugins")
_mod_hs  = types.ModuleType("appdaemon.plugins.hass")
_mod_api = types.ModuleType("appdaemon.plugins.hass.hassapi")
_mod_api.Hass = FakeHass
_mod_ad.plugins = _mod_pl
_mod_pl.hass = _mod_hs
_mod_hs.hassapi = _mod_api
sys.modules.update({
    "appdaemon": _mod_ad,
    "appdaemon.plugins": _mod_pl,
    "appdaemon.plugins.hass": _mod_hs,
    "appdaemon.plugins.hass.hassapi": _mod_api,
})

_mod_tt = types.ModuleType("tinytuya")


class _StubTTDevice:
    def __init__(self, *a, **k):
        pass

    def set_socketTimeout(self, *a):
        pass

    def set_socketRetryLimit(self, *a):
        pass

    def status(self):
        return {"dps": {}}

    def set_value(self, *a):
        pass


_mod_tt.Device = _StubTTDevice
sys.modules["tinytuya"] = _mod_tt

_mod_rq = types.ModuleType("requests")
_mod_rq.post = lambda *a, **k: types.SimpleNamespace(status_code=201, text="")
sys.modules["requests"] = _mod_rq

# ── Import testowanego modułu ────────────────────────────────────────────────
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "..", "appdaemon", "apps"))
import ev_charger as ev  # noqa: E402


# ── Pomocnicze ───────────────────────────────────────────────────────────────
class FakeDevice:
    """Sterowalna atrapa tinytuya.Device do testów _apply_decision/_get_charger_data."""

    def __init__(self):
        self.fail_switch = False
        self.fail_all = False
        self.calls = []
        self.status_response = {"dps": {"109": "sleep"}}

    def status(self):
        return self.status_response

    def set_value(self, dp, value):
        self.calls.append((str(dp), value))
        if self.fail_all:
            raise OSError("network down")
        if self.fail_switch and str(dp) == str(ev.DP_SWITCH):
            raise OSError("network down")

    def switch_sends(self):
        return [c for c in self.calls if c[0] == str(ev.DP_SWITCH)]


def make_ctrl(states=None):
    c = ev.EVChargerControl()
    c.states = dict(states or {})
    # Jedno źródło prawdy dla stanu runtime — ten sam kod, który wykonuje
    # initialize() na żywym HA. Bez tego testy stopniowo rozjeżdżały się
    # z produkcją przy każdym nowym polu.
    c._init_runtime_state()
    c._device = FakeDevice()
    return c


def ha_data(surplus_w=0, soc=100.0, price=1.0):
    return {"soc": soc, "pv_power": 0.0, "load_power": 0.0, "grid_power": 0.0,
            "avg_available_kw": surplus_w / 1000.0, "surplus_w": surplus_w,
            "price": price}


def set_env(c, pv, load, pcc, soc=100.0, price=1.0):
    """Ustaw sensory HA. load to CAŁE zużycie domu, razem z ładowarką."""
    c.states.update({
        ev.SENSOR_SOC: str(soc), ev.SENSOR_PV_POWER: str(pv),
        ev.SENSOR_LOAD_POWER: str(load), ev.SENSOR_GRID_POWER: str(pcc),
        ev.SENSOR_PRICE: str(price),
    })


# Napiecia Control Pilot zmierzone na tym egzemplarzu (2026-08-20/25).
CP_ODPIETE   = 11.7   # stan A
CP_PODLACZONE = 8.6   # stan B
CP_LADUJE     = 5.6   # stan C


def charger(status="SLEEP", power_w=0, online=True, metrics_raw=None,
            current_a=0, schedule=None, cp_volts=CP_PODLACZONE):
    """Domyslnie auto PODLACZONE - inaczej kazdy istniejacy test musialby
    o tym pamietac, a sprawdzaja co innego."""
    car = None if cp_volts is None else cp_volts < ev.CP_CONNECTED_MAX_V
    return {"status": status, "current_a": current_a, "power_w": power_w,
            "metrics": {}, "online": online, "schedule": schedule, "switch": None,
            "metrics_raw": metrics_raw,
            "cp_volts": cp_volts, "car_connected": car}


# Realna próbka zamrożonego DP 102 z awarii 2026-08-11 (identyczna przez 36 h)
FROZEN_RAW = ('{"L1":[2430,0,0],"L2":[2430,0,0],"L3":[2430,0,0],'
              '"t":330,"p":0,"d":0,"e":0}')


def live_raw(volts=2430, amps=0, watts=0, temp=330):
    """Żywy DP 102 — realny pomiar drga między odczytami."""
    return json.dumps({"L1": [volts, amps, watts], "L2": [volts, amps, watts],
                       "L3": [volts, amps, watts], "t": temp, "p": watts,
                       "d": 0, "e": 0}, separators=(",", ":"))


# ── Testy ────────────────────────────────────────────────────────────────────
def test_surplus_to_current():
    c = make_ctrl()
    assert c._surplus_to_current(690) == 6, "ponizej minimum -> clamp do 6A"
    assert c._surplus_to_current(5000) == 7, "5000/690 = 7.2 -> 7A"
    assert c._surplus_to_current(50000) == 16, "clamp do 16A"


def test_surplus_deficit_is_negative():
    # K1: import 2 kW nie może być maskowany floorem +1000 W
    c = make_ctrl({
        ev.SENSOR_SOC: "100", ev.SENSOR_PV_POWER: "1.0",
        ev.SENSOR_LOAD_POWER: "3.0", ev.SENSOR_GRID_POWER: "-2.0",
        ev.SENSOR_PRICE: "1.0",
    })
    data = c._get_ha_data(charger("SLEEP"))
    assert data["surplus_w"] == -1000, f"oczekiwano -1000, jest {data['surplus_w']}"


def test_surplus_sees_battery_masking():
    # K1: falownik trzyma PCC~0 rozladowujac magazyn — PV-dom widzi deficyt
    c = make_ctrl({
        ev.SENSOR_SOC: "100", ev.SENSOR_PV_POWER: "1.0",
        ev.SENSOR_LOAD_POWER: "5.0", ev.SENSOR_GRID_POWER: "0.0",
        ev.SENSOR_PRICE: "1.0",
    })
    data = c._get_ha_data(charger("SLEEP"))
    assert data["surplus_w"] == -3000, f"oczekiwano -3000, jest {data['surplus_w']}"


def test_surplus_battery_charging_uses_pcc():
    # Magazyn dobija sie (PCC < PV-dom): min() nie podbiera mocy baterii
    c = make_ctrl({
        ev.SENSOR_SOC: "96", ev.SENSOR_PV_POWER: "6.0",
        ev.SENSOR_LOAD_POWER: "1.0", ev.SENSOR_GRID_POWER: "2.0",
        ev.SENSOR_PRICE: "1.0",
    })
    data = c._get_ha_data(charger("SLEEP"))
    assert data["surplus_w"] == 3000, f"oczekiwano 3000 (PCC 2kW + bias), jest {data['surplus_w']}"


def test_sofar_sensors_from_single_integration():
    # 02.10.2026: solax_modbus i solarman na jednym loggerze dostawaly nawzajem
    # swoje ramki, a solax lezal 21 h. Sterowanie czyta tylko solarmana.
    for ent in (ev.SENSOR_SOC, ev.SENSOR_PV_POWER, ev.SENSOR_LOAD_POWER,
                ev.SENSOR_GRID_POWER):
        assert ent.startswith("sensor.sofar_logger_"), f"{ent} spoza solarmana"


def test_power_in_watts_normalized_to_kw():
    # Solarman podaje moc w W, logika liczy w kW. Ten sam stan co
    # test_surplus_deficit_is_negative, tylko w watach z jednostka w atrybucie.
    c = make_ctrl({
        ev.SENSOR_SOC: "100", ev.SENSOR_PV_POWER: "1000",
        ev.SENSOR_LOAD_POWER: "3000", ev.SENSOR_GRID_POWER: "-2000",
        ev.SENSOR_PRICE: "1.0",
        (ev.SENSOR_PV_POWER, "unit_of_measurement"): "W",
        (ev.SENSOR_LOAD_POWER, "unit_of_measurement"): "W",
        (ev.SENSOR_GRID_POWER, "unit_of_measurement"): "W",
    })
    data = c._get_ha_data(charger("SLEEP"))
    assert data["surplus_w"] == -1000, f"oczekiwano -1000, jest {data['surplus_w']}"
    assert data["grid_power"] == -2.0, f"PCC w kW, jest {data['grid_power']}"
    assert data["pv_power"] == 1000, f"pv_power w W, jest {data['pv_power']}"


def test_surplus_stable_across_session_start():
    # Kompensacja poboru ladowarki musi isc PRZED usrednianiem — inaczej
    # srednia miesza probki z rozna moca ladowania i prad skacze po starcie.
    c = make_ctrl()
    # t1: auto nie laduje, PV 8 kW, dom 1 kW -> dostepne 7 kW
    set_env(c, pv=8.0, load=1.0, pcc=7.0)
    d1 = c._get_ha_data(charger("SLEEP"))
    # t2: auto laduje 7.59 kW (11A) -> dom 8.59 kW, PCC -0.59; dostepne dalej 7 kW
    set_env(c, pv=8.0, load=8.59, pcc=-0.59)
    d2 = c._get_ha_data(charger("WORKING", power_w=7590))
    assert abs(d1["surplus_w"] - d2["surplus_w"]) < 50, \
        f"nadwyzka skoczyla po starcie sesji: {d1['surplus_w']:.0f} -> {d2['surplus_w']:.0f}"
    assert c._surplus_to_current(d2["surplus_w"]) == c._surplus_to_current(d1["surplus_w"])


def test_solar_regulation_converges_under_cloud():
    # Petla domkniecia: zachmurzenie ma redukowac prad, nie podkrecac go.
    c = make_ctrl()
    current_a = 11
    targets = []
    for _ in range(6):
        ev_kw = current_a * 3 * 230 / 1000.0
        pv, base = 1.0, 1.5                       # gesta chmura
        load = base + ev_kw
        pcc = max(pv - load, -0.5)                # magazyn maskuje deficyt
        set_env(c, pv=pv, load=load, pcc=pcc, soc=99.0)
        cd = charger("WORKING", power_w=int(ev_kw * 1000))
        mode, target = c._decide(c._get_ha_data(cd), cd)
        targets.append((mode, target))
        if mode == "SOLAR":
            current_a = target
        else:
            current_a = 0
    assert targets[-1][0] == "IDLE", f"po 6 iteracjach chmury oczekiwano IDLE, jest {targets}"
    solar_targets = [t for m, t in targets if m == "SOLAR"]
    assert solar_targets == sorted(solar_targets, reverse=True), \
        f"prad ma maleć, nie rosnąć: {solar_targets}"


def test_current_does_not_chatter_at_step_boundary():
    # REGRESJA (zaobserwowane 2026-07-28 13:36-13:37): 10A -> 11A -> 10A w 60 s.
    # Nadwyzka oscylowala wokol granicy stopnia 11A (7590 W), a gole int()
    # przerzucalo cel tam i z powrotem. Wallbox pikal przy kazdej zmianie.
    c = make_ctrl()
    c._last_sent_current = 10
    targets = []
    for surplus in (7600, 7550, 7620, 7580, 7610, 7595):
        t = c._smooth_current(surplus)
        targets.append(t)
        c._last_sent_current = t
    assert set(targets) == {10}, f"prad ma stac na 10A przy szumie wokol granicy: {targets}"


def test_current_rises_when_surplus_really_holds():
    # Wygladzanie nie moze zablokowac realnego wzrostu — ma go tylko opoznic
    c = make_ctrl()
    c._last_sent_current = 10
    out = []
    for _ in range(3):
        t = c._smooth_current(9000)
        out.append(t)
        c._last_sent_current = t
    assert out[0] == 10, f"pierwsza probka jeszcze nie podnosi: {out}"
    assert out[-1] > 10, f"po utrzymaniu nadwyzki prad ma wzrosnac: {out}"


def test_small_current_drop_is_damped():
    # Male redukcje wygladzamy — krotkie zejscie w magazyn jest akceptowalne
    # (decyzja Tomka 2026-07-28), a rzadsze zmiany to spokojniejszy wallbox.
    c = make_ctrl()
    c._last_sent_current = 10
    first = c._smooth_current(6300)          # ~9A, spadek o 1A
    assert first == 10, f"pojedyncza probka nie obniza: {first}"
    second = c._smooth_current(6300)
    assert second == 9, f"po potwierdzeniu obniza: {second}"


def test_large_current_drop_is_immediate():
    # Nagly duzy pobor (pompa ciepla, piekarnik) — redukcja bez czekania,
    # zeby nie przekroczyc przylacza 11 kW.
    c = make_ctrl()
    c._last_sent_current = 14
    t = c._smooth_current(4200)              # ~6A, spadek o 8A
    assert t <= 14 - ev.CURRENT_FAST_DROP_A, f"duzy spadek ma isc od razu, jest {t}"


def test_real_log_sequence_has_fewer_changes():
    # Realne nadwyzki z logow 2026-07-28 13:34-13:37 (te same, ktore dawaly
    # 5 zmian pradu w 3 minuty). Wygladzanie ma ich wyraznie ubyc.
    obs = [4757, 6600, 6670, 6803, 6993, 7710, 6907, 5097]
    naive = [max(6, min(16, int(s / 690))) for s in obs]
    naive_changes = sum(1 for a, b in zip(naive, naive[1:]) if a != b)

    c = make_ctrl()
    c._last_sent_current = 0
    smoothed = []
    for s in obs:
        t = c._smooth_current(s)
        smoothed.append(t)
        c._last_sent_current = t
    changes = sum(1 for a, b in zip(smoothed, smoothed[1:]) if a != b)

    assert changes < naive_changes, \
        f"wygladzanie ma zmniejszyc liczbe zmian: {changes} vs {naive_changes} " \
        f"(smoothed={smoothed}, naive={naive})"


def test_frozen_dp102_does_not_fake_deficit():
    # Zamrozony DP 102 (WORKING + 0W) nie moze wygladac jak wielki deficyt —
    # inaczej skrypt STOPuje realnie trwajaca sesje zamiast dac ostrzec watchdogowi.
    c = make_ctrl()
    c._last_nonzero_power_w = 7590.0
    c._working_zero_power_streak = ev.FROZEN_DP_FALLBACK_ITERS
    set_env(c, pv=8.0, load=8.59, pcc=-0.59)          # auto realnie bierze 7.59 kW
    frozen = charger("WORKING", power_w=0)             # ale pomiar pokazuje 0
    data = c._get_ha_data(frozen)
    mode, _ = c._decide(data, frozen)
    assert mode == "SOLAR", f"oczekiwano SOLAR (bez STOPu), jest {mode}"


def test_frozen_dp102_fallback_needs_streak():
    # Chwilowe WORKING+0W tuz po starcie (negocjacja auta) nie uruchamia fallbacku
    c = make_ctrl()
    c._last_nonzero_power_w = 7590.0
    c._working_zero_power_streak = 0
    set_env(c, pv=8.0, load=1.0, pcc=7.0)
    data = c._get_ha_data(charger("WORKING", power_w=0))
    assert data["surplus_w"] == 8000, f"bez streaka brak kompensacji, jest {data['surplus_w']}"


def test_decide_solar_stops_below_hysteresis():
    # surplus_w to juz pelna dostepna moc (z kompensacja ladowarki) — ponizej STOP -> IDLE
    c = make_ctrl()
    mode, cur = c._decide(ha_data(surplus_w=1140), charger("WORKING", power_w=4140))
    assert (mode, cur) == ("IDLE", 0), f"oczekiwano IDLE, jest {(mode, cur)}"


def test_decide_solar_reduces_to_min_on_deficit():
    # Dostepne 3140 W przy ladowaniu 4140 W -> zejdz do 6A, nie podkrecaj
    c = make_ctrl()
    mode, cur = c._decide(ha_data(surplus_w=3140), charger("WORKING", power_w=4140))
    assert (mode, cur) == ("SOLAR", 6), f"oczekiwano SOLAR 6A, jest {(mode, cur)}"


def test_decide_no_start_below_threshold():
    c = make_ctrl()
    mode, cur = c._decide(ha_data(surplus_w=1500), charger("SLEEP"))
    assert (mode, cur) == ("IDLE", 0)


def test_decide_starts_above_threshold():
    c = make_ctrl()
    mode, cur = c._decide(ha_data(surplus_w=5000), charger("SLEEP"))
    assert (mode, cur) == ("SOLAR", 7)


def test_decide_negative_price_uses_buffered_current():
    # S2: przy ujemnej cenie nie bierzemy pelnych 16A (11 kW = cale przylacze)
    c = make_ctrl()
    mode, cur = c._decide(ha_data(surplus_w=0, price=-0.5), charger("SLEEP"))
    assert (mode, cur) == ("NEGATIVE_PRICE", ev.NEGATIVE_PRICE_CURRENT_A)
    assert cur < ev.MAX_CURRENT_A


def test_decide_battery_priority():
    c = make_ctrl()
    mode, cur = c._decide(ha_data(surplus_w=5000, soc=80.0), charger("SLEEP"))
    assert (mode, cur) == ("BATTERY_PRIORITY", 0)


def test_apply_start_retries_failed_send():
    # K2: nieudana wysylka START nie moze blokowac na stale
    c = make_ctrl()
    c._device.fail_switch = True
    c._apply_decision("SOLAR", 6, charger("SLEEP"))
    assert c._last_sent_switch is None, "porazka wysylki nie moze ustawic _last_sent_switch"
    c._apply_decision("SOLAR", 6, charger("SLEEP"))
    assert len(c._device.switch_sends()) == 2, "retry co iteracje przy nieudanej wysylce"
    c._device.fail_switch = False
    c._apply_decision("SOLAR", 6, charger("SLEEP"))
    assert c._last_sent_switch is True


def test_apply_start_retries_no_effect_then_gives_up():
    # K2: START wyslany OK, ale wallbox nie laduje -> max 3 ponowienia co 4 iteracje
    c = make_ctrl()
    for _ in range(30):
        c._apply_decision("SOLAR", 6, charger("SLEEP"))
    sends = len(c._device.switch_sends())
    assert sends == 1 + ev.SWITCH_MAX_START_RETRIES, \
        f"oczekiwano {1 + ev.SWITCH_MAX_START_RETRIES} wysylek START, jest {sends}"


def test_apply_start_counters_reset_when_working():
    c = make_ctrl()
    c._apply_decision("SOLAR", 6, charger("SLEEP"))
    for _ in range(3):
        c._apply_decision("SOLAR", 6, charger("SLEEP"))
    c._apply_decision("SOLAR", 6, charger("WORKING", power_w=4140))
    assert c._switch_mismatch_iters == 0
    assert c._start_retries == 0


def test_apply_stop_retries_then_stops_clicking():
    # K2 + Problem 13: STOP ponawiany, ale nie w nieskonczonosc (cykle stycznika)
    c = make_ctrl()
    for _ in range(60):
        c._apply_decision("BATTERY_PRIORITY", 0, charger("WORKING", power_w=4140))
    sends = [v for _, v in c._device.switch_sends()]
    assert all(v is False for v in sends)
    assert len(sends) == 1 + ev.SWITCH_MAX_STOP_RETRIES, \
        f"oczekiwano {1 + ev.SWITCH_MAX_STOP_RETRIES} STOPow, jest {len(sends)}"
    assert any(lvl == "ERROR" for lvl, _ in c.logs), "brak eskalacji do ERROR"


def test_apply_start_immediate_after_idle_gap():
    # Po przerwie IDLE (ladowarka stoi) START ma isc od razu, bez cyklu ponowien
    c = make_ctrl()
    c._apply_decision("SOLAR", 6, charger("SLEEP"))
    assert len(c._device.switch_sends()) == 1
    c._apply_decision("IDLE", 0, charger("SLEEP"))       # nadwyzka znikla
    c._apply_decision("SOLAR", 6, charger("SLEEP"))      # i wrocila
    assert len(c._device.switch_sends()) == 2, "START po powrocie nadwyzki ma isc od razu"


def test_apply_stop_failed_send_retries_next_iteration():
    c = make_ctrl()
    c._device.fail_switch = True
    c._apply_decision("BATTERY_PRIORITY", 0, charger("WORKING", power_w=4140))
    assert c._last_sent_switch is None
    c._device.fail_switch = False
    c._apply_decision("BATTERY_PRIORITY", 0, charger("WORKING", power_w=4140))
    assert c._last_sent_switch is False


def test_charger_data_detects_error_dict():
    # S1: tinytuya zwraca {"Error": ...} bez wyjatku -> offline, nie "UNKNOWN=gotowy"
    c = make_ctrl()
    c._device.status_response = {"Error": "Network Error", "Err": "901"}
    data = c._get_charger_data()
    assert data["online"] is False
    assert data["status"] == "offline"


def test_charger_data_parses_working():
    c = make_ctrl()
    metrics = json.dumps({"L1": [230, 10, 8], "L2": [230, 10, 8],
                          "L3": [230, 10, 8], "e": 5, "t": 360})
    c._device.status_response = {"dps": {"109": "working", "150": 8, "102": metrics}}
    data = c._get_charger_data()
    assert data["online"] is True
    assert data["status"] == "WORKING"
    assert data["power_w"] == 2400, f"(8+8+8)*100, jest {data['power_w']}"


def test_persistent_atomic_and_corrupt_recovery():
    # S3: uszkodzony JSON -> kopia .corrupt + start od pustego; zapis atomowy
    for p in (DATA_PATH, DATA_PATH + ".corrupt", DATA_PATH + ".tmp"):
        if os.path.exists(p):
            os.remove(p)
    with open(DATA_PATH, "w") as f:
        f.write('{"ev_total_energy_kwh": 12.5, CORRUPT')
    c = make_ctrl()
    assert c._load_persistent("ev_total_energy_kwh", 5.0) == 5.0
    assert os.path.exists(DATA_PATH + ".corrupt"), "uszkodzony plik ma byc odlozony"
    c._save_persistent_many({"ev_month_energy_kwh": 1.5, "ev_total_energy_kwh": 99.9})
    assert c._load_persistent("ev_total_energy_kwh", 0.0) == 99.9
    assert c._load_persistent("ev_month_energy_kwh", 0.0) == 1.5
    assert not os.path.exists(DATA_PATH + ".tmp"), "plik tmp ma zniknac po os.replace"


def test_input_text_payload_fits_255():
    # D4: najgorszy realny przypadek musi miescic sie w limicie input_text
    c = make_ctrl({ev.SENSOR_SOC: "100"})
    c._current_session_kwh = 99.999
    c._month_energy_kwh = 9999.999
    c._total_energy_kwh = 99999.999
    captured = {}

    def capture(service, **kwargs):
        captured[kwargs.get("entity_id")] = kwargs.get("value")

    c.call_service = capture
    c._update_ha_helpers(charger("WORKING", power_w=11040),
                         ha_data(surplus_w=-11040, soc=100.0),
                         "BATTERY_PRIORITY", 16)
    payload = captured["input_text.ev_data"]
    assert len(payload) <= 255, f"payload {len(payload)} znakow: {payload}"


# ── Zdrowie wallboxa: wykrywanie zawieszenia (awaria 2026-08-11) ─────────────
def _pump_health(c, iters, mode="SOLAR", raw=FROZEN_RAW, status="WORKING",
                 power_w=0):
    for _ in range(iters):
        c._update_health(charger(status, power_w=power_w, metrics_raw=raw), mode)


def test_freeze_detected_by_identical_dp102():
    # AWARIA 2026-08-11: wallbox odpowiadał w sieci, ale DP 102 stał w miejscu
    # co do bitu przez 36 h. Napiecie sieci tak nie wyglada — to sygnatura
    # zawieszenia firmware, ostrzejsza niz samo power_w == 0.
    c = make_ctrl()
    _pump_health(c, ev.FROZEN_METRICS_THRESHOLD)
    assert c._is_charger_frozen(), \
        f"po {ev.FROZEN_METRICS_THRESHOLD} identycznych odczytach ma wykryc zawieszenie"


def test_freeze_not_triggered_by_live_metrics():
    # Zywy wallbox: napiecie i temperatura drgaja miedzy odczytami.
    c = make_ctrl()
    for i in range(ev.FROZEN_METRICS_THRESHOLD * 3):
        raw = live_raw(volts=2430 + (i % 5), temp=330 + (i % 3))
        c._update_health(charger("WORKING", metrics_raw=raw), "SOLAR")
    assert not c._is_charger_frozen(), "zmieniajacy sie DP 102 to nie awaria"


def test_freeze_ignored_when_not_trying_to_charge():
    # Auto odpiete na noc — DP 102 moze stac, ale to nie jest awaria,
    # bo skrypt i tak niczego nie chce od wallboxa.
    c = make_ctrl()
    _pump_health(c, ev.FROZEN_METRICS_THRESHOLD * 2, mode="BATTERY_PRIORITY",
                 status="SLEEP")
    assert not c._is_charger_frozen(), "postoj bez checi ladowania to nie awaria"


def test_freeze_survives_mode_flapping():
    # REGRESJA 2026-08-11 12:27: nadwyzka migotala wokol progu, tryb skakal
    # SOLAR <-> IDLE i zerowal licznik przy stanie 40. Watchdog przez to
    # potrafil nie uderzyc ani razu przez cala awarie.
    c = make_ctrl()
    for i in range(ev.FROZEN_METRICS_THRESHOLD * 2):
        mode = "SOLAR" if i % 3 else "IDLE"        # co trzecia iteracja IDLE
        c._update_health(charger("WORKING", metrics_raw=FROZEN_RAW), mode)
    assert c._is_charger_frozen(), \
        "migotanie trybu nie moze kasowac wykrycia zawieszenia"


def test_freeze_not_reported_right_after_long_idle():
    # Auto stoi podpiete cala noc albo czeka na slonce w stanie PAUSE — prad
    # nie plynie, wiec DP 102 moze sie nie zmieniac i nic to nie znaczy.
    # Po powrocie nadwyzki licznik ma ruszyc od zera i dac wallboxowi pelne
    # okno obserwacji, zamiast krzyczec o awarii w pierwszej iteracji.
    c = make_ctrl()
    _pump_health(c, 40, mode="IDLE", status="PAUSE")
    c._update_health(charger("WORKING", metrics_raw=FROZEN_RAW), "SOLAR")
    assert not c._is_charger_frozen(), \
        "po dlugim postoju licznik ma ruszyc od zera, nie alarmowac natychmiast"


def test_freeze_notifies_once_and_dismisses_on_recovery():
    # 36 h ciszy bylo glownym kosztem tej awarii — ma powstac powiadomienie
    # w HA, dokladnie jedno na epizod, i ma zniknac po powrocie do pracy.
    c = make_ctrl()
    _pump_health(c, ev.FROZEN_METRICS_THRESHOLD + 5)
    creates = [s for s, _ in c.service_calls if s == "persistent_notification/create"]
    assert len(creates) == 1, f"oczekiwano 1 powiadomienia, jest {len(creates)}"

    # Reboot pomogl: DP 102 rusza, moc rosnie
    for i in range(3):
        c._update_health(charger("WORKING", power_w=3700,
                                 metrics_raw=live_raw(2430 + i, amps=60,
                                                      watts=37)), "SOLAR")
    dismisses = [s for s, _ in c.service_calls
                 if s == "persistent_notification/dismiss"]
    assert len(dismisses) == 1, "po powrocie do pracy powiadomienie ma zniknac"


def test_unresponsive_commands_escalate():
    # AWARIA 2026-08-11: 4 x START bez efektu (status IDLE) wczoraj i 4 x STOP
    # bez efektu (status WORKING) dzis. Osobne liczniki nie laczyly kropek.
    c = make_ctrl()
    for _ in range(60):
        c._apply_decision("BATTERY_PRIORITY", 0, charger("WORKING", power_w=4140))
    assert c._unresponsive_cmds >= ev.UNRESPONSIVE_CMD_THRESHOLD, \
        f"komendy bez efektu maja sie zliczac, jest {c._unresponsive_cmds}"
    c._update_health(charger("WORKING", metrics_raw=live_raw()), "BATTERY_PRIORITY")
    creates = [s for s, _ in c.service_calls if s == "persistent_notification/create"]
    assert creates, "wallbox ignorujacy komendy ma dac powiadomienie"


def test_unresponsive_counter_resets_when_command_works():
    c = make_ctrl()
    for _ in range(20):
        c._apply_decision("BATTERY_PRIORITY", 0, charger("WORKING", power_w=4140))
    assert c._unresponsive_cmds > 0
    c._apply_decision("BATTERY_PRIORITY", 0, charger("PAUSE"))   # STOP zadzialal
    assert c._unresponsive_cmds == 0, "skuteczna komenda zeruje licznik"


def test_zero_power_streak_survives_mode_flapping():
    # Ten sam blad migotania dotykal fallbacku kompensacji: przy zerowanym
    # streaku skrypt przestawal podstawiac ostatnia znana moc i widzial
    # wielki deficyt, wiec STOPowal realnie trwajaca sesje.
    c = make_ctrl()
    c._last_nonzero_power_w = 7590.0
    for i in range(6):
        mode = "IDLE" if i == 3 else "SOLAR"
        c._update_diag(charger("WORKING", power_w=0), mode)
    assert c._working_zero_power_streak >= ev.FROZEN_DP_FALLBACK_ITERS, \
        f"streak ma przezyc chwilowe IDLE, jest {c._working_zero_power_streak}"


# ── Ponawianie startu i budzenie sesji ───────────────────────────────────────
def test_start_retries_resume_after_cooldown():
    # AWARIA 2026-08-10: o 10:30 skrypt zapisal "odpuszczam do zmiany warunkow"
    # i przy nadwyzce 8.6 kW nie sprobowal juz ANI RAZU do konca dnia. Reset
    # licznika byl mozliwy tylko w galezi nieaktywnego trybu, a przy trwalej
    # nadwyzce ta galaz nigdy nie jest osiagana.
    c = make_ctrl()
    for _ in range(30):
        c._apply_decision("SOLAR", 6, charger("SLEEP"))
    sends_before = len(c._device.switch_sends())
    assert sends_before == 1 + ev.SWITCH_MAX_START_RETRIES, \
        f"najpierw seria prob, jest {sends_before}"

    for _ in range(ev.START_RETRY_COOLDOWN_ITERS + ev.SWITCH_RETRY_ITERATIONS + 2):
        c._apply_decision("SOLAR", 6, charger("SLEEP"))
    assert len(c._device.switch_sends()) > sends_before, \
        "po cooldownie skrypt ma sprobowac ponownie, a nie milczec do konca dnia"


def test_start_retries_reset_on_status_change():
    # Zmiana statusu ladowarki to zmiana warunkow (przepiety kabel, wallbox
    # wrocil po reboocie) — liczniki prob maja ruszyc od nowa.
    c = make_ctrl()
    for _ in range(30):
        c._apply_decision("SOLAR", 6, charger("SLEEP"))
    sends_before = len(c._device.switch_sends())
    for _ in range(ev.SWITCH_RETRY_ITERATIONS + 1):
        c._apply_decision("SOLAR", 6, charger("IDLE"))
    assert len(c._device.switch_sends()) > sends_before, \
        "po zmianie statusu ma wrocic do ponawiania"


def test_wake_cycle_when_car_stops_drawing():
    # Wallbox trzyma WORKING, ale auto nie pobiera (zasnelo po STOPie —
    # Stellantis nie wznawia sesji sam). Bez cyklu STOP/START skrypt nie ma
    # zadnej sciezki wznowienia: warunek `not charger_working` nigdy nie jest
    # prawdziwy, wiec START nie idzie (2026-08-11, 36 h martwego stanu).
    c = make_ctrl()
    c._last_sent_switch = True
    c._working_zero_power_streak = ev.WAKE_CYCLE_AFTER_ITERS
    c._apply_decision("SOLAR", 6, charger("WORKING", power_w=0))
    sends = c._device.switch_sends()
    assert sends and sends[-1][1] is False, \
        f"cykl budzenia zaczyna sie od STOP, jest {sends}"


def test_wake_cycle_is_limited():
    # Problem 13 (maj 2026): kazdy STOP to cykl stycznika, slyszalny przez okno.
    # Budzenie musi miec twardy limit, nie moze przejsc w wieczne klikanie.
    c = make_ctrl()
    c._last_sent_switch = True
    for _ in range(200):
        c._working_zero_power_streak = ev.WAKE_CYCLE_AFTER_ITERS
        c._apply_decision("SOLAR", 6, charger("WORKING", power_w=0))
    stops = [v for _, v in c._device.switch_sends() if v is False]
    assert len(stops) <= ev.WAKE_CYCLE_MAX_ATTEMPTS, \
        f"budzenie ma miec twardy limit, jest {len(stops)} STOPow"


def test_wake_cycle_not_triggered_too_early():
    # Auto negocjuje z wallboxem ~minute po starcie — 0 W przez chwile
    # to norma, nie powod do szarpania stycznikiem.
    c = make_ctrl()
    c._last_sent_switch = True
    c._working_zero_power_streak = ev.WAKE_CYCLE_AFTER_ITERS - 1
    c._apply_decision("SOLAR", 6, charger("WORKING", power_w=0))
    assert not c._device.switch_sends(), "przed progiem zadnych komend switch"


def test_wake_attempts_reset_when_power_returns():
    c = make_ctrl()
    c._wake_attempts = 1
    c._apply_decision("SOLAR", 6, charger("WORKING", power_w=4140))
    assert c._wake_attempts == 0, "realny pobor zeruje licznik budzen"


# ── Sprzezenie zwrotne: prad i harmonogram ───────────────────────────────────
def _current_sends(c):
    return [v for dp, v in c._device.calls if dp == str(ev.DP_CURRENT)]


def test_current_mismatch_is_detected_and_retried():
    # AWARIA 2026-08-11: skrypt wyslal 6A, 9A, 7A, 8A do zawieszonego wallboxa
    # i kazda uznal za sukces, bo set_value nie rzucil wyjatkiem. DP 150 byl
    # czytany, ale nigdy porownywany z tym, co wyslalismy.
    c = make_ctrl()
    c._last_sent_switch = True
    stuck = charger("WORKING", power_w=4140, current_a=6)   # wallbox stoi na 6A
    c._apply_decision("SOLAR", 9, stuck)
    for _ in range(ev.CURRENT_VERIFY_ITERS + 1):
        c._apply_decision("SOLAR", 9, stuck)
    assert len(_current_sends(c)) >= 2, \
        f"niepotwierdzony prad ma byc ponowiony, wyslano {_current_sends(c)}"


def test_confirmed_current_is_not_resent():
    # Odwrotna strona: gdy wallbox potwierdzil zadany prad, nie ma powodu
    # do ponowien — to byloby pikanie wallboxa z Problemu 23.
    c = make_ctrl()
    c._last_sent_switch = True
    c._apply_decision("SOLAR", 9, charger("WORKING", power_w=4140, current_a=6))
    for _ in range(10):
        c._apply_decision("SOLAR", 9, charger("WORKING", power_w=4140, current_a=9))
    assert len(_current_sends(c)) == 1, \
        f"potwierdzony prad nie wymaga ponowien: {_current_sends(c)}"


def test_current_not_verified_when_charger_idle():
    # Stojacy wallbox moze raportowac inny prad niz ostatnio zadany — to nie
    # jest awaria i nie moze generowac ponowien co minute (Problem 23).
    c = make_ctrl()
    for _ in range(10):
        c._apply_decision("SOLAR", 9, charger("SLEEP", current_a=0))
    assert len(_current_sends(c)) == 1, \
        f"przy stojacym wallboxie bez ponowien pradu: {_current_sends(c)}"


def test_cloud_pushed_schedule_is_cleared():
    # 2026-08-11 13:09, tuz po reboocie wallboxa: chmura Tuya wepchnela
    # {"ss":"15:00","se":"17:00"}. Skrypt czyscil DP 151 tylko w initialize()
    # i _send_start(), wiec przy wallboxie w WORKING harmonogram tam zostawal.
    c = make_ctrl()
    pushed = '{"m":0,"dt":0,"ss":"15:00","se":"17:00"}'
    c._update_diag(charger("WORKING", power_w=4140, schedule=pushed), "SOLAR")
    assert [v for dp, v in c._device.calls if dp == "151"], \
        "wepchniety harmonogram ma byc od razu wyczyszczony"


def test_empty_schedule_is_not_touched():
    c = make_ctrl()
    empty = '{"m":0,"dt":0,"ss":"00:00","se":"00:00"}'
    c._update_diag(charger("WORKING", power_w=4140, schedule=empty), "SOLAR")
    assert not [v for dp, v in c._device.calls if dp == "151"], \
        "pusty harmonogram nie wymaga czyszczenia"


def test_schedule_clearing_has_a_limit():
    # Gdyby chmura wpychala harmonogram w kolko, nie wolno wpasc w ping-pong
    # komend co 30 s.
    c = make_ctrl()
    for i in range(40):
        pushed = '{"m":0,"dt":0,"ss":"1%d:00","se":"17:00"}' % (i % 10)
        c._update_diag(charger("WORKING", power_w=4140, schedule=pushed), "SOLAR")
    clears = [v for dp, v in c._device.calls if dp == "151"]
    assert len(clears) <= ev.SCHEDULE_CLEAR_MAX, \
        f"czyszczenie harmonogramu ma miec limit, jest {len(clears)}"


def test_awaria_2026_08_11_wykryta_w_kilka_minut():
    # Pelny scenariusz awarii: wallbox zamrozony (DP 102 identyczny co do bitu),
    # nadwyzka migocze wokol progu wiec tryb skacze SOLAR/IDLE, status stoi na
    # WORKING. Realnie trwalo to 36 godzin w calkowitej ciszy.
    c = make_ctrl()
    wykryto_po = None
    for i in range(30):
        mode = "SOLAR" if i % 4 else "IDLE"
        c._update_health(charger("WORKING", metrics_raw=FROZEN_RAW), mode)
        if [s for s, _ in c.service_calls if s == "persistent_notification/create"]:
            wykryto_po = (i + 1) * ev.UPDATE_INTERVAL_S / 60.0
            break
    assert wykryto_po is not None, "awaria musi zostac wykryta"
    assert wykryto_po <= 10, f"oczekiwano wykrycia w ~5 min, jest {wykryto_po} min"


# ── Wykrywanie podlaczonego auta (awaria 2026-08-25) ────────────────────────
# 25.08 auto stalo odpiete od 10:25 do 15:34. Skrypt wyslal w tym czasie 72
# komendy START do pustego gniazda i wygenerowal DWA FALSZYWE ALARMY o awarii,
# z ktorych pierwszy wisial piec godzin. Fałszywy alarm jest grozniejszy niz
# zmarnowana energia: powiadomienie, ktore myli sie regularnie, przestaje byc
# czytane - i wtedy przepada to prawdziwe.

def test_cp_rozpoznaje_stan_kabla():
    assert ev.EVChargerControl._car_connected(CP_ODPIETE) is False
    assert ev.EVChargerControl._car_connected(CP_PODLACZONE) is True
    assert ev.EVChargerControl._car_connected(CP_LADUJE) is True


def test_cp_parsowanie_z_dp106():
    czytaj = ev.EVChargerControl._read_cp_volts
    realny = ('{"r":"Type B, AC 30mA + DC 6mA","fv":"2.9.4","cp":"11.7",'
              '"t":"850","e":"12246"}')
    assert czytaj(realny) == 11.7
    assert czytaj('{"fv":"2.9.4"}') is None, "brak pola cp to None, nie wyjatek"
    assert czytaj("nie-json") is None
    assert czytaj(None) is None


def test_brak_auta_blokuje_start():
    # REGRESJA 25.08: 72 komendy START do pustego gniazda przy nadwyzce 5-8 kW.
    c = make_ctrl()
    set_env(c, pv=8.0, load=0.5, pcc=7.0)
    mode, target = c._decide(ha_data(surplus_w=8000), charger("IDLE", cp_volts=CP_ODPIETE))
    assert mode == "IDLE", f"bez auta nie ma czego ladowac, a tryb wyszedl {mode}"
    assert target == 0


def test_brak_auta_nie_wysyla_zadnej_komendy():
    c = make_ctrl()
    for _ in range(30):
        c._apply_decision("IDLE", 0, charger("IDLE", cp_volts=CP_ODPIETE))
    assert not c._device.switch_sends(), \
        f"do pustego gniazda nie leci nic, poszlo {len(c._device.switch_sends())} komend"


def test_brak_auta_nie_alarmuje_o_awarii():
    # To jest ten falszywy alarm z 25.08 10:30, ktory wisial 5 godzin.
    c = make_ctrl()
    for _ in range(ev.FROZEN_METRICS_THRESHOLD * 3):
        c._update_health(charger("IDLE", metrics_raw=FROZEN_RAW,
                                 cp_volts=CP_ODPIETE), "SOLAR")
    assert not c._is_charger_frozen(), \
        "stojacy pomiar przy odpietym aucie to norma, nie awaria"
    creates = [s for s, _ in c.service_calls if s == "persistent_notification/create"]
    assert not creates, f"nie moze powstac powiadomienie, jest {len(creates)}"
    assert not _pushes(c), "i zadnego pusha na telefon"


def test_podlaczone_auto_nadal_alarmuje():
    # Druga strona medalu: prawdziwa awaria ma byc wykryta jak dotad.
    c = make_ctrl()
    _pump_health(c, ev.FROZEN_METRICS_THRESHOLD + 1)   # helper: auto podlaczone
    assert c._is_charger_frozen(), "z podlaczonym autem zamrozony pomiar to awaria"
    creates = [s for s, _ in c.service_calls if s == "persistent_notification/create"]
    assert creates, "i ma o niej powiadomic"


def test_nieznane_cp_nie_blokuje_ladowania():
    # Brak danych nie moze unieruchomic sterowania - gorzej wyslac zbedna
    # komende niz przegapic realna nadwyzke.
    c = make_ctrl()
    set_env(c, pv=8.0, load=0.5, pcc=5.0)
    mode, target = c._decide(ha_data(surplus_w=5000), charger("PAUSE", cp_volts=None))
    assert mode == "SOLAR", f"przy nieznanym cp dzialamy jak dotad, wyszlo {mode}"
    assert target >= ev.MIN_CURRENT_A


def test_odlaczenie_auta_w_trakcie_ladowania():
    # Kabel wyciagniety przy pracujacej sesji: przestajemy sterowac.
    c = make_ctrl()
    set_env(c, pv=8.0, load=0.5, pcc=5.0)
    mode, _ = c._decide(ha_data(surplus_w=5000), charger("WORKING", power_w=4000,
                                                         cp_volts=CP_LADUJE))
    assert mode == "SOLAR", "warunek wstepny: z autem ladujemy"
    mode, target = c._decide(ha_data(surplus_w=5000), charger("WORKING", power_w=0,
                                                              cp_volts=CP_ODPIETE))
    assert mode == "IDLE" and target == 0, "po wypieciu kabla schodzimy do IDLE"


def test_idleins_counts_as_car_connected():
    # Sniffer 2026-08-19 15:04:49 zlapal nieznany dotad stan przejsciowy:
    # PAUSE -> IDLE -> IDLEINS -> WORKING. Poza lista stanow oznaczal dla
    # _decide() "auto niepodlaczone", czyli iteracje bez sterowania.
    c = make_ctrl()
    set_env(c, pv=8.0, load=0.5, pcc=5.0)
    mode, target = c._decide(ha_data(surplus_w=5000), charger("IDLEINS"))
    assert mode == "SOLAR", \
        f"IDLEINS to auto podlaczone i gotowe, a tryb wyszedl {mode}"
    assert target >= ev.MIN_CURRENT_A, "przy 5 kW nadwyzki ma ruszyc ladowanie"


def test_freeze_detected_in_idleins():
    # Wariant grozniejszy: zawieszenie w stanie spoza list bylo niewidoczne
    # dla watchdoga, bo zamrozenie liczy sie tylko przy checi ladowania.
    c = make_ctrl()
    _pump_health(c, ev.FROZEN_METRICS_THRESHOLD + 1, status="IDLEINS")
    assert c._is_charger_frozen(), \
        "zawieszenie w IDLEINS tez ma byc wykryte"


# ── Automatyczny restart wallboxa (awaria 2026-08-18/19) ────────────────────
# Kontekst: wallbox stanal 18.08 ok. 13:00, watchdog alarmowal szesc razy,
# a Reboot ze Smart Life klikniety zostal dopiero 19.08 o 11:30. 22,5 godziny
# martwoty i co najmniej 12,2 kWh nadwyzki oddanej do sieci. Alarm idzie teraz
# pushem przez script.powiadomienie na oba telefony.

def _pushes(c):
    return [kw for s, kw in c.service_calls if s == ev.NOTIFY_SERVICE]


def test_push_goes_through_archive_script():
    """Push idzie przez script.powiadomienie (archiwum w dzienniku HA, klik otwiera
    widok Powiadomienia), na telefony Tomka i Oli."""
    c = make_ctrl()
    c._notify_push("EV: test", "treść testowa")
    assert c.service_calls == [(ev.NOTIFY_SERVICE, {
        "tytul": "EV: test", "tresc": "treść testowa",
        "odbiorcy": ev.NOTIFY_ODBIORCY, "tag": "ev_ladowarka",
        "kanal": "Ładowarka EV", "ikona": "mdi:ev-station"})]
    assert ev.NOTIFY_SERVICE == "script/powiadomienie"
    assert ev.NOTIFY_ODBIORCY == ["mobile_app_tomek_vivo_x300_pro", "mobile_app_ola_pixel_10_pro"]


def test_push_falls_back_to_notify_when_script_fails():
    """Brak skryptu albo błąd wywołania nie może zgubić alarmu o awarii."""
    c = make_ctrl()
    orig = c.call_service

    def call_service(service, **kw):
        if service == ev.NOTIFY_SERVICE:
            raise RuntimeError("script not found")
        return orig(service, **kw)
    c.call_service = call_service
    c._notify_push("EV: test", "treść")
    assert c.service_calls == [(ev.NOTIFY_FALLBACK_SERVICE,
                                {"title": "EV: test", "message": "treść"})]


def test_awaria_wysyla_push_i_powiadomienie_bez_komend_do_wallboxa():
    # Zawieszony wallbox daje dokładnie jedno powiadomienie w panelu + push
    # ze wskazówką Smart Life Reboot, bez wysyłania nieistniejącej komendy restartu.
    c = make_ctrl()
    _pump_health(c, ev.FROZEN_METRICS_THRESHOLD + 3)
    creates = [s for s, _ in c.service_calls if s == "persistent_notification/create"]
    assert len(creates) == 1, "ma zostac dokladnie jedno powiadomienie na epizod"
    assert _pushes(c), "alarm ma isc rowniez na telefon"
    assert not c._device.calls, "nie wolno wysylac zadnych komend restartu do wallboxa"


def _o_godzinie(h, dzien="2026-08-20"):
    """Podmienia zegar modulu na konkretna godzine."""
    import datetime as _dt
    teraz = _dt.datetime.strptime(f"{dzien} {h:02d}:05:00", "%Y-%m-%d %H:%M:%S")

    class _DT(_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return teraz

    return types.SimpleNamespace(datetime=_DT, timedelta=_dt.timedelta)


# ── Wylacznik automatyki (2026-09-22) ───────────────────────────────────────
# Kontekst: 22.09 rano magazyn mial 18% SOC, tryb awaryjny byl wlaczony, ale
# wstrzymany progiem SOC_EMERGENCY_MIN. Ladowanie uruchomione recznie ze Smart
# Life (07:34, 7,9 kW) skrypt zatrzymal STOPem w 30 sekund - dwa razy z rzedu.
# Nie bylo zadnego sposobu, zeby powiedziec skryptowi "teraz steruje ja".

def _reczna_sesja(c, watts=26, prad=16):
    """Wallbox laduje z reki: WORKING, ~7,8 kW, auto podlaczone, prad z aplikacji."""
    c._device.status_response = {"dps": {
        "109": "working", "150": prad, "102": live_raw(watts=watts),
        "106": json.dumps({"cp": str(CP_LADUJE)})}}


def _tryb_na_dashboardzie(c):
    tryby = [kw["value"] for s, kw in c.service_calls
             if s == "input_text/set_value"
             and kw.get("entity_id") == "input_text.ev_charger_mode"]
    return tryby[-1] if tryby else None


def test_automatyka_wylaczona_nie_zatrzymuje_recznej_sesji():
    # REGRESJA 22.09 07:34: SOC 18%, reczny START ze Smart Life, skrypt STOP.
    c = make_ctrl({ev.AUTOMATION_ENTITY: "off"})
    set_env(c, pv=0.2, load=8.5, pcc=-8.3, soc=18.0)
    _reczna_sesja(c)
    for _ in range(10):
        c._main_loop({})
    assert not c._device.calls, \
        f"przy wylaczonej automatyce do wallboxa nie leci nic, poszlo: {c._device.calls}"
    assert _tryb_na_dashboardzie(c) == ev.MANUAL_MODE, \
        f"dashboard ma pokazac sterowanie reczne, pokazuje {_tryb_na_dashboardzie(c)}"


def test_ta_sama_sytuacja_z_wlaczona_automatyka_stopuje():
    # Kontrprzyklad dla testu wyzej: to jest zachowanie z 22.09, ktore
    # przy wlaczonej automatyce zostaje (ochrona magazynu przy niskim SOC).
    c = make_ctrl({ev.AUTOMATION_ENTITY: "on"})
    set_env(c, pv=0.2, load=8.5, pcc=-8.3, soc=18.0)
    _reczna_sesja(c)
    c._main_loop({})
    assert (str(ev.DP_SWITCH), False) in c._device.calls, \
        "z automatyka skrypt nadal zatrzymuje ladowanie przy SOC 18%"


def test_brak_encji_automatyki_znaczy_wlaczona():
    # Kod wdrozony przed utworzeniem pomocnika w HA ma dzialac jak dotad.
    c = make_ctrl()
    set_env(c, pv=8.0, load=0.5, pcc=5.0)
    mode, _ = c._decide(ha_data(surplus_w=5000), charger("PAUSE"))
    assert mode == "SOLAR", f"brak encji to automatyka wlaczona, wyszlo {mode}"


def test_automatyka_wylaczona_wygrywa_z_kazdym_trybem():
    # Awaryjny, ujemna cena i noc zimowa naraz - wylacznik ma pierwszenstwo.
    import datetime as _dt
    c = make_ctrl({ev.AUTOMATION_ENTITY: "off", ev.EMERGENCY_MODE_ENTITY: "on",
                   ev.WINTER_MODE_ENTITY: "on"})
    c._emergency_end_time = _dt.datetime.now() + _dt.timedelta(hours=2)
    mode, target = c._decide(ha_data(surplus_w=9000, soc=100.0, price=-0.5),
                             charger("PAUSE"))
    assert (mode, target) == (ev.MANUAL_MODE, 0), f"wyszlo {mode}/{target}"


def test_automatyka_wylaczona_nie_czysci_harmonogramu():
    # Harmonogram ustawiony w Smart Life przy recznym sterowaniu to decyzja
    # czlowieka, a nie smiec wepchniety przez chmure.
    c = make_ctrl({ev.AUTOMATION_ENTITY: "off"})
    for _ in range(3):
        c._update_diag(charger("PAUSE",
                               schedule='{"m":1,"dt":0,"ss":"22:00","se":"06:00"}'),
                       ev.MANUAL_MODE)
    assert not c._device.calls, f"harmonogram ma zostac nietkniety: {c._device.calls}"


def test_automatyka_wylaczona_nie_alarmuje():
    # Chwile przed wylaczeniem skrypt ladowal (okno tolerancji wciaz otwarte),
    # a pomiar stoi. Bez wylacznika to bylby alarm w trakcie recznej sesji -
    # dokladnie tego czlowiek przy sterach nie chce.
    c = make_ctrl({ev.AUTOMATION_ENTITY: "off"})
    _pump_health(c, ev.FROZEN_METRICS_THRESHOLD - 2, mode="SOLAR")
    _pump_health(c, ev.FROZEN_METRICS_THRESHOLD * 2, mode=ev.MANUAL_MODE)
    assert not _pushes(c), "bez pushy przy recznym sterowaniu"
    creates = [s for s, _ in c.service_calls if s == "persistent_notification/create"]
    assert not creates, "i bez powiadomien w panelu"


def test_wylaczenie_automatyki_gasi_tryb_awaryjny():
    # Tryb awaryjny to czesc automatyki. Zostawiony wlaczony odpalilby sie sam
    # po powrocie automatyki, godziny pozniej, bez niczyjej decyzji.
    import datetime as _dt
    c = make_ctrl({ev.AUTOMATION_ENTITY: "off", ev.EMERGENCY_MODE_ENTITY: "on"})
    c._emergency_end_time = _dt.datetime.now() + _dt.timedelta(hours=4)
    c._on_automation_toggle(ev.AUTOMATION_ENTITY, "state", "on", "off", {})
    assert ("input_boolean/turn_off", {"entity_id": ev.EMERGENCY_MODE_ENTITY}) \
        in c.service_calls, "tryb awaryjny ma zgasnac razem z automatyka"


def test_wylaczenie_automatyki_dziala_od_razu():
    # "Natychmiast", nie za 30 s - dashboard od razu pokazuje sterowanie reczne.
    c = make_ctrl({ev.AUTOMATION_ENTITY: "off"})
    c._on_automation_toggle(ev.AUTOMATION_ENTITY, "state", "on", "off", {})
    assert _tryb_na_dashboardzie(c) == ev.MANUAL_MODE


def test_tryb_awaryjny_przy_wylaczonej_automatyce_odbija():
    # Przelacznik awaryjny klikniety przy recznym sterowaniu nic by nie zrobil,
    # a udawalby, ze dziala. Wraca na "off", zeby bylo widac, ze nie dziala.
    c = make_ctrl({ev.AUTOMATION_ENTITY: "off", ev.EMERGENCY_MODE_ENTITY: "on"})
    c._on_emergency_toggle(ev.EMERGENCY_MODE_ENTITY, "state", "off", "on", {})
    assert ("input_boolean/turn_off", {"entity_id": ev.EMERGENCY_MODE_ENTITY}) \
        in c.service_calls
    assert c._emergency_end_time is None
    assert not c._device.calls, "bez czyszczenia harmonogramu"


def test_powrot_automatyki_od_razu_obejmuje_stery_stop():
    # Przed reczna sesja skrypt sam zatrzymal ladowanie (_last_sent_switch=False).
    # Bez zapomnienia tego STOP po wlaczeniu automatyki poszedlby dopiero
    # z cyklu ponowien, czyli po 2 minutach ladowania z magazynu.
    c = make_ctrl({ev.AUTOMATION_ENTITY: "on"})
    c._last_sent_switch = False
    set_env(c, pv=0.2, load=8.5, pcc=-8.3, soc=18.0)
    _reczna_sesja(c)
    c._on_automation_toggle(ev.AUTOMATION_ENTITY, "state", "off", "on", {})
    assert (str(ev.DP_SWITCH), False) in c._device.calls, \
        "SOC 18% i automatyka wraca -> STOP od razu"


def test_powrot_automatyki_od_razu_obejmuje_stery_start():
    # Lustro: skrypt pamieta swoj START sprzed recznej przerwy, a czlowiek
    # zatrzymal ladowanie w aplikacji. Nadwyzka jest - START ma pojsc od razu.
    c = make_ctrl({ev.AUTOMATION_ENTITY: "on"})
    c._last_sent_switch = True
    c._last_sent_current = 8
    set_env(c, pv=9.0, load=0.5, pcc=6.0, soc=100.0)
    c._device.status_response = {"dps": {
        "109": "pause", "150": 16, "102": live_raw(),
        "106": json.dumps({"cp": str(CP_PODLACZONE)})}}
    c._on_automation_toggle(ev.AUTOMATION_ENTITY, "state", "off", "on", {})
    assert (str(ev.DP_SWITCH), True) in c._device.calls, "START od razu"
    assert any(dp == str(ev.DP_CURRENT) for dp, _ in c._device.calls), \
        "prad ustawiony w aplikacji zostaje nadpisany wyliczonym"


def test_reczna_sesja_liczy_energie_od_zera():
    # 22.09 dashboard pokazywal "Energia sesja 53,25 kWh". Sesja zaczyna sie
    # tylko w _send_start(), wiec przy ladowaniu z reki licznik ciagnalby
    # energie poprzednich sesji.
    c = make_ctrl()
    c._current_session_kwh = 53.25
    c._last_charger_status = "PAUSE"
    c._last_update_mono = ev.time.monotonic() - 30.0
    c._update_energy_counters(charger("WORKING", power_w=7800))
    assert 0 < c._current_session_kwh < 0.1, \
        f"nowa sesja liczy od zera, jest {c._current_session_kwh:.3f} kWh"


def test_ogon_po_stopie_to_nie_nowa_sesja():
    # Po naszym STOPie wallbox potrafi ladowac jeszcze ~2 min (25.08). To ta
    # sama sesja - licznik nie moze sie wtedy wyzerowac.
    c = make_ctrl()
    c._current_session_kwh = 5.0
    c._session_start_time = None          # _apply_decision zamknal sesje STOPem
    c._last_charger_status = "WORKING"
    c._last_update_mono = ev.time.monotonic() - 30.0
    c._update_energy_counters(charger("WORKING", power_w=3800))
    assert c._current_session_kwh > 5.0, "to ciag dalszy, nie nowa sesja"


# ── Tryb zimowy po audycie 2026-10-22 ────────────────────────────────────────

def _iteracja(c, ch, hd):
    """Jedna iteracja petli bez odczytow z sieci - jak _main_loop."""
    mode, target = c._decide(hd, ch)
    c._apply_decision(mode, target, ch)
    c._update_diag(ch, mode)
    c._update_health(ch, mode)
    return mode, target


def _zima(states=None):
    s = {ev.WINTER_MODE_ENTITY: "on"}
    s.update(states or {})
    return make_ctrl(s)


def _w_nocy(fn):
    """Zegar modulu na czwartek 10.12.2026, 1:05 - srodek strefy nocnej."""
    def wrapper():
        stary = ev.datetime
        ev.datetime = _o_godzinie(1, dzien="2026-12-10")
        try:
            fn()
        finally:
            ev.datetime = stary
    wrapper.__name__ = fn.__name__
    return wrapper


def test_g12w_strefy_dni_robocze_weekendy_swieta():
    import datetime as _dt
    def t(s):
        return ev.g12w_cheap(_dt.datetime.strptime(s, "%Y-%m-%d %H:%M"))
    # Czwartek, sezon zimowy: 22-6 i 13-15
    assert t("2026-12-10 22:00") and t("2026-12-10 05:59")
    assert not t("2026-12-10 06:00") and not t("2026-12-10 21:59")
    assert t("2026-12-10 13:00") and t("2026-12-10 14:59")
    assert not t("2026-12-10 15:00") and not t("2026-12-10 12:59")
    # Sezon letni: okno dzienne 15-17, nie 13-15
    assert t("2027-05-12 15:30") and not t("2027-05-12 13:30")
    # Sezon wyznacza data, nie zmiana czasu: 25.10 to jeszcze czas letni, ale zima taryfowa
    assert t("2026-10-26 13:30"), "poniedzialek 26.10 - zima taryfowa"
    # Weekend cala doba
    assert t("2026-12-12 10:00") and t("2026-12-13 18:00")
    # Swieta stale i ruchome (Wielkanoc 2027 = 28.03)
    assert t("2026-11-11 10:00"), "11 listopada"
    assert t("2026-12-24 10:00"), "Wigilia - dzien wolny od 2025"
    assert t("2027-03-29 10:00"), "Poniedzialek Wielkanocny 2027"
    assert t("2027-05-27 10:00"), "Boze Cialo 2027"
    assert not t("2027-03-30 10:00"), "wtorek po Wielkanocy to zwykly dzien"


def test_wielkanoc_znane_daty():
    assert ev._easter(2026) == (4, 5)
    assert ev._easter(2027) == (3, 28)
    assert ev._easter(2028) == (4, 16)


def test_tryb_zimowy_laduje_w_sobote_w_dzien():
    stary = ev.datetime
    ev.datetime = _o_godzinie(12, dzien="2026-12-12")
    try:
        mode, target = _zima()._decide(ha_data(soc=20.0), charger("PAUSE"))
    finally:
        ev.datetime = stary
    assert (mode, target) == ("WINTER_NIGHT", ev.WINTER_MAX_CURRENT), f"{mode}/{target}"


def test_tryb_zimowy_nie_laduje_w_drogiej_strefie():
    stary = ev.datetime
    ev.datetime = _o_godzinie(10, dzien="2026-12-10")
    try:
        mode, _ = _zima()._decide(ha_data(soc=20.0), charger("PAUSE"))
    finally:
        ev.datetime = stary
    assert mode == "BATTERY_PRIORITY", mode


def test_tryb_zimowy_okno_dzienne_13_15():
    stary = ev.datetime
    ev.datetime = _o_godzinie(13, dzien="2026-12-10")
    try:
        mode, _ = _zima()._decide(ha_data(soc=20.0), charger("PAUSE"))
    finally:
        ev.datetime = stary
    assert mode == "WINTER_NIGHT", mode


@_w_nocy
def test_przylacze_dom_bierze_duzo_mniej_dla_auta():
    # Dom z magazynem laduja sie z sieci 5 kW: (10,5 - 5) kW / 690 W = 7,97 A
    mode, target = _zima()._decide(ha_data(surplus_w=-5000, soc=20.0), charger("PAUSE"))
    assert (mode, target) == ("WINTER_NIGHT", 7), f"{mode}/{target}"


@_w_nocy
def test_przylacze_najbardziej_obciazona_faza():
    # Moc lacznie miesci sie z zapasem, ale pompa na L1 bierze 9 A: 16-1-9 = 6 A
    hd = ha_data(surplus_w=-2000, soc=20.0)
    hd["house_phase_a"] = 9.0
    mode, target = _zima()._decide(hd, charger("PAUSE"))
    assert (mode, target) == ("WINTER_NIGHT", 6), f"{mode}/{target}"


@_w_nocy
def test_przylacze_pelne_najpierw_minimum_potem_stop_i_wznowienie():
    c = _zima()
    pelne = ha_data(surplus_w=-9500, soc=20.0)          # zostaje 1,4 A
    assert c._decide(pelne, charger("WORKING", power_w=4100)) == ("WINTER_NIGHT", ev.MIN_CURRENT_A)
    assert c._decide(pelne, charger("WORKING", power_w=4100)) == (ev.GRID_LIMIT_MODE, 0)
    # 7,25 A to za malo na wznowienie (minimum + 1,5 A zapasu)
    assert c._decide(ha_data(surplus_w=-5500, soc=20.0), charger("PAUSE"))[0] == ev.GRID_LIMIT_MODE
    mode, target = c._decide(ha_data(surplus_w=-4000, soc=20.0), charger("PAUSE"))
    assert (mode, target) == ("WINTER_NIGHT", 9), f"{mode}/{target}"


@_w_nocy
def test_przylacze_w_gore_z_potwierdzeniem_w_dol_od_razu():
    c = _zima()
    c._last_sent_current = 7
    luz = ha_data(surplus_w=-3000, soc=20.0)             # 10,9 A -> pulap 10
    assert c._decide(luz, charger("WORKING", power_w=4800))[1] == 7, "w gore nie od razu"
    assert c._decide(luz, charger("WORKING", power_w=4800))[1] == 10
    c._last_sent_current = 10
    ciasno = ha_data(surplus_w=-4800, soc=20.0)          # 8,3 A
    assert c._decide(ciasno, charger("WORKING", power_w=6900))[1] == 8, "w dol od razu"


@_w_nocy
def test_przylacze_bierze_gorsza_z_sredniej_i_biezacej_probki():
    hd = ha_data(surplus_w=-1000, soc=20.0)
    hd["available_now_kw"] = -5.0                        # wlasnie ruszyla pompa
    assert _zima()._decide(hd, charger("PAUSE"))[1] == 7


def test_przylacze_dotyczy_tez_trybu_awaryjnego():
    import datetime as _dt
    c = make_ctrl({ev.EMERGENCY_MODE_ENTITY: "on"})
    c._emergency_end_time = _dt.datetime.now() + _dt.timedelta(hours=2)
    mode, target = c._decide(ha_data(surplus_w=-6000, soc=80.0), charger("PAUSE"))
    assert (mode, target) == ("EMERGENCY", 6), f"{mode}/{target}"


@_w_nocy
def test_pelne_auto_w_nocy_bez_alarmu_i_bez_spamu():
    # AUDYT 2026-10-22: auto skonczylo ladowanie, wallbox w PAUSE, pomiar stoi.
    # Wczesniej: START co 2 min i push "ladowarka nie reaguje" na oba telefony.
    c = _zima()
    c._last_sent_switch, c._last_sent_current = True, 10
    for i in range(5):
        _iteracja(c, charger("WORKING", power_w=6900, current_a=10,
                             metrics_raw='{"p":%d}' % (690 + i)), ha_data(soc=20.0))
    stoi = '{"L1":[2300,0,0],"t":300}'
    for _ in range(240):                                  # 2 h po zakonczeniu
        mode, _ = _iteracja(c, charger("PAUSE", metrics_raw=stoi), ha_data(soc=20.0))
    assert mode == ev.CAR_FULL_MODE, mode
    assert not _pushes(c), f"falszywy alarm: {_pushes(c)}"
    starts = [x for x in c._device.switch_sends() if x[1] is True]
    assert len(starts) <= 1, f"za duzo START: {starts}"


@_w_nocy
def test_pelne_auto_konczy_sie_po_odpieciu_kabla():
    c = _zima()
    c._car_drew_power, c._car_full = True, True
    assert c._decide(ha_data(soc=20.0), charger("PAUSE"))[0] == ev.CAR_FULL_MODE
    assert c._decide(ha_data(soc=20.0), charger("IDLE", cp_volts=11.7))[0] == "IDLE"
    assert c._decide(ha_data(soc=20.0), charger("PAUSE"))[0] == "WINTER_NIGHT"


@_w_nocy
def test_pelne_auto_ponowna_proba_po_3h():
    c = _zima()
    c._car_drew_power, c._car_full = True, True
    for _ in range(ev.CAR_FULL_RECHECK_ITERS - 1):
        assert c._decide(ha_data(soc=20.0), charger("PAUSE"))[0] == ev.CAR_FULL_MODE
    assert c._decide(ha_data(soc=20.0), charger("PAUSE"))[0] == "WINTER_NIGHT"


@_w_nocy
def test_tryb_awaryjny_kasuje_wniosek_o_pelnym_aucie():
    c = _zima({ev.EMERGENCY_MODE_ENTITY: "on"})
    c._car_full = True
    c._on_emergency_toggle(ev.EMERGENCY_MODE_ENTITY, None, "off", "on", {})
    assert c._decide(ha_data(soc=80.0), charger("PAUSE"))[0] == "EMERGENCY"


@_w_nocy
def test_working_bez_poboru_po_cyklach_budzenia_to_pelne_auto():
    c = _zima()
    c._last_sent_switch, c._last_sent_current = True, 10
    c._car_drew_power = True
    for i in range(200):                                  # 100 min WORKING+0W
        mode, _ = _iteracja(c, charger("WORKING", power_w=0, current_a=10,
                                       metrics_raw='{"t":%d}' % (300 + i % 5)),
                            ha_data(soc=20.0))
        if mode == ev.CAR_FULL_MODE:
            break
    assert mode == ev.CAR_FULL_MODE, mode
    assert not _pushes(c), _pushes(c)


@_w_nocy
def test_auto_bez_poboru_od_podlaczenia_alarm_mowi_prawde():
    # Auto podlaczone pelne (albo z limitem) - wallbox tego nie odrozni od
    # zawieszenia, wiec alarm zostaje, ale bez bajki o nadwyzce PV.
    c = _zima()
    stoi = '{"L1":[2300,0,0],"t":300}'
    for _ in range(40):
        _iteracja(c, charger("PAUSE", metrics_raw=stoi), ha_data(soc=20.0))
    p = _pushes(c)
    assert p, "bez zadnego poboru w tym podlaczeniu alarm ma zostac"
    assert "Nadwyżka PV" not in p[0]["tresc"], p[0]["tresc"]
    assert "limit" in p[0]["tresc"], p[0]["tresc"]


# --- Start ladowania: auto nie moze wygladac jak dom (2026-11-06) ---
# Noce 4/5 i 5/6.11.2026: po START wallbox zgłasza 0 W jeszcze 60-90 s, a auto
# juz ciagnie prad. Liczby z logu: zapas 9,7 A przed startem, 5,4 A po starcie.

def _symuluj_start(c, iteracje=20, dom_kw=3.8, faza_a=5.3, auto_kw=3.3):
    """Noc z logu: auto rusza po 1 iteracji, moc w DP 102 pojawia sie po 4."""
    tryby = []
    start_it = None
    for i in range(iteracje):
        wyslano = any(x[1] is True for x in c._device.switch_sends())
        if wyslano and start_it is None:
            start_it = i
        wiek = None if start_it is None else i - start_it
        realnie = auto_kw if (wiek is not None and wiek >= 1) else 0.0
        zglaszane = auto_kw if (wiek is not None and wiek >= 4) else 0.0
        hd = ha_data(surplus_w=(zglaszane - dom_kw - realnie) * 1000, soc=20.0)
        hd["available_now_kw"] = hd["avg_available_kw"]
        hd["grid_power"] = -(dom_kw + realnie)
        hd["phase_now_a"] = faza_a + realnie * 1000 / 690
        hd["house_phase_a"] = hd["phase_now_a"] - zglaszane * 1000 / 690
        status = "WORKING" if wyslano else "PAUSE"
        tryby.append(_iteracja(c, charger(status, power_w=zglaszane * 1000,
                                          current_a=c._last_sent_current,
                                          cp_volts=CP_LADUJE if wyslano else CP_PODLACZONE),
                               hd))
    return tryby


@_w_nocy
def test_start_nie_zatrzymuje_sie_przez_wlasne_auto():
    c = _zima()
    tryby = _symuluj_start(c)
    stopy = [x for x in c._device.switch_sends() if x[1] is False]
    starty = [x for x in c._device.switch_sends() if x[1] is True]
    assert not stopy, f"STOP przez wlasne auto: {tryby}"
    assert len(starty) == 1, f"petla START: {starty}"


@_w_nocy
def test_start_nie_szarpie_pradem_w_czasie_rampy():
    c = _zima()
    _symuluj_start(c, iteracje=ev.START_SETTLE_ITERS)
    prady = _current_sends(c)
    assert len(prady) == 1, f"pik przy kazdej zmianie pradu: {prady}"


@_w_nocy
def test_start_prawdziwy_wzrost_poboru_schodzi_do_minimum():
    # Rampa nie wylacza ochrony: siec realnie ponad limitem = minimum od razu.
    c = _zima()
    c._last_sent_switch, c._last_sent_current = None, -1
    _iteracja(c, charger("PAUSE"), ha_data(surplus_w=-3000, soc=20.0))
    hd = ha_data(surplus_w=-11000, soc=20.0)
    hd["grid_power"] = -11.0
    mode, target = _iteracja(c, charger("WORKING", current_a=10), hd)
    assert (mode, target) == ("WINTER_NIGHT", ev.MIN_CURRENT_A), f"{mode}/{target}"


@_w_nocy
def test_start_przeciazona_faza_schodzi_do_minimum():
    c = _zima()
    _iteracja(c, charger("PAUSE"), ha_data(surplus_w=-3000, soc=20.0))
    hd = ha_data(surplus_w=-3000, soc=20.0)
    hd["phase_now_a"] = 15.5
    assert _iteracja(c, charger("WORKING", current_a=10), hd)[1] == ev.MIN_CURRENT_A


@_w_nocy
def test_po_rampie_ogranicznik_dziala_normalnie():
    c = _zima()
    _symuluj_start(c, iteracje=ev.START_SETTLE_ITERS + 2)
    pelne = ha_data(surplus_w=-9500, soc=20.0)
    assert c._decide(pelne, charger("WORKING", power_w=3300))[1] == ev.MIN_CURRENT_A
    assert c._decide(pelne, charger("WORKING", power_w=3300))[0] == ev.GRID_LIMIT_MODE


@_w_nocy
def test_rampa_nie_przechodzi_ze_startu_solarnego():
    # Stary START w trybie SOLAR nie moze zamrozic ogranicznika w nocy.
    c = _zima()
    assert c._grid_settle_left == 0
    c._send_start()
    assert c._grid_settle_left == 0, "bez zapasu z ogranicznika nie ma rampy"


# --- START bez cofniecia i ladowanie przy PAUSE (noc 4/5.11.2026) ---

@_w_nocy
def test_grid_limit_po_starcie_przy_pause_wysyla_stop():
    # 23:53:38 START, status zostal PAUSE, skrypt nie wyslal STOP i auto
    # ladowalo sie do 7:46, rano z magazynu.
    c = _zima()
    c._last_sent_switch, c._last_sent_current = True, 6
    pelne = ha_data(surplus_w=-9500, soc=20.0)
    for _ in range(ev.GRID_STOP_CONFIRM_ITERS + 1):
        mode, _t = _iteracja(c, charger("PAUSE", cp_volts=CP_LADUJE), pelne)
    assert mode == ev.GRID_LIMIT_MODE, mode
    stopy = [x for x in c._device.switch_sends() if x[1] is False]
    assert len(stopy) == 1, f"START trzeba cofnac raz: {c._device.switch_sends()}"


def test_stop_nie_jest_wysylany_gdy_nie_bylo_startu():
    c = make_ctrl()
    c._last_sent_switch = None
    c._apply_decision("IDLE", 0, charger("PAUSE"))
    c._apply_decision("IDLE", 0, charger("PAUSE"))
    assert not c._device.switch_sends(), c._device.switch_sends()


def test_stop_po_starcie_nie_idzie_do_pustego_gniazda():
    c = make_ctrl()
    c._last_sent_switch = True
    c._apply_decision("IDLE", 0, charger("PAUSE", cp_volts=CP_ODPIETE))
    assert not c._device.switch_sends(), c._device.switch_sends()


def _odczyt(c, status, cp, amps, watts):
    dp = {str(ev.DP_STATUS): status.lower(), str(ev.DP_CURRENT): 10,
          str(ev.DP_METRICS): live_raw(amps=amps, watts=watts),
          str(ev.DP_CHARGER_INFO): json.dumps({"cp": cp})}
    c._device.status_response = {"dps": dp}
    return c._get_charger_data()


def test_ladowanie_przy_pause_wykryte_po_potwierdzeniu():
    c = make_ctrl()
    for _ in range(ev.HIDDEN_CHARGE_ITERS - 1):
        d = _odczyt(c, "PAUSE", CP_LADUJE, 90, 21)
        assert d["status"] == "PAUSE", "pojedynczy odczyt to moze byc ogon po STOP"
        assert d["power_w"] == 0
    d = _odczyt(c, "PAUSE", CP_LADUJE, 90, 21)
    assert d["status"] == "WORKING", d["status"]
    assert d["power_w"] == 6300, d["power_w"]


def test_pause_bez_stanu_c_albo_bez_mocy_to_zwykla_pauza():
    c = make_ctrl()
    for _ in range(ev.HIDDEN_CHARGE_ITERS + 2):
        assert _odczyt(c, "PAUSE", CP_PODLACZONE, 90, 21)["status"] == "PAUSE"
    for _ in range(ev.HIDDEN_CHARGE_ITERS + 2):
        assert _odczyt(c, "PAUSE", CP_LADUJE, 0, 0)["status"] == "PAUSE"


def test_koniec_ukrytego_ladowania_kasuje_licznik():
    c = make_ctrl()
    for _ in range(ev.HIDDEN_CHARGE_ITERS):
        _odczyt(c, "PAUSE", CP_LADUJE, 90, 21)
    assert _odczyt(c, "PAUSE", CP_LADUJE, 0, 0)["status"] == "PAUSE"
    assert _odczyt(c, "PAUSE", CP_LADUJE, 90, 21)["status"] == "PAUSE"


def test_pulap_zimowy_zostaje_10a():
    # Decyzja z 6.11.2026: rezerwa na mrozniejsze noce.
    assert ev.WINTER_MAX_CURRENT == 10


# --- Obserwacja weekendu 7-9.11.2026 ---

@_w_nocy
def test_start_samoczynny_po_wlozeniu_kabla_ma_rampe():
    # 7.11 11:49 i 8.11 13:17: wallbox zaczyna sam, bez naszego START. Zapas
    # spadal do 1,2 i 2,2 A, bo auto znow wygladalo jak dom.
    c = _zima()
    c._apply_decision("IDLE", 0, charger("SLEEP", cp_volts=CP_ODPIETE))
    zanim = ha_data(surplus_w=-3800, soc=20.0)
    assert _iteracja(c, charger("WORKING", cp_volts=CP_LADUJE), zanim)[1] == 9
    pelne = ha_data(surplus_w=-9500, soc=20.0)            # auto widziane jako dom
    pelne["grid_power"] = -9.5
    for _ in range(ev.START_SETTLE_ITERS - 1):
        mode, target = _iteracja(c, charger("WORKING", current_a=9, cp_volts=CP_LADUJE), pelne)
        assert (mode, target) == ("WINTER_NIGHT", 9), f"{mode}/{target}"
    assert not c._device.switch_sends(), c._device.switch_sends()


@_w_nocy
def test_start_samoczynny_kasuje_stan_grid_limit():
    c = _zima()
    c._grid_limited = True
    c._apply_decision(ev.GRID_LIMIT_MODE, 0, charger("PAUSE"))
    assert _iteracja(c, charger("WORKING", cp_volts=CP_LADUJE),
                     ha_data(surplus_w=-3800, soc=20.0))[0] == "WINTER_NIGHT"
    assert c._grid_limited is False


@_w_nocy
def test_trwajaca_sesja_nie_dostaje_rampy():
    c = _zima()
    c._apply_decision("WINTER_NIGHT", 10, charger("WORKING", power_w=6200))
    c._last_sent_current = 10
    c._decide(ha_data(surplus_w=-4800, soc=20.0), charger("WORKING", power_w=6200))
    assert c._grid_settle_left == 0


def test_sesja_samoczynna_stop_od_razu():
    # 7.11 13:03 i 8.11 13:26: skrypt pamietal STOP sprzed sesji, wiec pierwszy
    # STOP szedl sciezka ponowien po 90 s, z falszywym "STOP bez efektu".
    c = make_ctrl()
    c._apply_decision("IDLE", 0, charger("PAUSE"))
    assert c._last_sent_switch is False
    c._apply_decision("WINTER_NIGHT", 10, charger("WORKING", power_w=3300))
    c._apply_decision(ev.GRID_LIMIT_MODE, 0, charger("WORKING", power_w=3300))
    assert [x[1] for x in c._device.switch_sends()] == [False], c._device.switch_sends()


def test_stop_wyslany_nie_jest_powtarzany_od_razu():
    # Nasz STOP i trwajaca sesja, bez zbocza statusu: dalej sciezka ponowien.
    c = make_ctrl()
    c._apply_decision("WINTER_NIGHT", 10, charger("WORKING", power_w=3300))
    c._apply_decision("IDLE", 0, charger("WORKING", power_w=3300))
    c._apply_decision("IDLE", 0, charger("WORKING", power_w=3300))
    assert len(c._device.switch_sends()) == 1, c._device.switch_sends()


@_w_nocy
def test_pelne_auto_jedna_proba_i_jeden_start():
    # 7-9.11: CAR_FULL co 3 h, po 2 komendy START, cala noc, przy CP 8,5 V.
    c = _zima()
    c._car_drew_power, c._car_full = True, True
    stoi = '{"L1":[2300,0,0],"t":300}'
    for _ in range(ev.CAR_FULL_RECHECK_ITERS * 8):           # 24 h
        mode, _t = _iteracja(c, charger("IDLEINS", metrics_raw=stoi, cp_volts=8.5),
                             ha_data(soc=20.0))
    assert mode == ev.CAR_FULL_MODE, mode
    starty = [x for x in c._device.switch_sends() if x[1] is True]
    assert len(starty) == 1, f"ma byc jedna proba: {starty}"
    assert not _pushes(c), _pushes(c)


@_w_nocy
def test_pelne_auto_odpiecie_przywraca_ponowna_probe():
    c = _zima()
    c._car_drew_power, c._car_full, c._car_full_rechecks = True, True, 1
    c._decide(ha_data(soc=20.0), charger("IDLE", cp_volts=CP_ODPIETE))
    assert c._car_full_rechecks == 0


@_w_nocy
def test_tryb_awaryjny_przywraca_ponowna_probe():
    c = _zima({ev.EMERGENCY_MODE_ENTITY: "on"})
    c._car_full, c._car_full_rechecks = True, 1
    c._on_emergency_toggle(ev.EMERGENCY_MODE_ENTITY, None, "off", "on", {})
    assert c._car_full_rechecks == 0


@_w_nocy
def test_auto_znow_pobiera_przywraca_ponowna_probe():
    c = _zima()
    c._car_drew_power, c._car_full, c._car_full_rechecks = True, True, 1
    c._decide(ha_data(soc=20.0), charger("WORKING", power_w=3000))
    assert c._car_full is False and c._car_full_rechecks == 0


# ── Audyt 2026-12-01: EPS, eksport faz, fail-safe, OFFLINE, DST, archiwum ────

@_w_nocy
def test_eps_zatrzymuje_ladowanie_przy_braku_sieci():
    # Praca wyspowa (EPS) musi zatrzymac ladowanie w WINTER_NIGHT, EMERGENCY i SOLAR,
    # inaczej 7-9 kW na auto przeciazy falownik 8 kW lub wydrenuje magazyn 15 kWh.
    import datetime as _dt
    for flaga in (
        {ev.SENSOR_INVERTER_STATUS: ev.EPS_INVERTER_STATUS},
        {ev.GRID_OUTAGE_ENTITY: "on"},
    ):
        s = {ev.WINTER_MODE_ENTITY: "on", ev.EMERGENCY_MODE_ENTITY: "on"}
        s.update(flaga)
        c = make_ctrl(s)
        c._emergency_end_time = _dt.datetime.now() + _dt.timedelta(hours=2)
        mode, target = _iteracja(c, charger("WORKING", power_w=6900),
                                 ha_data(surplus_w=5000, soc=98.0, price=-0.5))
        assert (mode, target) == (ev.EPS_MODE, 0), f"oczekiwano EPS_BACKUP, jest {mode}/{target}"
        assert (str(ev.DP_SWITCH), False) in c._device.calls, "EPS ma wyslac STOP"
        assert not _pushes(c), "EPS nie ma generowac alarmu o awarii wallboxa"

    # Reczne sterowanie nadal ma pierwszenstwo przed EPS.
    c_man = make_ctrl({ev.AUTOMATION_ENTITY: "off",
                       ev.SENSOR_INVERTER_STATUS: ev.EPS_INVERTER_STATUS})
    assert c_man._decide(ha_data(soc=90.0), charger("WORKING", power_w=6900)) == (ev.MANUAL_MODE, 0)


@_w_nocy
def test_eksport_na_fazie_nie_blokuje_ogranicznika():
    # Sloneczny weekend G12W / ujemna cena: 7 kW eksportu PV (~10 A na faze).
    # Prady PCC z Sofara sa bez znaku, ale podpisana moc fazy (> 0 = eksport)
    # mowi, ze import wynosi 0 A -> pelne 10 A zamiast falszywego GRID_LIMIT.
    c = _zima()
    set_env(c, pv=7.5, load=0.5, pcc=7.0, soc=100.0)
    for ent in ev.SENSOR_PCC_CURRENTS:
        c.states[ent] = "10.2"
    for ent in ev.SENSOR_PCC_PHASE_POWERS:
        c.states[ent] = "2330"
        c.states[(ent, "unit_of_measurement")] = "W"
    hd = c._get_ha_data(charger("PAUSE"))
    assert hd["phase_now_a"] == 0.0, f"eksport na wszystkich fazach to 0 A importu: {hd['phase_now_a']}"
    mode, target = c._decide(hd, charger("PAUSE"))
    assert (mode, target) == ("WINTER_NIGHT", ev.WINTER_MAX_CURRENT), f"{mode}/{target}"


@_w_nocy
def test_import_na_jednej_fazie_przy_eksporcie_na_innych_dalej_chroni():
    # Mieszany bilans: L1/L3 eksportuja, ale L2 bierze 12 A z sieci (pompa ciepla).
    # Ogranicznik nadal musi pilnowac L2: 16 - 1 - 12 = 3 A < 6 A -> minimum/STOP.
    c = _zima()
    set_env(c, pv=3.0, load=3.5, pcc=-0.5, soc=50.0)
    c.states[ev.SENSOR_PCC_CURRENTS[0]] = "5.0"
    c.states[ev.SENSOR_PCC_CURRENTS[1]] = "12.0"
    c.states[ev.SENSOR_PCC_CURRENTS[2]] = "5.0"
    c.states[ev.SENSOR_PCC_PHASE_POWERS[0]] = "1150"
    c.states[ev.SENSOR_PCC_PHASE_POWERS[1]] = "-2760"
    c.states[ev.SENSOR_PCC_PHASE_POWERS[2]] = "1150"
    for ent in ev.SENSOR_PCC_PHASE_POWERS:
        c.states[(ent, "unit_of_measurement")] = "W"
    hd = c._get_ha_data(charger("PAUSE"))
    assert hd["phase_now_a"] == 12.0
    assert hd["house_phase_a"] == 12.0
    for _ in range(ev.GRID_STOP_CONFIRM_ITERS):
        mode, target = c._decide(hd, charger("PAUSE"))
    assert (mode, target) == (ev.GRID_LIMIT_MODE, 0), f"{mode}/{target}"


@_w_nocy
def test_brak_danych_solarmana_ogranicza_prad_do_minimum():
    # Gdy Solarman padnie (unavailable), skrypt nie moze zakladac 0 W domu
    # i puszczac pelnych 10-13 A na slepo - ma zejsc bezpiecznie do MIN_CURRENT_A.
    c = _zima({
        ev.SENSOR_SOC: "unavailable",
        ev.SENSOR_PV_POWER: "unavailable",
        ev.SENSOR_LOAD_POWER: "unavailable",
        ev.SENSOR_GRID_POWER: "unavailable",
    })
    hd = c._get_ha_data(charger("WORKING", power_w=6900))
    assert hd["grid_data_valid"] is False
    mode, target = c._decide(hd, charger("WORKING", power_w=6900))
    assert (mode, target) == ("WINTER_NIGHT", ev.MIN_CURRENT_A), f"{mode}/{target}"


@_w_nocy
def test_przeciazenie_w_rampie_mimo_minimum_wstrzymuje_ladowanie():
    # Podczas 4-minutowej rampy po START przeciazenie schodzi najpierw do 6 A,
    # ale jesli mimo 6 A import nadal przekracza limit, ma przerwac rampe i dac STOP.
    c = _zima()
    _iteracja(c, charger("PAUSE"), ha_data(surplus_w=-3000, soc=20.0))
    hd = ha_data(surplus_w=-12000, soc=20.0)
    hd["grid_power"] = -12.5
    m1, t1 = _iteracja(c, charger("WORKING", current_a=10), hd)
    assert (m1, t1) == ("WINTER_NIGHT", ev.MIN_CURRENT_A), f"iter 1 -> 6A, jest {m1}/{t1}"
    m2, t2 = _iteracja(c, charger("WORKING", current_a=6), hd)
    assert (m2, t2) == (ev.GRID_LIMIT_MODE, 0), f"iter 2 -> GRID_LIMIT, jest {m2}/{t2}"
    assert c._grid_settle_left == 0
    assert (str(ev.DP_SWITCH), False) in c._device.calls


def test_ujemne_ceny_wylaczone_przelacznikiem():
    # Po przejsciu na G12W przelacznik input_boolean.ev_ujemne_ceny = off blokuje
    # NEGATIVE_PRICE nawet gdy integracja Pstryk nadal raportuje ujemna cene.
    c = make_ctrl({ev.NEGATIVE_PRICE_ENTITY: "off"})
    mode, target = c._decide(ha_data(surplus_w=0, soc=50.0, price=-0.30), charger("PAUSE"))
    assert mode == "BATTERY_PRIORITY", f"ujemna cena wylaczona -> BATTERY_PRIORITY, jest {mode}"
    c.states[ev.NEGATIVE_PRICE_ENTITY] = "on"
    mode2, target2 = c._decide(ha_data(surplus_w=0, soc=50.0, price=-0.30), charger("PAUSE"))
    assert mode2 == "NEGATIVE_PRICE" and target2 == ev.NEGATIVE_PRICE_CURRENT_A


@_w_nocy
def test_offline_nie_psuje_maszyny_stanow():
    # Chwilowy drop Wi-Fi (OFFLINE) podczas ladowania nie moze kasowac
    # _last_charger_status, _last_sent_switch, _last_nonzero_power_w,
    # _working_zero_power_streak ani uruchamiac falszywej rampy po powrocie.
    c = _zima()
    c._last_charger_status = "WORKING"
    c._last_sent_switch = True
    c._last_sent_current = 10
    c._last_nonzero_power_w = 6200.0
    c._working_zero_power_streak = 5
    c._unresponsive_cmds = 2
    off = charger("offline", power_w=0, online=False, cp_volts=None)
    c._update_energy_counters(off)
    m, t = _iteracja(c, off, ha_data(surplus_w=-2000, soc=30.0))
    assert (m, t) == ("OFFLINE", 0)
    assert c._last_charger_status == "WORKING"
    assert c._last_sent_switch is True
    assert c._last_nonzero_power_w == 6200.0
    assert c._working_zero_power_streak == 5
    assert c._unresponsive_cmds == 2
    assert not c._device.calls
    # Powrot Wi-Fi w trakcie tej samej sesji: bez falszywej rampy "bez START-u".
    m2, _t2 = _iteracja(c, charger("WORKING", power_w=6200, current_a=10),
                        ha_data(surplus_w=-2000, soc=30.0))
    assert m2 == "WINTER_NIGHT"
    assert c._grid_settle_left == 0, "powrot po OFFLINE nie moze uruchamiac rampy"


def test_energia_odporna_na_skok_czasu_dst():
    # Zmiana czasu zima->lato (+1 h w datetime.now) przy realnym dt=30 s na monotonic()
    # nie moze doliczyc godziny widmowej energii (~6,9 kWh).
    c = make_ctrl()
    orig_mono = ev.time.monotonic
    t_mono = [1000.0]
    ev.time.monotonic = lambda: t_mono[0]
    try:
        c._update_energy_counters(charger("WORKING", power_w=6900))
        # Realnie minelo 30 s, nawet gdyby zegar scienny przeskoczyl o +1 h.
        t_mono[0] += 30.0
        c._update_energy_counters(charger("WORKING", power_w=6900))
        expected = 6900.0 * (30.0 / 3600.0) / 1000.0
        assert abs(c._current_session_kwh - expected) < 1e-6, c._current_session_kwh

        # Skok monotonic() ponad MAX_ENERGY_DT_S (np. zawieszenie kontenera) jest przycinany.
        prev = c._current_session_kwh
        t_mono[0] += 3600.0
        c._update_energy_counters(charger("WORKING", power_w=6900))
        max_step = 6900.0 * (ev.MAX_ENERGY_DT_S / 3600.0) / 1000.0
        assert abs((c._current_session_kwh - prev) - max_step) < 1e-6
    finally:
        ev.time.monotonic = orig_mono


def test_archiwum_miesieczne_fallback_gdy_snapshot_ma_same_none():
    # _read_um_snapshot() przy unavailable HA zwraca slownik {k: None}, ktory
    # w Pythonie ma bool == True. _archive_month musi wtedy siegnac po last_period
    # i ograniczyc samowystarczalnosc do 0..100% (zima import > zuzycie domu).
    c = make_ctrl({
        (ev.SENSOR_UM_PRODUKCJA, "last_period"): "120.5",
        (ev.SENSOR_UM_ZUZYCIE, "last_period"):   "400.0",
        (ev.SENSOR_UM_IMPORT, "last_period"):    "480.0",   # import > zuzycie (ladowanie magazynu)
        (ev.SENSOR_UM_EKSPORT, "last_period"):   "10.0",
    })
    c._um_snapshot = {"produkcja": None, "zuzycie": None, "import": None, "eksport": None}
    c._archive_month("2026-11", 85.25)
    hist = c._load_persistent_raw("ev_history", [])
    assert len(hist) == 1
    rec = hist[0]
    assert rec["ym"] == "2026-11"
    assert rec["ev_kwh"] == 85.25
    assert rec["produkcja_kwh"] == 120.5
    assert rec["zuzycie_kwh"] == 400.0
    assert rec["import_kwh"] == 480.0
    assert rec["samowystarczalnosc"] == 0.0, f"ujemna samowystarczalnosc ma byc 0.0: {rec}"


def test_historia_odtwarza_sie_po_restarcie_ha_core():
    # Gdy HA Core zrestartuje sie bez AppDaemon, sensor.ev_historia_miesieczna
    # znika (get_state -> None). _ensure_history_published ma go odtworzyc.
    posted = []
    orig_post = ev.requests.post
    orig_tok = os.environ.get("SUPERVISOR_TOKEN")
    ev.requests.post = lambda url, **kw: (posted.append((url, kw)),
                                          types.SimpleNamespace(status_code=201, text=""))[1]
    os.environ["SUPERVISOR_TOKEN"] = "tok"
    try:
        c = make_ctrl()
        c._ensure_history_published()
        assert len(posted) == 1 and ev.HISTORY_SENSOR in posted[0][0]
        # Gdy sensor juz istnieje, nie powiela POST-ow.
        c.states[ev.HISTORY_SENSOR] = "85.25"
        c._ensure_history_published()
        assert len(posted) == 1
    finally:
        ev.requests.post = orig_post
        if orig_tok is None:
            os.environ.pop("SUPERVISOR_TOKEN", None)
        else:
            os.environ["SUPERVISOR_TOKEN"] = orig_tok


def test_tryb_awaryjny_przezywa_restart_appdaemona():
    # Termin konca trybu awaryjnego zapisuje sie w ev_charger_data.json, wiec
    # restart AppDaemona (deploy.sh) nie kasuje aktywnej sesji awaryjnej.
    c = make_ctrl({ev.EMERGENCY_MODE_ENTITY: "on", ev.EMERGENCY_HOURS_ENTITY: "2.0"})
    c._on_emergency_toggle(ev.EMERGENCY_MODE_ENTITY, "state", "off", "on", {})
    assert c._emergency_end_time is not None
    # Chwilowe unavailable nie moze wyzerowac terminu.
    c._on_emergency_toggle(ev.EMERGENCY_MODE_ENTITY, "state", "on", "unavailable", {})
    assert c._emergency_end_time is not None
    # Nowa instancja po restarcie odtwarza termin z pliku.
    c2 = make_ctrl({ev.EMERGENCY_MODE_ENTITY: "on"})
    assert c2._emergency_end_time is not None
    assert c2._is_emergency_active() is True
    # Wylaczenie czysci wpis.
    c2._on_emergency_toggle(ev.EMERGENCY_MODE_ENTITY, "state", "on", "off", {})
    c3 = make_ctrl({ev.EMERGENCY_MODE_ENTITY: "on"})
    assert c3._emergency_end_time is None


def test_helpery_ha_deduplikuja_niezmienione_wartosci():
    c = make_ctrl()
    ch = charger("SLEEP", power_w=0)
    hd = ha_data(surplus_w=0, soc=50.0)
    c._update_ha_helpers(ch, hd, "IDLE", 0)
    assert len(c.service_calls) == 3, "pierwszy zapis wysyla wszystkie 3 helpery"
    c._update_ha_helpers(ch, hd, "IDLE", 0)
    assert len(c.service_calls) == 3, "identyczny stan nie robi zbednych wywolan HA"
    c._update_ha_helpers(ch, ha_data(surplus_w=500, soc=50.0), "IDLE", 0)
    assert len(c.service_calls) == 4, "zmienilo sie tylko ev_data (surplus_w)"


def test_szambo_historia_podsumowanie():
    # Test skryptu homeassistant/szambo_historia.py (parsowanie CSV z BOM,
    # sredniki, przecinki dziesietne, cykle, sumy roczne, inwestycje).
    ha_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "homeassistant")
    if ha_dir not in sys.path:
        sys.path.insert(0, ha_dir)
    import io
    import szambo_historia as sh

    csv_path = os.path.join(TMP, "szambo_test.csv")
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        f.write(
            "zapisano;zdarzenie;czas_zdarzenia;pct;cm_do_pelna;poprzednie_oproznienie;"
            "dni_od_oproznienia;koszt_zl;m3;firma;zrodlo;uwagi\n"
            "2026-01-01 10:00;oproznienie;2026-01-01 10:00;98;2;;;320;10;;aquilo;pierwszy\n"
            "2026-01-21 10:00;oproznienie;2026-01-21 10:00;99;1;2026-01-01 10:00;20;350,5;10;;aquilo;drugi\n"
            "2026-01-25 10:00;inwestycja;2026-01-25 10:00;;;;;499;;;;czujnik\n"
        )
    orig_plik, orig_stdout = sh.PLIK, sys.stdout
    buf = io.StringIO()
    sh.PLIK = csv_path
    sys.stdout = buf
    try:
        sh.main()
    finally:
        sh.PLIK = orig_plik
        sys.stdout = orig_stdout
    out = json.loads(buf.getvalue())
    assert out["liczba_wywozow"] == 2
    assert out["ostatni_wywoz"] == "21.01.2026"
    assert out["sredni_cykl_dni"] == 20.0
    assert out["cena_ostatnia_zl"] == 350.5
    assert out["koszt_wywozow_razem_zl"] == 670.5
    assert out["koszt_jednorazowy_razem_zl"] == 499.0
    assert out["m3_na_dobe"] == 0.5


def _reset_test_files():
    for p in (DATA_PATH, DATA_PATH + ".tmp", DATA_PATH + ".corrupt"):
        if os.path.exists(p):
            os.remove(p)


def main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    failed = 0
    for t in tests:
        _reset_test_files()
        try:
            t()
            print(f"PASS  {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL  {t.__name__}: {e}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"ERROR {t.__name__}: {type(e).__name__}: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} testow OK")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
