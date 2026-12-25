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
