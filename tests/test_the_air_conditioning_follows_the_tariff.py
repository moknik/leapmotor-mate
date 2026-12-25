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
