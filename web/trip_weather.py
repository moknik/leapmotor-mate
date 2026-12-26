"""Weather and wind for each trip, from Open-Meteo (fork add-on).

Mate already stores a trip's outside temperature (elevation_enrich). This adds what else the sky did
to the drive: wind speed, gusts and the direction it blew FROM, how much of it was head- or tailwind
along the route actually driven, precipitation, cloud cover, humidity and the WMO weather code.

Source: Open-Meteo, keyless and free. A trip at most _MAX_PAST_DAYS old is read from the forecast
API (recent measured data, available as soon as the trip ends); an older one from the ERA5 archive,
so the whole history can be filled in, not only new trips. One request per trip segment, for the
days of that drive only, a few points along the route in it.

Wind, cloud and humidity are readings AT the hour, so a point takes the nearest one. Precipitation,
gusts and the weather code describe the hour BEFORE their time stamp, so a point takes the slot at
the end of the hour it was driven in: at 08:05 the 09:00 slot, not 08:00 (the rain from 7 to 8).

Headwind is the wind component against the direction of travel, averaged over the route weighted by
distance: + is headwind, − is tailwind. A round trip with a steady wind comes out near zero, which is
what the average over the drive really was.

Runs as a background sweep (like elevation_enrich), only while Settings → Trips lets the GPS track
go to Open-Meteo (`elevation_enabled`), and while `trip_weather_enabled` is not "0".
"""
import json
import logging
import math
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import db_reader

log = logging.getLogger("trip_weather")

_FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
_ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
_UA = "leapmotor-mate"
_TIMEOUT_S = 20
_SWEEP_TTL_S = 5 * 60
_BATCH = 12                 # trip segments per sweep — a long history fills in over some hours
_MAX_TRIES = 3
_MAX_PAST_DAYS = 90         # the forecast API reaches about 92 days back; older trips go to the archive
_MAX_UNREACHABLE = 2        # lookups in a row without an answer before a sweep gives up until the next one
_WEATHER_POINTS = 5         # points along the route asked about (each is one location in the call)
_HOURLY = ("wind_speed_10m", "wind_gusts_10m", "wind_direction_10m", "precipitation",
           "weather_code", "cloud_cover", "relative_humidity_2m")
_PRECEDING_HOUR = {"wind_gusts_10m", "precipitation", "weather_code"}   # the rest are readings at the hour

_lock = threading.Lock()
_running = False
_bg_started = False


class Unreachable(Exception):
    """Open-Meteo gave no answer (no network, timeout, too many requests, server error). It says
    nothing about the trip, so it is not one of the trip's tries."""


# ── storage ──────────────────────────────────────────────────────────────────────────────────────

def _ensure_table(db) -> None:
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='trip_weather_goes_with_trip'"
                  ).fetchone():
        return
    db.execute("""CREATE TABLE IF NOT EXISTS trip_weather (
        trip_id       INTEGER PRIMARY KEY,
        wind_kmh      REAL,      -- mean wind speed at 10 m over the drive
        gust_kmh      REAL,      -- strongest gust
        wind_dir_deg  REAL,      -- direction the wind blew FROM (0 = north, 90 = east), vector mean
        headwind_kmh  REAL,      -- + headwind / − tailwind, along the route, distance-weighted
        precip_mm     REAL,      -- mean precipitation per hour
        weather_code  INTEGER,   -- WMO code, the most significant one on the drive
        cloud_pct     REAL,
        humidity_pct  REAL,
        source        TEXT,      -- 'forecast' or 'archive'
        tried         INTEGER DEFAULT 0,
        fetched_at    TEXT)""")
    # Fork: a table from before this trigger holds rain read from the wrong hour, trips given up
    # during an outage and perhaps the weather of a deleted trip. Look the whole history up again.
    db.execute("DELETE FROM trip_weather")
    # trips.id has no AUTOINCREMENT: after the last trip is deleted, the next one gets its id. A
    # weather row left behind would be shown as that trip's own. Trips are deleted in four places,
    # in the web and in the poller, so the database itself takes the row along.
    db.execute("""CREATE TRIGGER IF NOT EXISTS trip_weather_goes_with_trip AFTER DELETE ON trips
        BEGIN DELETE FROM trip_weather WHERE trip_id = OLD.id; END""")
    db.commit()


def _rw():
    db = db_reader._conn_rw()
    _ensure_table(db)
    return db


def _store(trip_id: int, w: dict | None) -> None:
    db = _rw()
    try:
        if not db.execute("SELECT 1 FROM trips WHERE id = ?", (trip_id,)).fetchone():
            return                    # deleted while Open-Meteo was being asked
        if w is None:
            db.execute("INSERT INTO trip_weather (trip_id, tried) VALUES (?, 1) "
                       "ON CONFLICT(trip_id) DO UPDATE SET tried = COALESCE(tried, 0) + 1", (trip_id,))
        else:
            cols = ("wind_kmh", "gust_kmh", "wind_dir_deg", "headwind_kmh", "precip_mm",
                    "weather_code", "cloud_pct", "humidity_pct", "source")
            vals = [w.get(c) for c in cols]
            db.execute(
                f"INSERT INTO trip_weather (trip_id, {', '.join(cols)}, tried, fetched_at) "
                f"VALUES (?, {', '.join('?' * len(cols))}, 1, ?) "
                f"ON CONFLICT(trip_id) DO UPDATE SET "
                + ", ".join(f"{c}=excluded.{c}" for c in cols)
                + ", tried = COALESCE(tried, 0) + 1, fetched_at = excluded.fetched_at",
                (trip_id, *vals, datetime.now(timezone.utc).isoformat(timespec="seconds")))
        db.commit()
    finally:
        db.close()


def trips_needing_weather(limit: int = _BATCH) -> list[int]:
    """Finished trip segments with a GPS track and no weather yet, newest first, under the retry
    ceiling. Not scoped to the selected car (a maintenance queue, like get_trips_needing_elevation)."""
    db = _rw()
    try:
        rows = db.execute(
            """SELECT t.id FROM trips t LEFT JOIN trip_weather w ON w.trip_id = t.id
               WHERE t.ended_at IS NOT NULL AND COALESCE(t.distance_km, 0) > 0.3
                 AND (w.trip_id IS NULL OR (w.wind_kmh IS NULL AND COALESCE(w.tried, 0) < ?))
                 AND EXISTS (SELECT 1 FROM trip_positions p WHERE p.trip_id = t.id)
               ORDER BY t.started_at DESC LIMIT ?""", (_MAX_TRIES, int(limit))).fetchall()
        return [r[0] for r in rows]
    finally:
        db.close()


# ── maths (pure, tested) ─────────────────────────────────────────────────────────────────────────

def bearing_deg(lat1, lon1, lat2, lon2) -> float:
    """Initial great-circle bearing from point 1 to point 2, 0 = north, clockwise."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    x = math.sin(dl) * math.cos(p2)
    y = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(x, y)) + 360.0) % 360.0


def headwind_component(speed_kmh: float, wind_from_deg: float, travel_deg: float) -> float:
    """Wind component against the travel direction: + headwind, − tailwind. Wind FROM the direction
    the car is heading is a full headwind."""
    return speed_kmh * math.cos(math.radians(travel_deg - wind_from_deg))


def mean_direction(speeds: list, dirs: list):
    """Speed-weighted vector mean of meteorological directions (FROM), or None when calm/empty."""
    u = v = 0.0
    for s, d in zip(speeds, dirs):
        if s is None or d is None:
            continue
        u += s * math.sin(math.radians(d))
        v += s * math.cos(math.radians(d))
    if abs(u) < 1e-9 and abs(v) < 1e-9:
        return None
    return round((math.degrees(math.atan2(u, v)) + 360.0) % 360.0)


# Rank of WMO codes by how much they matter to a drive, so the drive gets its "worst" weather.
def _code_rank(code) -> int:
    if code is None:
        return -1
    c = int(code)
    if c >= 95:
        return 100 + c          # thunderstorm
    if c in (66, 67, 56, 57):
        return 90 + c           # freezing rain / drizzle
    if 71 <= c <= 77 or c in (85, 86):
        return 80 + c           # snow
    if 61 <= c <= 65 or 80 <= c <= 82:
        return 70 + c           # rain
    if 51 <= c <= 55:
        return 60 + c           # drizzle
    if c in (45, 48):
        return 50 + c           # fog
    return c                    # 0–3 clear … overcast


def _parse(ts):
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _hour_index(times: list, dt, ahead_min: int = 30) -> int | None:
    """Index of the hourly slot nearest to dt; with ahead_min=60 the one at the end of dt's hour."""
    if dt is None or not times:
        return None
    target = (dt + timedelta(minutes=ahead_min)).replace(minute=0, second=0, microsecond=0)
    for i, ts in enumerate(times):
        if _parse(ts) == target:
            return i
    return None


def summarise(track: list[dict], locs: list[dict], loc_idx: list[int]) -> dict | None:
    """Weather of one drive from the Open-Meteo answer. `track` is the downsampled GPS track (lat,
    lon, recorded_at); `locs` the per-location hourly answers; `loc_idx[i]` which location stands
    for track point i. None when no point got a reading."""
    samples = []                      # per track point: dict of hourly values at its hour
    for i, p in enumerate(track):
        loc = locs[loc_idx[i]] if loc_idx[i] < len(locs) else None
        h = (loc or {}).get("hourly") or {}
        times, at = h.get("time") or [], _parse(p.get("recorded_at"))
        near, end = _hour_index(times, at), _hour_index(times, at, 60)
        if near is None:
            samples.append(None)
            continue

        def _at(v):
            k, vals = (end if v in _PRECEDING_HOUR else near), h.get(v) or []
            return vals[k] if k is not None and k < len(vals) else None

        samples.append({v: _at(v) for v in _HOURLY})
    good = [s for s in samples if s and s.get("wind_speed_10m") is not None]
    if not good:
        return None

    def _mean(key):
        vals = [s[key] for s in good if s.get(key) is not None]
        return round(sum(vals) / len(vals), 1) if vals else None

    gusts = [s["wind_gusts_10m"] for s in good if s.get("wind_gusts_10m") is not None]
    codes = [s["weather_code"] for s in good if s.get("weather_code") is not None]
    # Headwind over the route: each leg's travel bearing against the wind at its start point,
    # weighted by the leg's length. Legs shorter than 20 m say nothing about direction.
    num = den = 0.0
    for i in range(len(track) - 1):
        a, b, s = track[i], track[i + 1], samples[i] or samples[i + 1]
        if not s or s.get("wind_speed_10m") is None or s.get("wind_direction_10m") is None:
            continue
        dist = db_reader._haversine_km(a["latitude"], a["longitude"], b["latitude"], b["longitude"])
        if dist < 0.02:
            continue
        brg = bearing_deg(a["latitude"], a["longitude"], b["latitude"], b["longitude"])
        num += dist * headwind_component(s["wind_speed_10m"], s["wind_direction_10m"], brg)
        den += dist
    return {
        "wind_kmh": _mean("wind_speed_10m"),
        "gust_kmh": round(max(gusts), 1) if gusts else None,
        "wind_dir_deg": mean_direction([s["wind_speed_10m"] for s in good],
                                       [s.get("wind_direction_10m") for s in good]),
        "headwind_kmh": round(num / den, 1) if den > 0 else None,
        "precip_mm": _mean("precipitation"),
        "weather_code": max(codes, key=_code_rank) if codes else None,
        "cloud_pct": _mean("cloud_cover"),
        "humidity_pct": _mean("relative_humidity_2m"),
    }


# ── Open-Meteo ───────────────────────────────────────────────────────────────────────────────────

def _pick_points(track: list[dict], n: int = _WEATHER_POINTS) -> tuple[list[dict], list[int]]:
    """Up to n evenly spread points of the track (first and last included) to ask about, and for
    every track point the index of the nearest of them."""
    if len(track) <= n:
        return track, list(range(len(track)))
    picks = [round(j * (len(track) - 1) / (n - 1)) for j in range(n)]
    idx = [min(range(n), key=lambda j: abs(picks[j] - i)) for i in range(len(track))]
    return [track[k] for k in picks], idx


def fetch(track: list[dict]):
    """Ask Open-Meteo about the drive. Returns (summary, source), or (None, None) when the answer has
    nothing for it. Raises Unreachable when there was no answer."""
    pts, idx = _pick_points(track)
    start, end = _parse(track[0].get("recorded_at")), _parse(track[-1].get("recorded_at"))
    if start is None:
        return None, None
    end = end or start
    params = {
        "latitude": ",".join(f"{p['latitude']:.3f}" for p in pts),
        "longitude": ",".join(f"{p['longitude']:.3f}" for p in pts),
        "hourly": ",".join(_HOURLY), "timezone": "UTC", "wind_speed_unit": "kmh",
    }
    days_ago = (datetime.now(timezone.utc).date() - start.date()).days
    if days_ago <= _MAX_PAST_DAYS:
        url, source = _FORECAST_URL, "forecast"
    else:
        url, source = _ARCHIVE_URL, "archive"
    # one hour past the end: a drive at 23:xx needs the 00:00 slot of the next day
    params.update(start_date=start.date().isoformat(),
                  end_date=(end + timedelta(hours=1)).date().isoformat())
    try:
        req = urllib.request.Request(f"{url}?{urllib.parse.urlencode(params)}",
                                     headers={"User-Agent": _UA})
        with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as resp:
            data = json.load(resp)
    except Exception as e:  # noqa: BLE001 — timeout/HTTP/JSON
        log.warning("trip_weather: Open-Meteo error: %s", e)
        if isinstance(e, urllib.error.HTTPError) and 400 <= e.code < 500 and e.code not in (408, 429):
            return None, None         # it did answer: this request is refused, and will be again
        raise Unreachable(str(e)) from e
    locs = data if isinstance(data, list) else [data]
    summary = summarise(track, locs, idx)
    return (summary, source) if summary else (None, None)


def enrich_segment(seg_id: int) -> bool:
    track = db_reader.get_trip_points_for_elevation(seg_id, max_points=40)
    if len(track) < 2:
        _store(seg_id, None)
        return False
    summary, source = fetch(track)
    if summary:
        summary["source"] = source
    _store(seg_id, summary)
    if summary:
        log.info("trip_weather %s: wind %s km/h from %s°, headwind %s, code %s",
                 seg_id, summary["wind_kmh"], summary["wind_dir_deg"], summary["headwind_kmh"],
                 summary["weather_code"])
    return bool(summary)


# ── reading ──────────────────────────────────────────────────────────────────────────────────────

def _combine(rows: list[dict], dist: dict) -> dict | None:
    """One drive's weather from its segments' rows, weighted by each segment's distance."""
    rows = [r for r in rows if r.get("wind_kmh") is not None]
    if not rows:
        return None
    if len(rows) == 1:
        out = dict(rows[0])
    else:
        w = [max(dist.get(r["trip_id"]) or 0.0, 0.001) for r in rows]

        def _wmean(key):
            pairs = [(r[key], wi) for r, wi in zip(rows, w) if r.get(key) is not None]
            return round(sum(v * wi for v, wi in pairs) / sum(wi for _, wi in pairs), 1) if pairs else None

        gusts = [r["gust_kmh"] for r in rows if r.get("gust_kmh") is not None]
        codes = [r["weather_code"] for r in rows if r.get("weather_code") is not None]
        out = {k: _wmean(k) for k in ("wind_kmh", "headwind_kmh", "precip_mm", "cloud_pct", "humidity_pct")}
        out["gust_kmh"] = max(gusts) if gusts else None
        out["weather_code"] = max(codes, key=_code_rank) if codes else None
        out["wind_dir_deg"] = mean_direction([r["wind_kmh"] for r in rows], [r.get("wind_dir_deg") for r in rows])
    out.pop("trip_id", None)
    out.pop("tried", None)
    return out


def for_trips(trip_ids: list[int]) -> dict:
    """{trip_id: weather dict} for the given (parent) trips, merged segments combined."""
    if not trip_ids:
        return {}
    db = _rw()
    try:
        ids = [int(i) for i in trip_ids]
        q = ",".join("?" * len(ids))
        segs = db.execute(f"SELECT id, COALESCE(merged_into_id, id) AS parent, distance_km FROM trips "
                          f"WHERE id IN ({q}) OR merged_into_id IN ({q})", (*ids, *ids)).fetchall()
        by_parent, dist = {}, {}
        for s in segs:
            by_parent.setdefault(s["parent"], []).append(s["id"])
            dist[s["id"]] = s["distance_km"]
        all_ids = [i for v in by_parent.values() for i in v]
        if not all_ids:
            return {}
        q2 = ",".join("?" * len(all_ids))
        rows = {r["trip_id"]: dict(r) for r in
                db.execute(f"SELECT * FROM trip_weather WHERE trip_id IN ({q2})", all_ids).fetchall()}
    finally:
        db.close()
    out = {}
    for parent, seg_ids in by_parent.items():
        w = _combine([rows[i] for i in seg_ids if i in rows], dist)
        if w:
            out[parent] = w
    return out


_COMPASS = ("N", "NE", "E", "SE", "S", "SW", "W", "NW")


def compass(deg) -> str | None:
    return None if deg is None else _COMPASS[int((float(deg) % 360 + 22.5) // 45) % 8]


def weather_group(code, cloud_pct=None) -> str | None:
    """WMO code → a coarse group with its own text and icon: clear, partly, overcast, fog, drizzle,
    rain, freezing, snow, thunder. A dry sky is named after `cloud_pct` when it is known: the code is
    the cloudiest hour, the cover the drive's mean, and the two side by side must not disagree."""
    if code is None:
        return None
    c = int(code)
    if 0 <= c <= 3 and cloud_pct is not None:
        return "clear" if cloud_pct < 20 else "partly" if cloud_pct < 80 else "overcast"
    if c == 0:
        return "clear"
    if c in (1, 2):
        return "partly"
    if c == 3:
        return "overcast"
    if c in (45, 48):
        return "fog"
    if c in (56, 57, 66, 67):
        return "freezing"
    if 51 <= c <= 55:
        return "drizzle"
    if 61 <= c <= 65 or 80 <= c <= 82:
        return "rain"
    if 71 <= c <= 77 or c in (85, 86):
        return "snow"
    if c >= 95:
        return "thunder"
    return None


WEATHER_ICON = {"clear": "☀️", "partly": "⛅", "overcast": "☁️", "fog": "🌫️", "drizzle": "🌦️",
                "rain": "🌧️", "freezing": "🧊", "snow": "❄️", "thunder": "⛈️"}


def for_mcp(w: dict | None) -> dict | None:
    """The trip's weather as the MCP tools hand it on (English words, km/h, °)."""
    if not w:
        return None
    out = {k: w.get(k) for k in ("wind_kmh", "gust_kmh", "wind_dir_deg", "headwind_kmh",
                                 "precip_mm", "cloud_pct", "humidity_pct") if w.get(k) is not None}
    if w.get("wind_dir_deg") is not None:
        out["wind_from"] = compass(w["wind_dir_deg"])
    if w.get("weather_code") is not None:
        out["weather"] = weather_group(w["weather_code"], w.get("cloud_pct"))
        out["weather_code"] = w["weather_code"]
    return out


# ── sweep ────────────────────────────────────────────────────────────────────────────────────────

def _enabled() -> bool:
    return (db_reader.get_setting("elevation_enabled", "1") == "1"
            and db_reader.get_setting("trip_weather_enabled", "1") != "0")


def _sweep_now() -> None:
    global _running
    try:
        if not _enabled():
            return
        unreachable = 0
        for seg_id in trips_needing_weather():
            try:
                enrich_segment(seg_id)
                unreachable = 0
            except Unreachable:
                unreachable += 1      # not a try of the trip; it stays in the queue
                if unreachable >= _MAX_UNREACHABLE:
                    return
            time.sleep(1)           # be gentle with the free API while a long history fills in
    except Exception as e:  # noqa: BLE001
        log.warning("trip_weather sweep error: %s", e)
    finally:
        _running = False


def maybe_sweep() -> None:
    global _running
    try:
        if not _enabled():
            return
        last = float(db_reader.get_setting("trip_weather_sweep_at", "0") or 0)
        now = time.time()
        with _lock:
            if _running or now - last < _SWEEP_TTL_S:
                return
            db_reader.set_setting("trip_weather_sweep_at", str(now))
            _running = True
    except Exception as e:  # noqa: BLE001
        log.debug("trip_weather maybe_sweep skipped: %s", e)
        return
    threading.Thread(target=_sweep_now, daemon=True).start()


def start_background(interval_s: int = 300) -> None:
    global _bg_started
    with _lock:
        if _bg_started:
            return
        _bg_started = True

    def _loop():
        while True:
            try:
                time.sleep(interval_s)
                maybe_sweep()
            except Exception:  # noqa: BLE001
                pass

    threading.Thread(target=_loop, daemon=True).start()
    log.info("trip_weather background sweeper started (every %ss)", interval_s)
