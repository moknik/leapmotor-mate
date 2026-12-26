"""Each trip gets its wind and weather from Open-Meteo (web/trip_weather.py). No network here —
the Open-Meteo answer is scripted."""
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("fastapi", reason="web needs fastapi (absent in the minimal CI test env)")
import db as D
import db_reader
import mcp_server
import replayed_trips
import trip_weather as TW


# ── maths ─────────────────────────────────────────────────────────────────────────────────────

def test_bearing_points_the_way_the_car_drives():
    assert round(TW.bearing_deg(50.0, 15.0, 50.1, 15.0)) == 0          # north
    assert round(TW.bearing_deg(50.0, 15.0, 50.0, 15.1)) == 90         # east
    assert round(TW.bearing_deg(50.1, 15.0, 50.0, 15.0)) == 180        # south


def test_wind_from_where_the_car_heads_is_a_headwind():
    assert TW.headwind_component(20, 0, 0) == pytest.approx(20)        # north wind, driving north
    assert TW.headwind_component(20, 180, 0) == pytest.approx(-20)     # south wind = tailwind
    assert TW.headwind_component(20, 90, 0) == pytest.approx(0, abs=1e-9)   # crosswind


def test_mean_direction_wraps_round_north():
    assert TW.mean_direction([10, 10], [350, 10]) == 0
    assert TW.mean_direction([10, 10], [0, 180]) is None               # they cancel out


def test_the_worst_weather_of_the_drive_wins():
    assert TW.weather_group(max([0, 3, 61, 2], key=TW._code_rank)) == "rain"
    assert TW.weather_group(max([61, 73], key=TW._code_rank)) == "snow"
    assert TW.weather_group(max([73, 95], key=TW._code_rank)) == "thunder"


def test_compass_names_eight_directions():
    assert [TW.compass(d) for d in (0, 44, 46, 180, 300, 359)] == ["N", "NE", "NE", "S", "NW", "N"]


def _hourly(t0, hours, speed, direction, code=3):
    return {"hourly": {
        "time": [(t0 + timedelta(hours=h)).strftime("%Y-%m-%dT%H:%M") for h in range(hours)],
        "wind_speed_10m": [speed] * hours, "wind_gusts_10m": [speed * 2] * hours,
        "wind_direction_10m": [direction] * hours, "precipitation": [0.4] * hours,
        "weather_code": [code] * hours, "cloud_cover": [80] * hours,
        "relative_humidity_2m": [70] * hours}}


def test_a_drive_north_into_a_north_wind_has_a_headwind():
    t0 = datetime(2026, 12, 20, 8, tzinfo=timezone.utc)
    track = [{"latitude": 50.0 + i * 0.01, "longitude": 15.0,
              "recorded_at": (t0 + timedelta(minutes=5 * i)).isoformat()} for i in range(6)]
    w = TW.summarise(track, [_hourly(t0, 3, 18.0, 0, code=61)], [0] * 6)
    assert w["wind_kmh"] == 18.0 and w["gust_kmh"] == 36.0 and w["wind_dir_deg"] == 0
    assert w["headwind_kmh"] == pytest.approx(18.0, abs=0.1)
    assert TW.weather_group(w["weather_code"]) == "rain" and w["precip_mm"] == 0.4


def test_there_and_back_in_a_steady_wind_is_about_even():
    t0 = datetime(2026, 12, 20, 8, tzinfo=timezone.utc)
    lats = [50.0, 50.01, 50.02, 50.01, 50.0]
    track = [{"latitude": la, "longitude": 15.0,
              "recorded_at": (t0 + timedelta(minutes=5 * i)).isoformat()} for i, la in enumerate(lats)]
    w = TW.summarise(track, [_hourly(t0, 3, 18.0, 0)], [0] * 5)
    assert abs(w["headwind_kmh"]) < 0.5


def test_no_hour_in_the_answer_is_no_weather():
    t0 = datetime(2026, 12, 20, 8, tzinfo=timezone.utc)
    track = [{"latitude": 50.0, "longitude": 15.0, "recorded_at": t0.isoformat()}] * 2
    assert TW.summarise(track, [_hourly(t0 - timedelta(days=3), 3, 10, 0)], [0, 0]) is None


def test_old_trips_go_to_the_archive(monkeypatch):
    asked = []

    def _open(req, timeout):
        asked.append(req.full_url)
        raise OSError("offline")

    monkeypatch.setattr(TW.urllib.request, "urlopen", _open)
    old = datetime.now(timezone.utc) - timedelta(days=400)
    new = datetime.now(timezone.utc) - timedelta(days=2)
    for t in (old, new):
        with pytest.raises(TW.Unreachable):
            TW.fetch([{"latitude": 50.0, "longitude": 15.0, "recorded_at": t.isoformat()}] * 2)
    assert "archive-api" in asked[0]
    assert "api.open-meteo.com/v1/forecast" in asked[1]
    # both ask for the days of the drive only, not for everything since
    for url, t in zip(asked, (old, new)):
        assert f"start_date={t.date()}" in url and f"end_date={(t + timedelta(hours=1)).date()}" in url
        assert "past_days" not in url


def test_a_drive_before_midnight_asks_for_the_next_day_too(monkeypatch):
    asked = []

    def _open(req, timeout):
        asked.append(req.full_url)
        raise OSError("offline")

    monkeypatch.setattr(TW.urllib.request, "urlopen", _open)
    day = (datetime.now(timezone.utc) - timedelta(days=3)).replace(hour=23, minute=5)
    with pytest.raises(TW.Unreachable):
        TW.fetch([{"latitude": 50.0, "longitude": 15.0, "recorded_at": day.isoformat()}] * 2)
    assert f"end_date={(day + timedelta(days=1)).date()}" in asked[0]


@pytest.mark.parametrize("minute", [0, 5, 29, 31, 55])
def test_rain_gusts_and_code_come_from_the_end_of_the_hour_driven(minute):
    """Open-Meteo's precipitation, gusts and weather code describe the hour before their time stamp:
    any drive between 8 and 9 has its rain in the 09:00 slot. Wind, cloud and humidity are readings
    at the hour, so those come from the nearest one."""
    t0 = datetime(2026, 12, 20, 7, tzinfo=timezone.utc)
    h = _hourly(t0, 4, 10.0, 0)["hourly"]                              # 07:00 08:00 09:00 10:00
    h["precipitation"], h["weather_code"] = [0.0, 0.0, 2.5, 0.0], [3, 3, 63, 3]
    h["wind_gusts_10m"], h["wind_speed_10m"] = [1, 2, 33, 4], [5, 10, 20, 30]
    at = datetime(2026, 12, 20, 8, minute, tzinfo=timezone.utc)
    track = [{"latitude": 50.0 + i * 0.01, "longitude": 15.0, "recorded_at": at.isoformat()} for i in range(2)]
    w = TW.summarise(track, [{"hourly": h}], [0, 0])
    assert (w["precip_mm"], w["weather_code"], w["gust_kmh"]) == (2.5, 63, 33)
    assert w["wind_kmh"] == (10 if minute < 30 else 20)


def test_a_dry_sky_is_named_after_the_cloud_shown_beside_it():
    assert TW.weather_group(2, 92.0) == "overcast"
    assert TW.weather_group(3, 50.0) == "partly" and TW.weather_group(3, 5.0) == "clear"
    assert TW.weather_group(61, 5.0) == "rain" and TW.weather_group(45, 5.0) == "fog"
    assert TW.weather_group(2) == "partly"                             # no cover known: the code's name


# ── stored, read back, handed to MCP ──────────────────────────────────────────────────────────

def _setup(tmp_path, monkeypatch):
    pdb = D.Database(str(tmp_path / "t.db"))
    monkeypatch.setattr(db_reader, "DB_PATH", str(tmp_path / "t.db"))
    ended = datetime.now(timezone.utc) - timedelta(hours=1)
    started = ended - timedelta(minutes=20)
    for tid, parent, dist in ((1, None, 10.0), (2, 1, 5.0)):
        pdb._conn.execute(
            "INSERT INTO trips (id, vehicle_id, started_at, ended_at, distance_km, merged_into_id) "
            "VALUES (?, 1, ?, ?, ?, ?)", (tid, started.isoformat(), ended.isoformat(), dist, parent))
        for i in range(4):
            pdb._conn.execute(
                "INSERT INTO trip_positions (trip_id, recorded_at, latitude, longitude) VALUES (?, ?, ?, ?)",
                (tid, (started + timedelta(minutes=5 * i)).isoformat(), 50.0 + i * 0.01, 15.0))
    pdb._conn.commit()
    db_reader.set_setting("elevation_enabled", "1")
    return pdb


def test_the_sweep_stores_each_segment_and_a_merged_trip_reads_as_one(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    winds = {1: (10.0, 0), 2: (40.0, 0)}
    assert sorted(TW.trips_needing_weather()) == [1, 2]

    def _fetch(track):
        seg = calls.pop(0)
        return ({"wind_kmh": winds[seg][0], "gust_kmh": winds[seg][0] * 2, "wind_dir_deg": 0,
                 "headwind_kmh": winds[seg][0], "precip_mm": 0.0, "weather_code": 3 if seg == 1 else 71,
                 "cloud_pct": 90.0, "humidity_pct": 80.0}, "forecast")

    calls = [1, 2]
    monkeypatch.setattr(TW, "fetch", _fetch)
    monkeypatch.setattr(TW.time, "sleep", lambda s: None)
    for seg in (1, 2):
        assert TW.enrich_segment(seg)
    assert TW.trips_needing_weather() == []
    w = TW.for_trips([1])[1]
    assert w["wind_kmh"] == 20.0                     # (10×10 + 40×5) / 15
    assert w["gust_kmh"] == 80.0 and TW.weather_group(w["weather_code"]) == "snow"


def test_a_failed_lookup_is_retried_only_a_few_times(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    monkeypatch.setattr(TW, "fetch", lambda track: (None, None))
    for _ in range(TW._MAX_TRIES):
        for seg in TW.trips_needing_weather():
            TW.enrich_segment(seg)
    assert TW.trips_needing_weather() == []


def _sweep(monkeypatch, urlopen):
    monkeypatch.setattr(TW.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(TW.time, "sleep", lambda s: None)
    TW._sweep_now()


def _http(code):
    def _open(req, timeout):
        raise TW.urllib.error.HTTPError(req.full_url, code, "no", None, None)
    return _open


def _offline(req, timeout):
    raise OSError("offline")


@pytest.mark.parametrize("urlopen", [_offline, _http(429), _http(503)], ids=["offline", "429", "503"])
def test_an_outage_is_not_one_of_the_tries(tmp_path, monkeypatch, urlopen):
    _setup(tmp_path, monkeypatch)
    for _ in range(TW._MAX_TRIES + 2):
        _sweep(monkeypatch, urlopen)
    assert sorted(TW.trips_needing_weather()) == [1, 2]


def test_a_refused_request_is_one_of_the_tries(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    for _ in range(TW._MAX_TRIES):
        _sweep(monkeypatch, _http(400))
    assert TW.trips_needing_weather() == []


def test_a_sweep_stops_asking_during_an_outage(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    asked = []
    monkeypatch.setattr(TW, "trips_needing_weather", lambda: [1, 2] * 6)
    _sweep(monkeypatch, lambda req, timeout: (asked.append(1), _offline(req, timeout)))
    assert len(asked) == TW._MAX_UNREACHABLE


_W = {"wind_kmh": 10.0, "source": "forecast"}


@pytest.mark.parametrize("delete", ["web", "poller", "replayed", "orphan"])
def test_a_deleted_trip_takes_its_weather_along(tmp_path, monkeypatch, delete):
    """trips.id has no AUTOINCREMENT: the next trip gets the id of the last one deleted."""
    pdb = _setup(tmp_path, monkeypatch)
    TW._store(2, _W)
    if delete == "web":
        assert db_reader.delete_trip(2)
    elif delete == "poller":
        pdb.delete_trip(2)
    elif delete == "replayed":
        rows = {r["id"]: dict(r) for r in pdb._conn.execute("SELECT * FROM trips")}
        replayed_trips._join(pdb._conn, rows[1], rows[2], timedelta(0), ["distance_km"])
        pdb._conn.commit()
    else:
        pdb._conn.execute("DELETE FROM trip_positions WHERE trip_id = 2")
        pdb._conn.execute("UPDATE trips SET ended_at = NULL WHERE id = 2")
        pdb._conn.commit()
        pdb.close_orphan_trips(1)
    assert pdb._conn.execute("SELECT COUNT(*) FROM trips WHERE id = 2").fetchone()[0] == 0
    pdb._conn.execute("INSERT INTO trips (vehicle_id, started_at, distance_km) VALUES (1, '2026-12-21T08:00:00+00:00', 3)")
    pdb._conn.commit()
    assert pdb._conn.execute("SELECT MAX(id) FROM trips").fetchone()[0] == 2      # the same id again
    assert TW.for_trips([2]) == {}


def test_weather_that_arrives_after_the_trip_was_deleted_is_not_kept(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    TW.trips_needing_weather()
    db_reader.delete_trip(2)
    TW._store(2, _W)
    db = TW._rw()
    assert db.execute("SELECT COUNT(*) FROM trip_weather WHERE trip_id = 2").fetchone()[0] == 0
    db.close()


def test_weather_from_before_the_trigger_is_looked_up_again(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    TW._store(1, _W)
    db = TW._rw()
    db.execute("DROP TRIGGER trip_weather_goes_with_trip")
    db.commit()
    db.close()
    assert sorted(TW.trips_needing_weather()) == [1, 2]
    TW._store(1, _W)
    assert TW.trips_needing_weather() == [2]                           # once only


def test_the_switch_keeps_the_route_at_home(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch)
    db_reader.set_setting("elevation_enabled", "0")
    assert not TW._enabled()
    db_reader.set_setting("elevation_enabled", "1")
    db_reader.set_setting("trip_weather_enabled", "0")
    assert not TW._enabled()


def test_mcp_trips_carry_the_weather(monkeypatch):
    class _DB:
        def get_trips(self, **k): return [{"id": 7, "distance_km": 12.0}]
        def _localized_trips(self, rows): return rows
    monkeypatch.setattr(TW, "for_trips", lambda ids: {7: {"wind_kmh": 15.0, "wind_dir_deg": 270,
                                                          "headwind_kmh": -4.0, "weather_code": 61}})
    out = mcp_server.tool_list_trips({}, {"db_reader": _DB()})["trips"][0]
    assert out["weather"] == {"wind_kmh": 15.0, "wind_dir_deg": 270, "headwind_kmh": -4.0,
                              "wind_from": "W", "weather": "rain", "weather_code": 61}


def test_settings_has_a_box_for_the_weather(tmp_path, monkeypatch):
    pytest.importorskip("httpx", reason="Starlette TestClient needs httpx")
    import main
    from starlette.testclient import TestClient
    _setup(tmp_path, monkeypatch)
    db_reader.set_setting("setup_complete", "1")
    monkeypatch.setattr(TW, "_sweep_now", lambda: None)                # no thread reaches the network
    client = TestClient(main.app)

    def box():
        html = client.get("/settings").text
        at = html.index('name="trip_weather_enabled"')
        return html[at:html.index(">", at)]

    assert "checked" in box() and " disabled\n" not in box()
    client.post("/api/settings/elevation", data={"elevation_enabled": "1"})
    assert not TW._enabled() and "checked" not in box()
    client.post("/api/settings/elevation", data={"elevation_enabled": "1", "trip_weather_enabled": "1"})
    assert TW._enabled() and "checked" in box()
    client.post("/api/settings/elevation", data={})                    # the track stays at home…
    assert not TW._enabled() and " disabled\n" in box()
    assert db_reader.get_setting("trip_weather_enabled") == "1"        # …the choice below is kept


def test_every_language_has_the_weather_texts():
    import json, pathlib
    keys = ["trip_weather", "trip_weather_enable_title", "trip_weather_enable_desc", "trip_wind", "trip_headwind", "trip_headwind_against", "trip_headwind_tail",
            "trip_headwind_none", "trip_wind_gusts"] + [f"weather_{g}" for g in TW.WEATHER_ICON] \
        + [f"compass_{c}" for c in TW._COMPASS]
    for p in (pathlib.Path(__file__).parent.parent / "web" / "locales").glob("*.json"):
        tr = json.loads(p.read_text(encoding="utf-8"))["translations"]
        assert not [k for k in keys if not tr.get(k)], p.name
