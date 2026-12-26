"""Fork: charging for the departure, warming from the grid (web/departure.py) and the morning
briefing (web/briefing.py)."""
import json
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("fastapi", reason="web needs fastapi (absent in the minimal CI test env)")
import briefing as BR
import db as D
import db_reader
import departure as DP
import home_meter as HM

PRG = ZoneInfo("Europe/Prague")
at = lambda d, h, m=0: datetime(2026, 12, d, h, m, tzinfo=PRG)  # noqa: E731


def test_the_next_departure_knows_weekends_and_holidays():
    s = {"workday": "07:00", "weekend": "", "holiday": "weekend"}
    assert DP.next_departure(at(28, 20), s) == at(29, 7)                 # Monday evening → Tuesday
    assert DP.next_departure(at(31, 20), s) == datetime(2027, 1, 4, 7, tzinfo=PRG)   # New Year + weekend skipped


def test_the_charge_goes_into_the_latest_low_tariff():
    wins = [(at(28, 18, 41), at(28, 21, 39)), (at(28, 22, 21), at(29, 6, 29))]
    plan = DP.plan_charge(at(28, 18), at(29, 7), 3.0, wins)
    assert plan == [(at(29, 3, 29), at(29, 6, 29))]
    plan = DP.plan_charge(at(28, 18), at(29, 7), 12.0, wins)            # more than the low tariff gives
    assert sum((b - a for a, b in plan), timedelta()) == timedelta(hours=12)
    assert (at(29, 6, 29), at(29, 7)) in plan                            # the high-tariff half hour before leaving


def test_charging_stops_at_the_target():
    plan = {"intervals": [(at(29, 3), at(29, 6))], "soc": 79.0, "target": 80}
    assert DP.should_charge(at(29, 4), plan)
    assert not DP.should_charge(at(29, 4), dict(plan, soc=80.0))
    assert not DP.should_charge(at(29, 2), plan)


@pytest.fixture
def home(tmp_path, monkeypatch):
    pdb = D.Database(str(tmp_path / "d.db"))
    monkeypatch.setattr(db_reader, "DB_PATH", str(tmp_path / "d.db"))
    pdb._conn.execute("INSERT INTO vehicles (id, vin, car_type) VALUES (1, 'V', 'B10')")
    pdb._conn.execute("INSERT INTO charges (id, vehicle_id, started_at, ended_at, location_type, latitude, longitude) "
                      "VALUES (1, 1, '2026-12-20T18:00:00+00:00', '2026-12-20T20:00:00+00:00', 'HOME', 50.3, 15.9)")
    pdb._conn.commit()
    monkeypatch.setattr(db_reader, "log_command", lambda *a, **k: None)
    return pdb


def test_warming_from_the_grid_before_a_cold_departure(home, monkeypatch):
    import command_client
    db_reader.set_setting("departure", json.dumps({"enabled": True, "workday": "07:00",
                                                    "precondition": {"enabled": True, "minutes": 20, "below_c": 8, "temp": 22,
                                                                     "seats": True, "steering": True}}))
    status = {"latitude": 50.3, "longitude": 15.9, "cable_connected": True, "outside_temp": -3.0, "soc": 80}
    monkeypatch.setattr(db_reader, "get_latest_status", lambda: status)
    sent = []
    monkeypatch.setattr(command_client, "prepare_car_now", lambda b: (sent.append(b) or (True, "")))
    assert DP.precondition_tick(at(29, 6, 30)) is None                 # too early
    assert DP.precondition_tick(at(29, 6, 41)) == "warming heat"
    assert sent[0]["air_condition"]["mode"] == "hot" and sent[0]["seat_setting"]["driver"] != "0"
    assert "steeringWheelHeatCtrl" in sent[0]
    assert DP.precondition_tick(at(29, 6, 45)) is None                 # once per departure
    status["outside_temp"] = 12.0
    assert DP.precondition_tick(at(30, 6, 45)) == "12 °C outside: no warming needed"


def test_the_briefing_tells_the_morning(home, monkeypatch):
    monkeypatch.setattr(db_reader, "get_latest_status",
                        lambda: {"soc": 80.4, "range_km": 231, "cable_connected": True, "outside_temp": 2.0})
    txt = BR.compose(at(29, 6, 30))
    assert "🚗 Auto: 80 %, dojezd 231 km, na kabelu" in txt and "Venku 2 °C" in txt
    s = {"enabled": True, "time": "06:30", "days": "workdays"}
    assert BR.due(at(29, 6, 31), s, "")
    assert not BR.due(at(29, 6, 31), s, "2026-12-29")                  # sent already
    assert not BR.due(at(26, 6, 31), s, "")                            # Saturday (and a holiday)


def test_the_cards_and_the_mcp_tool(home):
    pytest.importorskip("httpx")
    from starlette.testclient import TestClient
    import main
    import mcp_server
    db_reader.set_setting("setup_complete", "1")
    db_reader.set_setting("addon_briefing", "1")
    db_reader.set_setting("addon_smart_charging", "1")
    c = TestClient(main.app)
    assert "brief-preview" in c.get("/api/briefing/card").text
    assert c.get("/api/briefing/preview").status_code == 200
    r = c.post("/api/departure/settings", data={"dep_enabled": "1", "dep_target": "85", "dep_workday": "07:15",
                                               "dep_weekend": "99:00", "dep_holiday_like": "1", "pre_enabled": "1"})
    s = DP.settings()
    assert r.status_code == 200 and s["target_soc"] == 85 and s["workday"] == "07:15" and s["weekend"] == ""
    assert "briefing" in {t["name"] for t in mcp_server.tools_list()}


def test_the_overview_has_the_briefing_card(home, monkeypatch):
    pytest.importorskip("httpx")
    from starlette.testclient import TestClient
    import main
    db_reader.set_setting("setup_complete", "1")
    db_reader.set_setting("addon_briefing", "1")
    db_reader.set_setting("addon_smart_charging", "1")
    c = TestClient(main.app)
    assert "api/briefing/card" in c.get("/").text
    monkeypatch.setattr(db_reader, "get_latest_status", lambda: {"soc": 80.0, "range_km": 230, "cable_connected": True, "outside_temp": 3.0})
    r = c.get("/api/briefing/card")
    assert r.status_code == 200 and "80 %" in r.text


ONCE = {"enabled": True, "workday": "", "weekend": "", "once": {"at": "2026-12-27T09:30", "target": 100, "warm": True}}


def test_a_one_off_departure_with_its_own_target():
    s = {**DP.DEFAULT, **ONCE}
    assert DP.next_departure(at(25, 20), s) == at(27, 9, 30)
    assert DP.target_for(at(27, 9, 30), at(25, 20), s) == 100
    assert DP.next_departure(at(27, 10), s) is None                   # gone after it


def test_the_cars_limit_goes_up_for_the_departure_and_back_after(home, monkeypatch):
    import command_client
    db_reader.set_setting("departure", json.dumps(ONCE))
    monkeypatch.setattr(db_reader, "get_latest_status", lambda: {"soc": 86.0})
    limit = {"v": 90}
    monkeypatch.setattr(command_client, "get_charge_plan", lambda: {"charge_limit_percent": limit["v"]})
    monkeypatch.setattr(command_client, "set_charge_limit", lambda p: (limit.update(v=p) or (True, "")))
    assert DP.limit_tick(at(25, 20)) is None                          # more than 26 h ahead: not yet
    assert DP.limit_tick(at(26, 8)) == "limit 90 → 100 %" and limit["v"] == 100
    assert DP.limit_tick(at(26, 9)) is None
    assert DP.limit_tick(at(27, 10, 5)) == "limit back to 90 %" and limit["v"] == 90


def test_a_one_off_departure_is_warmed_whatever_the_weather(home, monkeypatch):
    import command_client
    db_reader.set_setting("departure", json.dumps(ONCE))
    monkeypatch.setattr(db_reader, "get_latest_status",
                        lambda: {"latitude": 50.3, "longitude": 15.9, "cable_connected": True, "outside_temp": 14.0})
    sent = []
    monkeypatch.setattr(command_client, "prepare_car_now", lambda b: (sent.append(b) or (True, "")))
    assert DP.precondition_tick(at(27, 9, 12)) == "warming heat"
    assert sent and sent[0]["air_condition"]["mode"] == "hot" and "steeringWheelHeatCtrl" in sent[0]


def test_several_one_off_departures_take_the_nearest():
    s = {**DP.DEFAULT, "enabled": True,
         "once": [{"at": "2026-12-31T14:00", "target": 90, "warm": False}, {"at": "2026-12-27T09:30", "target": 100, "warm": True}]}
    assert DP.next_departure(at(25, 20), s) == at(27, 9, 30)
    assert DP.target_for(at(27, 9, 30), at(25, 20), s) == 100
    assert DP.next_departure(at(27, 10), s) == at(31, 14)
    assert DP.target_for(at(31, 14), at(27, 10), s) == 90
    assert DP.onces({"once": {"at": "2026-12-27T09:30"}}) == [{"at": "2026-12-27T09:30"}]     # the old single form


def test_the_form_keeps_several_and_drops_past_ones(home):
    pytest.importorskip("httpx")
    from starlette.testclient import TestClient
    import main
    db_reader.set_setting("setup_complete", "1")
    db_reader.set_setting("addon_briefing", "1")
    db_reader.set_setting("addon_smart_charging", "1")
    c = TestClient(main.app)
    r = c.post("/api/departure/settings", data={"dep_enabled": "1", "dep_target": "80",
                                               "once_at": ["2099-01-02T08:00", "2000-01-01T08:00", "2099-01-01T07:00", ""],
                                               "once_target": ["100", "90", "85", "100"], "once_warm": ["0", "2"]})
    assert r.status_code == 200
    assert DP.settings()["once"] == [{"at": "2099-01-01T07:00", "target": 85, "warm": True},
                                     {"at": "2099-01-02T08:00", "target": 100, "warm": True}]


def test_the_owners_own_charging_start(home, monkeypatch):
    """A start given by hand: charged from then to the departure, and the charger is not stopped at
    100 % — the car ends the charge itself and the warming still comes from the grid."""
    s = {"workday": "", "weekend": "", "holiday": "weekend", "target_soc": 80,
         "once": [{"at": "2026-12-27T09:30", "target": 100, "warm": True, "start": "04:00"}]}
    assert DP.start_for(at(27, 9, 30), at(26, 18), s) == at(27, 4)
    s["once"][0]["start"] = "22:00"                                      # after 9:30: the evening before
    assert DP.start_for(at(27, 9, 30), at(26, 18), s) == at(26, 22)
    s["once"][0]["start"] = "04:00"
    db_reader.set_setting("departure", json.dumps(dict(s, enabled=True)))
    soc = {"soc": 86.0}
    monkeypatch.setattr(db_reader, "get_latest_status", lambda: soc)
    assert DP.current_plan(at(26, 18))["intervals"] == [(at(27, 4), at(27, 9, 30))]
    on = lambda *a: DP.should_charge(at(*a), DP.current_plan(at(*a)))  # noqa: E731
    assert not on(27, 3, 59) and on(27, 4) and on(27, 8)
    soc["soc"] = 100.0
    assert on(27, 9, 15) and not on(27, 9, 30)
    s["once"][0]["target"] = 90                                          # below 100 the target still stops it
    db_reader.set_setting("departure", json.dumps(dict(s, enabled=True)))
    assert not on(27, 8)


def test_the_form_keeps_the_charging_start(home):
    from fastapi.testclient import TestClient
    import main as WM
    db_reader.set_setting("setup_complete", "1")
    c = TestClient(WM.app)
    c.post("/api/departure/settings", data={"dep_enabled": "1", "once_at": ["2099-01-01T09:30", "2099-01-02T09:30"],
                                            "once_target": ["100", "100"], "once_start": ["04:00", "x"]})
    assert [o.get("start") for o in DP.settings()["once"]] == ["04:00", None]


@pytest.mark.parametrize("real_kw", [3.0, 2.4, 1.8])
def test_a_night_of_charging_is_one_start_per_window(home, monkeypatch, real_kw):
    """The plan is worked out again every minute; the running charge must not be cut by it."""
    import ev_charger
    import nt_charging as NT
    wins = [(at(28, 22, 40), at(29, 2)), (at(29, 3), at(29, 7, 30))]
    db_reader.set_setting("departure", json.dumps({"enabled": True, "target_soc": 80, "workday": "07:00"}))
    car = {"soc": 62.0, "on": False, "starts": 0}
    monkeypatch.setattr(db_reader, "get_latest_status", lambda: {"soc": round(car["soc"], 1)})
    monkeypatch.setattr(db_reader, "get_vehicle", lambda *a: ({"battery_kwh": 65.0}, None))
    monkeypatch.setattr(DP, "pack_kw_recent", lambda: 2.4)
    monkeypatch.setattr(HM, "hdo_days", lambda *a: {"x": 1})
    monkeypatch.setattr(NT, "windows", lambda *a: wins)
    monkeypatch.setattr(NT, "car_limit_reached", lambda *a: None)
    monkeypatch.setattr(ev_charger, "start_and_wake", lambda *a: car.update(on=True, starts=car["starts"] + 1))
    monkeypatch.setattr(ev_charger, "stop", lambda: car.update(on=False))
    now, first = at(28, 19), None
    while now < at(29, 7):
        monkeypatch.setitem(ev_charger._last, "parsed", {"state": 300 if car["on"] else 204})
        NT.tick_charger(now)
        first = first or (now if car["on"] else None)
        car["soc"] += real_kw / 60 / 65 * 100 if car["on"] else -0.0005      # idle, it loses a little
        now += timedelta(minutes=1)
    assert first > at(28, 23) and car["starts"] <= 2                         # late, once per low-tariff window
    assert car["soc"] >= (79.5 if real_kw >= 2.4 else 75)


def test_the_limit_goes_back_to_the_everyday_target(home, monkeypatch):
    import command_client
    db_reader.set_setting("departure", json.dumps(dict(ONCE, target_soc=80, workday="07:00")))
    db_reader.set_setting("departure_limit_raised", json.dumps({"before": 90, "until": at(27, 10).isoformat()}))
    sent = []
    monkeypatch.setattr(command_client, "set_charge_limit", lambda p: (sent.append(p) or (True, "")))
    assert DP.limit_tick(at(27, 10, 1)) == "limit back to 80 %" and sent == [80]


WEEK = {"enabled": True, "target_soc": 80, "workday": "07:00", "pause_until": "2027-01-04",
        "weekly": [{"day": 0, "at": "07:00", "target": 90, "warm": False},
                   {"day": 1, "at": "04:50", "target": 100, "warm": True}]}
jan = lambda d, h, m=0: datetime(2027, 1, d, h, m, tzinfo=PRG)  # noqa: E731


def test_a_weekday_has_its_own_departure_and_holidays_have_none():
    s = json.loads(json.dumps(dict(DP.DEFAULT, **WEEK)))
    assert DP.next_departure(at(28, 20), s) is None                      # on holiday, the 5th over a week away
    assert DP.next_departure(jan(3, 20), s) == jan(5, 4, 50)             # Monday is still off
    assert DP.target_for(jan(5, 4, 50), jan(4, 20), s) == 100 and DP.entry_for(jan(5, 4, 50), jan(4, 20), s)["warm"]
    assert DP.next_departure(jan(5, 5), s) == jan(6, 7)                  # Wednesday: the plain workday
    assert DP.target_for(jan(6, 7), jan(5, 5), s) == 80
    assert DP.target_for(jan(11, 7), jan(10, 20), s) == 90               # Monday's own target
    s["weekly"][1]["day"] = 4                                            # a public holiday goes by the holiday rule
    s["pause_until"] = "2026-12-31"
    assert DP.next_departure(at(31, 20), s) == jan(4, 7)


def test_the_high_tariff_helps_when_the_low_one_is_too_short(home, monkeypatch):
    import nt_charging as NT
    db_reader.set_setting("departure", json.dumps(WEEK))
    monkeypatch.setattr(db_reader, "get_latest_status", lambda: {"soc": 70.0})
    monkeypatch.setattr(db_reader, "get_vehicle", lambda *a: ({"battery_kwh": 65.0}, None))
    monkeypatch.setattr(DP, "pack_kw_recent", lambda: 2.4)
    monkeypatch.setattr(HM, "hdo_days", lambda *a: {"x": 1})
    monkeypatch.setattr(NT, "windows", lambda *a: [(jan(4, 23), jan(5, 2)), (jan(5, 3), jan(5, 4, 50))])
    p = DP.current_plan(jan(4, 18))
    assert p["target"] == 100
    planned = sum((b - a for a, b in p["intervals"]), timedelta())
    assert planned == timedelta(hours=p["hours"]) and p["hours"] == pytest.approx(19.5 / 2.4 * 1.15 + 1)
    low = [(jan(4, 23, 1), jan(5, 1, 59)), (jan(5, 3, 1), jan(5, 4, 49))]
    assert planned > sum((b - a for a, b in low), timedelta())
    db_reader.set_setting("departure", json.dumps(dict(WEEK, workday="")))
    db_reader.set_setting("departure_limit_raised", json.dumps({"before": 90, "until": jan(5, 5, 20).isoformat()}))
    import command_client
    monkeypatch.setattr(command_client, "set_charge_limit", lambda p: (True, ""))
    assert DP.limit_tick(jan(5, 5, 21)) == "limit back to 80 %"


def test_the_form_keeps_the_weekdays(home):
    from fastapi.testclient import TestClient
    import main as WM
    db_reader.set_setting("setup_complete", "1")
    c = TestClient(WM.app)
    c.post("/api/departure/settings", data={"dep_enabled": "1", "dep_pause": "2027-01-04", "weekly_day": ["3", "1", "", "1"],
                                            "weekly_at": ["04:50", "04:50", "", "09:00"], "weekly_target": ["100"] * 4,
                                            "weekly_warm": ["0"], "weekly_start": ["", "18:00", "", ""]})
    s = DP.settings()
    assert s["pause_until"] == "2027-01-04"
    assert s["weekly"] == [{"day": 1, "at": "04:50", "target": 100, "warm": False, "start": "18:00"},
                           {"day": 3, "at": "04:50", "target": 100, "warm": True}]
    db_reader.set_setting("charger_enabled", "1")
    html = c.get("/charges").text
    assert 'name="weekly_day"' in html and 'value="2027-01-04"' in html and 'value="18:00"' in html
