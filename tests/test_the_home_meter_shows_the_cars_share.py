"""Fork: the home meter from ČEZ Distribuce (web/home_meter.py) and charging only in the low tariff
(web/nt_charging.py). No network: the portals' answers are scripted."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("fastapi", reason="web needs fastapi (absent in the minimal CI test env)")
import db as D
import db_reader
import home_meter as HM
import nt_charging as NT

PRG = ZoneInfo("Europe/Prague")


# ── parsing ───────────────────────────────────────────────────────────────────────────────────

def test_a_quarter_hour_is_stored_by_its_start_in_utc():
    rows = HM.parse_pnd_series([["01.11.2026 00:15", 2.014, "ok"], ["30.11.2026 24:00", 2.63, "ok"]], PRG)
    assert rows == [("2026-10-31T23:00:00Z", 2.014), ("2026-11-30T22:45:00Z", 2.63)]


def test_the_autumn_hour_that_comes_twice_is_two_hours():
    # The labels exactly as the portal sent them for 25/10/2026: 02:00–02:45 twice, then 03:00.
    labels = ["02:30", "02:45", "02:00", "02:15", "02:30", "02:45", "03:00"]
    ts = [r[0] for r in HM.parse_pnd_series([[f"25.10.2026 {h}", 1, ""] for h in labels], PRG)]
    assert ts == ["2026-10-25T00:15:00Z", "2026-10-25T00:30:00Z", "2026-10-25T00:45:00Z",
                  "2026-10-25T01:00:00Z", "2026-10-25T01:15:00Z", "2026-10-25T01:30:00Z",
                  "2026-10-25T01:45:00Z"]


def test_switching_times_are_read_per_day():
    days = HM.parse_signals([
        {"signal": "702D45H|1", "datum": "24.12.2026", "casy": "00:00-02:00;   03:00-10:10;   22:40-24:00"},
        {"signal": "other", "datum": "24.12.2026", "casy": "05:00-06:00"}])
    assert days == [{"day": "2026-12-24", "signal": "702D45H|1",
                     "intervals": [["00:00", "02:00"], ["03:00", "10:10"], ["22:40", "24:00"]]}]


def test_the_request_token_in_any_shape():
    tok = "a" * 40
    assert HM.parse_token('{"data": "%s"}' % tok) == tok
    assert HM.parse_token('"%s"' % tok) == tok
    assert HM.parse_token(tok) == tok
    assert HM.parse_token("<html><head>…") is None


def test_low_tariff_and_a_borrowed_weekday():
    stored = {datetime(2026, 12, 24).date(): [("00:00", "02:00"), ("03:00", "10:10")]}
    ivs, exact = HM.nt_schedule_for(datetime(2026, 12, 31).date(), stored)      # also a Thursday
    assert exact is False and ivs == stored[datetime(2026, 12, 24).date()]
    assert HM.is_nt(datetime(2026, 12, 24, 1, 45), ivs)
    assert not HM.is_nt(datetime(2026, 12, 24, 2, 0), ivs)
    assert HM.nt_schedule_for(datetime(2026, 12, 25).date(), stored) == ([], False)


def test_a_charge_is_spread_by_its_power():
    s = datetime(2026, 12, 20, 18, 0, tzinfo=timezone.utc)
    e = s + timedelta(minutes=30)
    out = HM.spread_charge([(s, 1.0), (s + timedelta(minutes=15), 3.0)], s, e, 4.0)
    assert out == {s: pytest.approx(1.0), s + timedelta(minutes=15): pytest.approx(3.0)}
    even = HM.spread_charge([], s, e, 2.0)
    assert list(even.values()) == [pytest.approx(1.0), pytest.approx(1.0)]


# ── the car's share on real rows ──────────────────────────────────────────────────────────────

def _home(tmp_path, monkeypatch):
    pdb = D.Database(str(tmp_path / "m.db"))
    monkeypatch.setattr(db_reader, "DB_PATH", str(tmp_path / "m.db"))
    pdb._conn.execute("INSERT INTO vehicles (id, vin, car_type) VALUES (1, 'VIN1', 'B10')")
    s = datetime(2026, 12, 20, 18, 0, tzinfo=timezone.utc)
    pdb._conn.execute(
        "INSERT INTO charges (id, vehicle_id, started_at, ended_at, energy_added_kwh, charge_type, "
        "location_type, latitude, longitude) VALUES (1, 1, ?, ?, 1.76, 'AC', 'HOME', 50.3, 15.9)",
        (s.isoformat(), (s + timedelta(hours=1)).isoformat()))
    pdb._conn.commit()
    # Meter: 3 kW for the charge's hour, 1 kW the hour after.
    HM.store_profile([(HM._iso(s + timedelta(minutes=15 * i)), 3.0 if i < 4 else 1.0) for i in range(8)])
    HM.store_hdo([{"day": "2026-12-20", "signal": "x", "intervals": [["19:30", "24:00"]]}])
    return pdb, s


def test_the_car_takes_its_share_of_the_meter_and_no_more(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    start = datetime(2026, 12, 20, tzinfo=PRG)
    t = HM.breakdown(start, start + timedelta(days=1), PRG)["totals"]
    assert t["kwh"] == pytest.approx(4.0)                  # 4 × 0.75 + 4 × 0.25
    assert t["car"] == pytest.approx(2.0)                  # 1.76 kWh battery ÷ 0.88 at the wall
    # Low tariff from 19:30 local: two charging quarter hours (1.5 kWh, car 1.0) and the hour after (1.0).
    assert t["nt"] == pytest.approx(2.5) and t["car_nt"] == pytest.approx(1.0)
    assert HM.monthly(PRG)[0]["month"] == "2026-12"


def test_the_meter_page_renders(tmp_path, monkeypatch):
    pytest.importorskip("httpx")
    from starlette.testclient import TestClient
    import main
    _home(tmp_path, monkeypatch)
    db_reader.set_setting("setup_complete", "1")
    db_reader.set_setting("addon_meter", "1")
    r = TestClient(main.app).get("/meter?view=day&d=2026-12-20")
    assert r.status_code == 200
    assert "cez_password" in r.text and "<svg" in r.text


# ── charging only in the low tariff ───────────────────────────────────────────────────────────

D45 = {datetime(2026, 12, 24).date(): [("00:00", "02:00"), ("03:00", "10:10"), ("11:10", "17:40"),
                                       ("18:40", "21:40"), ("22:40", "24:00")]}


def test_the_window_is_the_current_or_next_one_a_minute_inside():
    at = lambda h, m: datetime(2026, 12, 24, h, m, tzinfo=PRG)                       # noqa: E731
    stored = {**D45, datetime(2026, 12, 25).date(): D45[datetime(2026, 12, 24).date()]}
    assert NT.wanted_window(at(4, 0), stored) == ("03:01", "10:09")
    assert NT.wanted_window(at(10, 30), stored) == ("11:11", "17:39")
    assert NT.wanted_window(at(10, 9, ), stored) == ("11:11", "17:39")
    # 22:40–24:00 and the next day's 00:00–02:00 are one window across midnight.
    assert NT.wanted_window(at(22, 0), stored) == ("22:41", "01:59")


def test_tick_sets_the_window_once_and_steps_aside_away_from_home(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    HM.store_hdo([{"day": "2026-12-24", "intervals": [list(i) for i in D45[datetime(2026, 12, 24).date()]]}])
    sent = []
    monkeypatch.setattr(NT, "_send", lambda en, s, e: (sent.append((en, s, e)) or (True, "")))
    status = {"latitude": 50.3, "longitude": 15.9, "cable_connected": True}
    monkeypatch.setattr(db_reader, "get_latest_status", lambda: status)
    now = datetime(2026, 12, 24, 10, 30, tzinfo=PRG)
    assert NT.tick(now) == "idle"                                   # switched off: nothing sent
    db_reader.set_setting("nt_charging_enabled", "1")
    assert NT.tick(now) == "set 11:11-17:39"
    assert NT.tick(now) == "up to date"
    status.update(latitude=50.0, longitude=14.4)                    # driven to Prague
    assert NT.tick(now) == "away: schedule off"
    assert NT.tick(now) == "away"
    assert sent == [(True, "11:11", "17:39"), (False, None, None)]


# ── electricity price by tariff ───────────────────────────────────────────────────────────────

import tariff_prices as TP


def test_bands_come_from_the_switching_times_per_weekday():
    stored = {datetime(2026, 12, 24).date(): [("00:00", "02:00"), ("03:00", "10:10")],    # Thu
              datetime(2026, 12, 25).date(): [("00:00", "02:00"), ("03:00", "10:10")],    # Fri
              datetime(2026, 12, 28).date(): [("00:00", "06:30")]}                         # Mon
    bands = TP.build_bands(stored, 3.49)
    assert {"start": "00:00", "end": "06:30", "days": [0],
            "prices": {"HOME": 3.49, "AC": None, "FAST": None, "HPC": None}} in bands
    assert [b["days"] for b in bands if b["start"] == "03:00"] == [[3, 4]]


def test_applying_prices_home_by_tariff_and_keeps_other_bands(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch)
    own = {"start": "22:00", "end": "06:00", "days": [0, 1, 2, 3, 4, 5, 6],
           "prices": {"HOME": None, "AC": 5.0, "FAST": None, "HPC": None}}
    import json as _json
    db_reader.set_setting("tou_bands", _json.dumps([own]))
    db_reader.set_setting("tariff_price_nt", "3.49")
    db_reader.set_setting("tariff_price_vt", "4.39")
    assert TP.apply()["reason"] == "off"
    db_reader.set_setting("tariff_prices_enabled", "1")
    repriced = []
    monkeypatch.setattr(db_reader, "update_charge_type", lambda cid, t: repriced.append((cid, t)))
    res = TP.apply()
    assert res["applied"] and res["bands"] == 1 and repriced == [(1, "HOME")]
    cfg = db_reader.get_cost_config()
    assert cfg["modes"]["HOME"] == "tou" and cfg["method"] == "split"
    assert own in cfg["bands"] and any(b["prices"]["HOME"] == 3.49 for b in cfg["bands"])
    assert db_reader.get_setting("price_home_kwh") == "4.39"
    assert TP.apply()["repriced"] == 0              # nothing changed: no second repricing


def test_the_cost_of_a_day_and_a_month_with_the_fixed_fees(tmp_path, monkeypatch):
    pytest.importorskip("httpx")
    from starlette.testclient import TestClient
    import main
    _home(tmp_path, monkeypatch)
    db_reader.set_setting("setup_complete", "1")
    db_reader.set_setting("addon_meter", "1")
    db_reader.set_setting("tariff_price_nt", "3.49")
    db_reader.set_setting("tariff_price_vt", "4.00")
    db_reader.set_setting("tariff_fixed_month", "1031.67")
    t = {"nt": 2.5, "vt": 1.5, "car": 2.0, "car_nt": 1.0}
    c = TP.costs(t)
    assert c["cost"] == pytest.approx(2.5 * 3.49 + 1.5 * 4.0)
    assert c["car_cost"] == pytest.approx(3.49 + 4.0)
    month = TestClient(main.app).get("/meter?view=month&d=2026-12-20").text
    assert "1,046.39" in month          # 14.725 for the energy + 1 031.67 fixed (test install: €, en)
    day = TestClient(main.app).get("/meter?view=day&d=2026-12-20").text
    assert "meter-hit" in day and "data-when=\"20.12.2026 19:00–19:15\"" in day


def test_a_year_is_its_twelve_months(tmp_path, monkeypatch):
    pytest.importorskip("httpx")
    from starlette.testclient import TestClient
    import main
    _home(tmp_path, monkeypatch)
    for k, v in (("setup_complete", "1"), ("addon_meter", "1"), ("tariff_price_nt", "3.49"), ("tariff_price_vt", "4.00"),
                 ("tariff_fixed_month", "1000")):
        db_reader.set_setting(k, v)
    db = HM._rw()
    db.execute("DELETE FROM home_meter")
    db.commit()
    db.close()

    def fill(a, b, kw):
        a, b = (datetime(*x, tzinfo=PRG).astimezone(timezone.utc) for x in (a, b))
        HM.store_profile([(HM._iso(a + timedelta(minutes=15 * i)), kw) for i in range(int((b - a) / HM.SLOT))])
    fill((2026, 9, 1), (2026, 9, 28), 0.0)           # what the portal says of the time before
    fill((2026, 9, 28), (2026, 10, 1), 3.0)          # the data begins at the end of September
    fill((2026, 10, 1), (2026, 11, 1), 1.0)          # whole, with the hour the clocks give back
    fill((2026, 11, 1), (2026, 11, 20), 1.0)         # ten days lost
    fill((2026, 12, 1), (2026, 12, 21), 2.0)         # still running
    HM.drop_unpublished()
    assert [(r["month"], r["complete"]) for r in HM.monthly(PRG)] == [
        ("2026-09", False), ("2026-10", True), ("2026-11", False), ("2026-12", True)]
    v = main._meter_view("year", "2026-12-20")
    assert [b["label"] for b in v["bars"]] == [str(m) for m in range(1, 13)] and v["unit"] == "kWh"
    assert [round(b["kwh"], 2) for b in v["bars"]] == [0] * 9 + [745, 0, 960]
    assert v["totals"]["kwh"] == pytest.approx(745 + 960)
    assert v["totals"]["nt"] + v["totals"]["vt"] == pytest.approx(v["totals"]["kwh"])
    assert v["totals"]["cost_total"] == pytest.approx(v["totals"]["cost"] + 2 * 1000)       # two whole months
    assert [r["month"] for r in v["months"]] == ["2026-10", "2026-12"]
    assert (v["prev"].year, v["next"].year) == (2025, 2027)
    c = TestClient(main.app)
    page = c.get("/meter?view=year&d=2026-12-20").text
    assert 'data-when="10/2026"' in page and "meter?view=year&d=2025-12-01" in page
    empty = c.get("/meter?view=year&d=2024-02-29")
    assert empty.status_code == 200 and "data-when" not in empty.text
    # The months the meter lacks, from the supplier's invoice.
    bad = c.post("/api/meter/invoice", data={"months": "2026-03 250 1600\nMarch 5"})
    assert "March 5" in bad.text and HM.invoice_months() == {}
    c.post("/api/meter/invoice", data={"months": "2026-09 60,5 400\n~2026-02 300 1900\n\n2026-10 1 1"})
    assert HM.invoice_text().splitlines() == ["~2026-02 300 1900", "2026-09 60.5 400", "2026-10 1 1"]
    v = main._meter_view("year", "2026-12-20")
    assert [round(b["kwh"], 1) for b in v["bars"]] == [0, 2200, 0, 0, 0, 0, 0, 0, 460.5, 745, 0, 960]   # October is the meter's
    assert v["totals"]["cost_total"] == pytest.approx(v["totals"]["cost"] + 4 * 1000)
    page = c.get("/meter?view=year&d=2026-12-20").text
    assert 'data-when="02/2026 (from the invoice, estimate)"' in page and 'data-when="09/2026 (from the invoice)"' in page
    assert 'data-when="10/2026"' in page


def test_the_charts_lines_are_round_and_a_year_goes_by_megawatt_hours():
    import main
    top, grid = main._meter_grid(2871.3, "kWh")
    assert top == 3000 and [g["label"] for g in grid] == ["1 MWh", "2 MWh", "3 MWh"]
    assert len(main._meter_grid(8200, "kWh")[1]) == 9
    for highest, unit in ((5.2, "kW"), (0.5, "kW"), (0.83, "kW"), (143.0, "kWh"), (1000, "kWh"), (23000, "kWh"), (99.9, "kWh")):
        top, grid = main._meter_grid(highest, unit)
        assert highest <= top <= highest * 1.7 and 2 <= len(grid) <= 5 and grid[-1]["v"] == pytest.approx(top)
        assert len({g["label"] for g in grid}) == len(grid)
