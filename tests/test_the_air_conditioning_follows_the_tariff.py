"""Fork: air conditioning through Sensibo (web/sensibo.py) — readings, control, heating by the
tariff, and its estimated share on the home meter. No network: the API is scripted."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("fastapi", reason="web needs fastapi (absent in the minimal CI test env)")
import db as D
import db_reader
import home_meter as HM
import sensibo as SB

PRG = ZoneInfo("Europe/Prague")
POD = {"id": "abc", "room": {"name": "Obývák"}, "connectionStatus": {"isAlive": True},
       "acState": {"on": True, "mode": "heat", "targetTemperature": 22, "temperatureUnit": "C",
                   "fanLevel": "auto", "swing": "stopped"},
       "measurements": {"temperature": 21.4, "humidity": 41},
       "remoteCapabilities": {"modes": {"heat": {"fanLevels": ["low", "auto"],
                                                  "temperatures": {"C": {"values": [16, 17, 18, 22, 30]}}},
                                         "cool": {}}}}


@pytest.fixture
def home(tmp_path, monkeypatch):
    D.Database(str(tmp_path / "s.db"))
    monkeypatch.setattr(db_reader, "DB_PATH", str(tmp_path / "s.db"))
    monkeypatch.setattr(db_reader, "log_command", lambda *a, **k: None)
    db_reader.set_setting("sensibo_enabled", "1")
    db_reader.set_secret("sensibo_api_key", "k")
    sent = []

    def call(method, path, body=None, params=None):
        if method == "GET":
            return [POD]
        sent.append((path, body))
        st = body["acState"]
        POD["acState"] = {**POD["acState"], **st}
        return {"acState": st}
    monkeypatch.setattr(SB, "_call", call)
    POD["acState"].update(on=True, mode="heat", targetTemperature=22)
    return sent


def test_a_unit_as_mate_reads_it():
    p = SB.parse_pod(POD)
    assert (p["room"], p["on"], p["mode"], p["target_c"], p["temp_c"], p["humidity"]) == ("Obývák", True, "heat", 22, 21.4, 41)
    assert p["modes"] == ["heat", "cool"] and p["fans"] == ["low", "auto"] and 30 in p["temps"]


def test_a_change_sends_the_whole_state_back(home):
    SB.poll_once()
    SB.set_state("abc", targetTemperature=21)
    path, body = home[-1]
    assert path == "/pods/abc/acStates"
    assert body["acState"] == {"on": True, "mode": "heat", "targetTemperature": 21, "temperatureUnit": "C",
                               "fanLevel": "auto", "swing": "stopped"}


def test_heating_follows_the_tariff_and_comes_back(home):
    HM.store_hdo([{"day": "2026-12-25", "intervals": [["11:10", "17:40"], ["18:40", "21:40"]]}])
    db_reader.set_setting("sensibo_tariff", '{"abc": {"action": "setback", "setback": 3}}')
    ps = SB.poll_once()
    assert SB.tariff_tick(datetime(2026, 12, 25, 12, 0, tzinfo=PRG), ps) == []          # low tariff
    assert SB.tariff_tick(datetime(2026, 12, 25, 17, 40, tzinfo=PRG), ps) == ["Obývák: setback"]
    assert home[-1][1]["acState"]["targetTemperature"] == 19
    ps = SB.poll_once()
    assert SB.tariff_tick(datetime(2026, 12, 25, 18, 0, tzinfo=PRG), ps) == []          # once
    assert SB.tariff_tick(datetime(2026, 12, 25, 18, 41, tzinfo=PRG), SB.poll_once()) == ["Obývák: restored"]
    assert home[-1][1]["acState"]["targetTemperature"] == 22


def test_a_unit_changed_by_hand_is_left_alone(home):
    HM.store_hdo([{"day": "2026-12-25", "intervals": [["11:10", "17:40"], ["18:40", "21:40"]]}])
    db_reader.set_setting("sensibo_tariff", '{"abc": {"action": "off"}}')
    SB.tariff_tick(datetime(2026, 12, 25, 17, 45, tzinfo=PRG), SB.poll_once())
    assert POD["acState"]["on"] is False
    SB.set_state("abc", on=True, targetTemperature=25)            # the owner turns it back on himself
    n = len(home)
    assert SB.tariff_tick(datetime(2026, 12, 25, 18, 45, tzinfo=PRG), SB.poll_once()) == \
        ["Obývák: changed by hand, left alone"]
    assert len(home) == n


def test_the_acs_share_is_what_the_house_drew_above_its_usual():
    t0 = datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)
    meter = {t0 + timedelta(minutes=15 * i): (0.8 if i < 10 else 2.8) for i in range(20)}   # kW
    on = {t: (1 if t >= t0 + timedelta(minutes=150) else 0) for t in meter}
    base = HM.ac_baseline(meter, {}, on)
    assert base == pytest.approx(0.2)
    assert HM.ac_share(0.7, 1, base) == pytest.approx(0.5)
    assert HM.ac_share(0.7, 0, base) == 0.0


def test_home_control_asks_first_then_does(home, monkeypatch):
    import mcp_server
    SB.poll_once()

    class _DB:
        get_setting = staticmethod(lambda k, d="": "1" if k == "mcp_commands_enabled" else d)
    env = {"db_reader": _DB()}
    first = mcp_server.tool_home_control({"device": "obývák", "action": "temperature", "value": 23}, env)
    assert first["needs_confirmation"] and not home
    done = mcp_server.tool_home_control({"device": "obývák", "action": "temperature", "value": 23,
                                         "confirmation_code": first["confirmation_code"]}, env)
    assert done["sent"] and home[-1][1]["acState"]["targetTemperature"] == 23


def test_every_language_has_the_ac_texts():
    import json, pathlib
    keys = ["ac_title", "ac_hint", "ac_estimate", "ac_rule_off", "ac_rule_setback", "ac_mode_heat", "ac_key_help"]
    for p in (pathlib.Path(__file__).parent.parent / "web" / "locales").glob("*.json"):
        tr = json.loads(p.read_text(encoding="utf-8"))["translations"]
        assert not [k for k in keys if not tr.get(k)], p.name


# ── the learned model and the calibration tests ───────────────────────────────────────────────

import ac_model as M


def test_the_regression_finds_a_units_power():
    import random
    rnd = random.Random(1)
    rows = []
    t0 = datetime(2026, 12, 1, tzinfo=PRG)
    for i in range(96 * 7):
        t = t0 + timedelta(minutes=15 * i)
        on = 1.0 if rnd.random() < 0.5 else 0.0
        hdd = 10.0 + rnd.random() * 5
        y = 0.1 + 0.01 * hdd + 0.5 * on + rnd.gauss(0, 0.02)      # 0.5 kWh / ¼ h = 2 kW
        rows.append((M.features(t, hdd, {"a": on}, ["a"]), y))
    beta, r2 = M.fit(rows)
    assert beta[-1] * 4 == pytest.approx(2.0, abs=0.05) and r2 > 0.9


def test_a_calibration_test_runs_restores_and_measures(home, monkeypatch):
    HM.store_hdo([{"day": "2026-12-26", "intervals": [["00:00", "02:00"], ["03:00", "10:10"], ["11:10", "17:40"]]}])
    db_reader.set_setting("ac_calibration_enabled", "1")
    now = datetime(2026, 12, 26, 11, 50, tzinfo=PRG).astimezone(timezone.utc)
    assert M.calibration_tick(now, SB.poll_once()) == ["Obývák: test started"]
    assert POD["acState"]["on"] is False
    c = M.calibrations()[0]
    assert c["q_before"] == "2026-12-26T10:30:00Z" and c["q_off"] == "2026-12-26T11:00:00Z"
    assert M.calibration_tick(now + timedelta(minutes=5), SB.poll_once()) == []          # still in its quarter
    assert M.calibration_tick(now + timedelta(minutes=26), SB.poll_once()) == ["Obývák: test over, switching back on"]
    assert POD["acState"]["on"] is True and POD["acState"]["targetTemperature"] == 22
    assert M.calibration_tick(now + timedelta(minutes=28), SB.poll_once()) == ["Obývák: back on"]
    # The meter arrives later: 3.0 kW in the quarter before, 1.2 kW with the unit off.
    HM.store_profile([("2026-12-26T10:30:00Z", 3.0), ("2026-12-26T11:00:00Z", 1.2)])
    assert M.calibration_tick(now + timedelta(hours=9), SB.poll_once()) == ["Obývák: measured 1.80 kW"]
    assert M.calibration_tick(now + timedelta(days=1), SB.poll_once()) == []              # once a day: done today


def _measured(before, off, kwh=(None, None), status="waiting_data"):
    db = M._rw()
    db.execute("INSERT INTO ac_calibration (pod_id, room, off_at, q_before, q_off, before_kwh, off_kwh, delta_kw, status) "
               "VALUES ('abc', 'Obývák', '2026-12-28T09:00:00Z', ?, ?, ?, ?, ?, ?)",
               (before, off, *kwh, 0.0 if status == "done" else None, status))
    db.commit()
    db.close()


def test_hours_the_portal_has_not_published_are_not_zero_consumption(home):
    """25-29/12/2026: the portal sent 0 kW for them, and every test came out at 0.00 kW."""
    _measured("2026-12-28T08:45:00Z", "2026-12-28T09:15:00Z")
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    HM.store_profile([("2026-12-28T05:00:00Z", 0.0), ("2026-12-28T06:00:00Z", 2.3),
                      ("2026-12-28T08:45:00Z", 0.0), ("2026-12-28T09:15:00Z", 0.0)])
    assert M.calibration_tick(now, []) == []                      # even before they are dropped
    assert HM.drop_unpublished() == 3 and HM.last_stored_ts() == "2026-12-28T06:00:00Z"      # and the one before it began
    assert M.calibration_tick(now, []) == [] and M.calibrations()[0]["status"] == "waiting_data"
    HM.store_profile([("2026-12-28T08:45:00Z", 0.91), ("2026-12-28T09:15:00Z", 0.22)])
    assert HM.drop_unpublished() == 0
    assert M.calibration_tick(now, []) == ["Obývák: measured 0.69 kW"]


def test_a_test_measured_on_those_zeros_is_measured_again(home):
    _measured("2026-12-28T08:45:00Z", "2026-12-28T09:15:00Z", (0.0, 0.0), "done")
    HM.store_profile([("2026-12-28T08:45:00Z", 0.91), ("2026-12-28T09:15:00Z", 0.22)])
    assert M.calibration_tick(datetime(2027, 1, 5, tzinfo=timezone.utc), []) == ["Obývák: measured 0.69 kW"]


def test_a_meter_of_zeros_only_ends_the_test_instead_of_measuring_it_forever(home):
    _measured("2026-12-28T08:45:00Z", "2026-12-28T09:15:00Z", (0.0, 0.0), "done")
    HM.store_profile([("2026-12-28T08:45:00Z", 0.0), ("2026-12-28T09:15:00Z", 0.0)])
    assert HM.drop_unpublished() == 0
    assert M.calibration_tick(datetime(2027, 1, 5, tzinfo=timezone.utc), []) == []
    assert M.calibrations()[0]["status"] == "void"


def test_a_test_while_the_car_charged_is_not_counted(home, monkeypatch):
    _measured("2026-12-28T08:45:00Z", "2026-12-28T09:15:00Z")
    HM.store_profile([("2026-12-28T08:45:00Z", 3.9), ("2026-12-28T09:15:00Z", 0.4)])
    monkeypatch.setattr(HM, "car_profile", lambda a, b: {datetime(2026, 12, 28, 8, 45, tzinfo=timezone.utc): 0.5})
    M.calibration_tick(datetime(2026, 12, 28, 20, 0, tzinfo=timezone.utc), [])
    assert M.calibrations()[0]["status"] == "void"


def _samples(rows):
    db = SB._rw()
    db.executemany("INSERT INTO sensibo_samples (ts, pod_id, room, ac_on, mode, target_c, temp_c) "
                   "VALUES (?, 'abc', 'Obývák', ?, 'heat', ?, ?)", rows)
    db.commit()
    db.close()


def test_the_estimate_follows_the_room_the_set_temperature_and_the_cold(home, monkeypatch):
    """29/12/2026: every bar of the day was as high as the next, whatever the unit had to do."""
    t0 = datetime(2026, 12, 28, 6, 0, tzinfo=timezone.utc)
    slots = [t0 + timedelta(minutes=15 * i) for i in range(4)]
    room = [18.0, 21.0, 22.0, 22.0]                       # far from the 22 °C set, near, there, there
    _samples([(HM._iso(s + timedelta(minutes=m)), 1, 22, r) for s, r in zip(slots, room) for m in (1, 7)])
    outside = {t0 + timedelta(hours=h): 5.0 for h in range(-2, 4)}
    monkeypatch.setattr(M, "_hourly_outside", lambda a, b: outside)
    db_reader.set_setting("ac_model", '{"r2": 0.5, "gap_gain": 0.2, "ref": {"abc": {"gap": 1.0, "lift": 17.0}}, '
                                      '"pods": {"abc": {"reg_kw": 1.0}}}')
    est = M.estimate_slots(t0, t0 + timedelta(hours=1), {s: 4.0 for s in slots}, {})
    assert [round(est[s] * 4, 2) for s in slots] == [1.6, 1.0, 0.8, 0.8]
    outside.update({k: -3.4 for k in outside})            # colder: half as far again to lift the heat
    est = M.estimate_slots(t0, t0 + timedelta(hours=1), {s: 4.0 for s in slots}, {})
    assert est[slots[1]] * 4 == pytest.approx(25.4 / 17.0)
    est = M.estimate_slots(t0, t0 + timedelta(hours=1), {s: 0.4 for s in slots}, {})
    assert est[slots[0]] * 4 == pytest.approx(0.4)        # never more than the house drew


def test_cooling_counts_the_distances_the_other_way():
    assert M.distances({"mode": "cool", "target": 23, "room": 26}, 33) == (3, 10)
    assert M.distances({"mode": "heat", "target": 23, "room": 21}, None) == (2, None)
    assert M.distances({"mode": "fan", "target": 23, "room": 26}, 33) == (None, None)
    assert M.load(None, None, {"gap": 1, "lift": 10}, 0.2) == 1.0 and M.load(9, 40, {"gap": 1, "lift": 10}, 0.5) == 2.0
    assert M.load(3, 10, None, 0.2) == 1.0                # nothing known about its usual yet


def test_a_test_under_load_is_brought_to_the_usual_power(home, monkeypatch):
    qb = datetime(2026, 12, 28, 8, 45, tzinfo=timezone.utc)
    monkeypatch.setattr(M, "_hourly_outside", lambda a, b: {qb.replace(minute=0): 5.0})
    _samples([(HM._iso(qb + timedelta(minutes=m)), 1, 22, 17.0) for m in (1, 7)])
    _measured("2026-12-28T08:45:00Z", "2026-12-28T09:15:00Z")
    HM.store_profile([("2026-12-28T08:45:00Z", 2.0), ("2026-12-28T09:15:00Z", 0.2)])
    db_reader.set_setting("ac_model", '{"gap_gain": 0.2, "ref": {"abc": {"gap": 0.0, "lift": 17.0}}}')
    assert M.calibration_tick(datetime(2026, 12, 28, 20, 0, tzinfo=timezone.utc), []) == ["Obývák: measured 1.80 kW"]
    c = M.calibrations()[0]
    assert (c["gap_c"], c["lift_c"]) == (5.0, 17.0) and M.model()["pods"]["abc"]["cal_kw"] == 0.9


def test_the_fit_finds_how_much_the_gap_matters(home, monkeypatch):
    import random
    rnd = random.Random(2)
    ref, data = {"abc": {"gap": 1.0, "lift": 17.0}}, []
    for i in range(96 * 6):
        on, gap = float(rnd.random() < 0.6), rnd.uniform(-1, 3)
        y = 0.1 + 0.25 * on * M.load(gap, 17.0, ref["abc"], 0.4) + rnd.gauss(0, 0.01)
        data.append((datetime(2026, 12, 1, tzinfo=PRG) + timedelta(minutes=15 * i), 13.0, {"abc": (on, gap, 17.0)}, y))
    monkeypatch.setattr(M, "dataset", lambda: (data, ["abc"], ref))
    out = M.refit()
    assert out["gap_gain"] == 0.4 and out["pods"]["abc"]["reg_kw"] == pytest.approx(1.0, abs=0.05)


def test_three_tests_take_over_from_the_regression(home):
    db = M._rw()
    for kw in (1.6, 1.8, 2.0):
        db.execute("INSERT INTO ac_calibration (pod_id, room, status, delta_kw) VALUES ('abc', 'Obývák', 'done', ?)", (kw,))
    db.commit()
    db.close()
    db_reader.set_setting("ac_model", '{"r2": 0.4, "pods": {"abc": {"reg_kw": 1.0}}}')
    p = M.model()["pods"]["abc"]
    assert (p["kw"], p["source"], p["cal_n"]) == (1.8, "calibration", 3)


def test_the_climate_page_draws_the_history(home, monkeypatch):
    pytest.importorskip("httpx")
    from starlette.testclient import TestClient
    import main
    db_reader.set_setting("setup_complete", "1")
    t0 = datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc)
    for i in range(60):
        POD["measurements"] = {"temperature": 20 + i * 0.05, "humidity": 50 + (i % 5)}
        POD["acState"]["on"] = i % 20 < 12
        SB.poll_once(t0 + timedelta(minutes=2 * i))
    h = SB.history(t0, t0 + timedelta(hours=3))["abc"]
    assert h["room"] == "Obývák" and len(h["points"]) == 60
    week = SB.history(t0, t0 + timedelta(hours=3), 30)["abc"]["points"]
    assert len(week) == 4 and 0 < week[0]["on"] < 1          # two hours in half-hour buckets
    c = TestClient(main.app)
    for view in ("day", "week", "month"):
        r = c.get(f"/climate?view={view}&d=2026-12-25")
        assert r.status_code == 200 and "Obývák" in r.text and "<polyline" in r.text, view
    assert "sensibo-status" not in c.get("/meter").text          # the card moved to its own page


def test_a_unit_that_did_not_come_back_is_switched_on_again(home, monkeypatch):
    HM.store_hdo([{"day": "2026-12-26", "intervals": [["11:10", "17:40"]]}])
    db_reader.set_setting("ac_calibration_enabled", "1")
    now = datetime(2026, 12, 26, 11, 50, tzinfo=PRG).astimezone(timezone.utc)
    M.calibration_tick(now, SB.poll_once())
    real = SB.set_state
    monkeypatch.setattr(SB, "set_state", lambda pod, **ch: None)      # the command is lost
    M.calibration_tick(now + timedelta(minutes=26), SB.poll_once())
    assert POD["acState"]["on"] is False and M.calibrations()[0]["status"] == "restoring"
    monkeypatch.setattr(SB, "set_state", real)
    assert M.calibration_tick(now + timedelta(minutes=28), SB.poll_once()) == ["Obývák: test over, switching back on"]
    assert POD["acState"]["on"] is True
    assert M.calibration_tick(now + timedelta(minutes=30), SB.poll_once()) == ["Obývák: back on"]


# ── schedules ─────────────────────────────────────────────────────────────────────────────────

import climate_plan as CP
from datetime import date


def test_czech_holidays_with_easter():
    h = CP.cz_holidays(2026)
    assert CP.easter(2026) == date(2026, 4, 5)
    assert h[date(2026, 4, 3)] == "Velký pátek" and h[date(2026, 4, 6)] == "Velikonoční pondělí"
    assert date(2026, 12, 24) in h and date(2026, 11, 17) in h and len(h) == 13


PLAN = {"units": {"abc": {"enabled": True, "programs": {
    "workday": [{"time": "06:00", "action": "on", "mode": "heat", "temp": 22},
                {"time": "22:00", "action": "set", "mode": "heat", "temp": 18}],
    "weekend": [{"time": "08:00", "action": "on", "mode": "heat", "temp": 22, "warm": True}],
    "holiday": "weekend"}}},
    "vacations": [{"from": "2027-01-10", "to": "2027-01-12", "pods": "*", "action": "off"}],
    "exceptions": [{"date": "2026-12-30", "pods": ["abc"], "events": [{"time": "10:00", "action": "off"}]}]}


def test_which_events_a_day_has():
    assert CP.day_events(date(2026, 12, 29), "abc", PLAN)[0] == "workday"
    assert CP.day_events(date(2026, 12, 26), "abc", PLAN)[0] == "holiday"        # Saturday and 2nd Christmas day
    assert CP.day_events(date(2027, 1, 1), "abc", PLAN)[1][0]["time"] == "08:00"  # New Year: like the weekend
    assert CP.day_events(date(2026, 12, 30), "abc", PLAN) == ("exception", [{"time": "10:00", "action": "off"}])
    assert CP.day_events(date(2027, 1, 10), "abc", PLAN)[1][0]["action"] == "off"   # first day of being away
    assert CP.day_events(date(2027, 1, 11), "abc", PLAN) == ("vacation", [])


def test_warm_by_then_starts_early_by_the_learned_rate():
    assert CP.lead_minutes({"temp": 22}, 19.0, 2.0) == 90
    assert CP.lead_minutes({"temp": 22}, 21.8, 2.0) == 15
    now = datetime(2026, 12, 27, 6, 35, tzinfo=PRG)                              # Sunday
    due = CP.due_events(now, "abc", PLAN, lambda ev: 90)
    assert [e["time"] for e in due] == ["08:00"]


def test_only_the_latest_event_is_sent_and_a_hand_change_stays(home, monkeypatch):
    CP.save(PLAN)
    monkeypatch.setattr(CP, "warm_rate", lambda pod, **k: 2.0)
    ps = SB.poll_once()
    done = CP.tick(datetime(2026, 12, 29, 22, 5, tzinfo=PRG), ps)               # 06:00 is too old, 22:00 is due
    assert done == ["Obývák: 22:00 set 18 °C"] and POD["acState"]["targetTemperature"] == 18
    SB.set_state("abc", targetTemperature=21)                                    # by hand
    assert CP.tick(datetime(2026, 12, 29, 22, 15, tzinfo=PRG), SB.poll_once()) == []
    assert POD["acState"]["targetTemperature"] == 21


def test_a_scheduled_start_in_the_high_tariff_waits_for_the_low(home, monkeypatch):
    CP.save(PLAN)
    db_reader.set_setting("sensibo_tariff_saved", '{"abc": {"before": {"on": true, "targetTemperature": 20}, "left": {"on": false}}}')
    POD["acState"]["on"] = False
    n = len(home)
    out = CP.tick(datetime(2026, 12, 29, 6, 1, tzinfo=PRG), SB.poll_once())
    assert out == ["Obývák: 06:00 on (after the high tariff)"] and len(home) == n
    import json as _j
    assert _j.loads(db_reader.get_setting("sensibo_tariff_saved"))["abc"]["before"] == {"on": True, "targetTemperature": 22}


def test_the_car_coming_home_switches_a_unit_on():
    assert CP.approaching(12.0, 9.5, 60, 10)
    assert not CP.approaching(9.0, 9.5, 60, 10)          # driving away
    assert not CP.approaching(12.0, 9.5, 0, 10)          # parked
    assert not CP.approaching(30.0, 25.0, 80, 10)        # too far yet


def test_the_plans_are_saved_cleaned(home):
    pytest.importorskip("httpx")
    from starlette.testclient import TestClient
    import json as _j
    import main
    db_reader.set_setting("setup_complete", "1")
    SB.poll_once()
    bad = {"units": {"abc": {"enabled": True, "programs": {"workday": [{"time": "25:99"}, {"time": "07:00", "action": "x", "temp": "21"}]}}},
           "vacations": [{"from": "2027-01-10", "to": "2027-01-05"}], "exceptions": [{"date": "nope"}]}
    c = TestClient(main.app)
    assert c.post("/api/climate/plans", data={"plans_json": _j.dumps(bad)}).status_code == 200
    p = CP.plans()
    assert p["units"]["abc"]["programs"]["workday"] == [{"time": "07:00", "action": "on", "mode": "heat", "temp": 21, "warm": False}]
    assert p["vacations"][0]["to"] == "2027-01-10" and p["exceptions"] == []
    r = c.get("/climate")
    assert r.status_code == 200 and "plan-editor" in r.text


def test_a_colder_day_warms_slower_so_it_starts_earlier():
    samples = [(3.0, 10.0), (2.8, 9.0), (2.0, 4.0), (1.8, 3.0), (1.2, -2.0), (1.0, -3.0)]
    cold, mild = CP.fit_rate(samples, -5.0), CP.fit_rate(samples, 8.0)
    assert cold < mild
    assert CP.lead_minutes({"temp": 22}, 19.0, cold) > CP.lead_minutes({"temp": 22}, 19.0, mild)
    assert CP.fit_rate(samples[:2], -5.0) == CP.DEFAULT_RATE            # too few


def _run(start, minutes, on, temp, target=22, per_h=0.0):
    return [{"t": start + timedelta(minutes=m), "on": float(on), "mode": "heat", "target_c": target if on else None,
             "temp_c": temp + per_h * m / 60} for m in range(0, minutes, 2)]


def test_only_a_real_warm_up_teaches_how_fast_a_room_warms():
    t0 = datetime(2026, 12, 28, 6, 0, tzinfo=timezone.utc)
    h = timedelta(hours=1)
    held = _run(t0, 600, True, 19.5, per_h=0.05)                             # ten hours 2.5 °C below, held
    assert CP.warm_ups(held) == []
    after_rest = _run(t0, 60, False, 19.0) + _run(t0 + h, 180, True, 19.0, per_h=1.5)
    assert [(t, round(r, 2)) for t, r in CP.warm_ups(after_rest)] == [(t0 + h, 1.5)]
    raised = _run(t0, 60, True, 20.0, target=20) + _run(t0 + h, 120, True, 20.0, per_h=1.2)
    assert [round(r, 2) for _, r in CP.warm_ups(raised)] == [1.2]
    a_test = _run(t0, 60, True, 19.5) + _run(t0 + h, 16, False, 19.4) + _run(t0 + h + timedelta(minutes=16), 60, True, 19.4, per_h=0.8)
    assert CP.warm_ups(a_test) == []                                        # a quarter hour off is not a rest


def test_a_warm_up_ends_at_the_set_temperature_and_at_a_gap_in_the_readings():
    t0 = datetime(2026, 12, 28, 6, 0, tzinfo=timezone.utc)
    h = timedelta(hours=1)
    there = _run(t0, 60, False, 21.0) + _run(t0 + h, 32, True, 21.0, per_h=2.0) + _run(t0 + h + timedelta(minutes=32), 300, True, 22.0)
    assert [round(r, 1) for _, r in CP.warm_ups(there)] == [2.0]            # not the hours it then held it
    cut = _run(t0, 60, False, 18.0) + _run(t0 + h, 40, True, 18.0, per_h=1.0) + _run(t0 + 6 * h, 60, True, 21.0)
    assert [round(r, 1) for _, r in CP.warm_ups(cut)] == [1.0]


def test_the_warm_ups_are_read_from_the_stored_readings(home, monkeypatch):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    monkeypatch.setattr(M, "_hourly_outside", lambda a, b: {})
    for k in (30, 20, 10):
        t = now - timedelta(hours=k)
        _samples([(HM._iso(p["t"]), int(p["on"]), p["target_c"], p["temp_c"])
                  for p in _run(t, 60, False, 19.0) + _run(t + timedelta(hours=1), 60, True, 19.0, per_h=1.0)])
    assert CP.warm_rate("abc") == pytest.approx(1.0, abs=0.05) and len(CP.warm_samples("abc")) == 3


def test_the_page_shows_a_unit_known_only_from_a_test(home):
    """25/12/2026: a unit with one calibration test and no regression yet made /climate a 500."""
    pytest.importorskip("httpx")
    from starlette.testclient import TestClient
    import main
    db_reader.set_setting("setup_complete", "1")
    SB.poll_once()
    db = M._rw()
    db.execute("INSERT INTO ac_calibration (pod_id, room, status, delta_kw, off_at) VALUES ('abc', 'Obývák', 'done', 1.5, '2026-12-25T13:21:00Z')")
    db.commit()
    db.close()
    r = TestClient(main.app).get("/climate")
    assert r.status_code == 200 and "1,50 kW" in r.text or "1.50 kW" in r.text


def test_the_car_rule_works_without_a_plan_of_times(home, monkeypatch):
    CP.save({"units": {"abc": {"enabled": False, "programs": {}, "car": {"enabled": True, "km": 20, "mode": "heat", "temp": 22}}}})
    pdb = D.Database(db_reader.DB_PATH)
    pdb._conn.execute("INSERT INTO vehicles (id, vin, car_type) VALUES (1, 'V', 'B10')")
    pdb._conn.execute("INSERT INTO charges (id, vehicle_id, started_at, ended_at, location_type, latitude, longitude) "
                      "VALUES (1, 1, '2026-12-20T18:00:00+00:00', '2026-12-20T20:00:00+00:00', 'HOME', 50.3, 15.9)")
    pdb._conn.commit()
    POD["acState"]["on"] = False
    pos = iter([{"latitude": 50.5, "longitude": 15.9, "speed_kmh": 70}, {"latitude": 50.45, "longitude": 15.9, "speed_kmh": 70}])
    monkeypatch.setattr(db_reader, "get_latest_status", lambda: next(pos))
    assert CP.tick(datetime(2026, 12, 29, 17, 0, tzinfo=PRG), SB.poll_once()) == []          # first look: 22 km
    out = CP.tick(datetime(2026, 12, 29, 17, 2, tzinfo=PRG), SB.poll_once())               # 16.7 km and closer
    assert out and out[0].startswith("Obývák: on, the car is") and POD["acState"]["on"] is True


def test_a_temperature_is_picked_in_one_tap_and_the_control_comes_first(home, monkeypatch):
    from fastapi.testclient import TestClient
    import main

    async def no_wait(*a, **k):
        return None
    monkeypatch.setattr(main.asyncio, "sleep", no_wait)
    db_reader.set_setting("setup_complete", "1")
    SB.poll_once()
    c = TestClient(main.app)
    h = {"HX-Request": "true"}
    r = c.post("/api/sensibo/set?pod=abc&do=temp", data={"c": "18"}, headers=h)
    assert r.status_code == 200 and len(home) == 1
    assert home[-1][1]["acState"]["targetTemperature"] == 18
    assert "data-cur='18'" in r.text and "data-c='30'" in r.text
    for bad in ("40", "", "x"):            # not a temperature this unit takes: nothing is sent
        assert c.post("/api/sensibo/set?pod=abc&do=temp", data={"c": bad}, headers=h).status_code == 400
    assert len(home) == 1
    page = c.get("/climate").text
    assert page.count('id="sensibo-status"') == 1
    assert page.index('id="sensibo-status"') < page.index("climate?view=") < page.index('id="plan-editor"')
