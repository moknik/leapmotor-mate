"""Schedules for the air conditioning (fork add-on): Mate itself switches the Sensibo units.

The plan (setting `climate_plans`, JSON):
  {"units": {pod_id: {"enabled": true,
                      "programs": {"workday": [EVENT…], "weekend": [EVENT…], "holiday": [EVENT…] | "weekend"},
                      "car": {"enabled": false, "km": 10, "mode": "heat", "temp": 22}}},
   "vacations": [{"from": "YYYY-MM-DD", "to": "YYYY-MM-DD", "pods": "*" | [ids], "action": "off" | "set", "temp": 16}],
   "exceptions": [{"date": "YYYY-MM-DD", "pods": "*" | [ids], "events": [EVENT…]}]}
  EVENT = {"time": "HH:MM", "action": "on" | "off" | "set", "mode": "heat", "temp": 22, "warm": false}

Which events a day has: an exception for that date, else a vacation (its action once at its start,
nothing else until it ends), else a Czech public holiday's program ("weekend" by default), else
the workday or weekend program.

How it acts: only at an event — the moment it becomes due Mate sends it, once. Between events the
owner's hand wins: whatever he set stays until the next event. An event with "warm" is about
having the temperature BY that time: it is sent earlier, by how long the unit takes to warm the
room, learned from its own history (°C per hour while heating, default 2 °C/h, 15–180 min).

The high tariff still applies (sensibo.tariff_tick): a scheduled start in the high tariff is cut
or lowered by the tariff rule and given back with the low tariff, to the scheduled state.

The car: with its rule on, a unit that is off is switched on when the car drives towards home and
is within N km — once per drive.
"""
import json
import logging
from datetime import date, datetime, timedelta, timezone

import db_reader

log = logging.getLogger("climate_plan")

DEFAULT_RATE = 2.0             # °C per hour a room warms when nothing is learned yet
_REST = timedelta(minutes=45)       # off at least this long, a start warms the room again
_WARM_MAX = timedelta(minutes=90)
_BREAK = timedelta(minutes=10)      # readings come every two minutes
_warm_cache = {}
_LEAD_MIN, _LEAD_MAX = 15, 180


# ── Czech public holidays ────────────────────────────────────────────────────────────────────────

def easter(y: int) -> date:
    """Western Easter Sunday (Anonymous Gregorian algorithm)."""
    a, b, c = y % 19, y // 100, y % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = (h + l - 7 * m + 114) % 31 + 1
    return date(y, month, day)


def cz_holidays(y: int) -> dict:
    e = easter(y)
    fixed = {(1, 1): "Nový rok", (5, 1): "Svátek práce", (5, 8): "Den vítězství",
             (7, 5): "Cyril a Metoděj", (7, 6): "Jan Hus", (9, 28): "Den české státnosti",
             (10, 28): "Vznik ČSR", (11, 17): "Den boje za svobodu", (12, 24): "Štědrý den",
             (12, 25): "1. svátek vánoční", (12, 26): "2. svátek vánoční"}
    out = {date(y, m, d): n for (m, d), n in fixed.items()}
    out[e - timedelta(days=2)] = "Velký pátek"
    out[e + timedelta(days=1)] = "Velikonoční pondělí"
    return out


def holiday_name(d: date):
    return cz_holidays(d.year).get(d)


# ── the plan ─────────────────────────────────────────────────────────────────────────────────────

def plans() -> dict:
    try:
        p = json.loads(db_reader.get_setting("climate_plans", "") or "{}")
    except ValueError:
        p = {}
    p.setdefault("units", {})
    p.setdefault("vacations", [])
    p.setdefault("exceptions", [])
    return p


def save(p: dict) -> None:
    db_reader.set_setting("climate_plans", json.dumps(p, ensure_ascii=False))


def _for_pod(entry_pods, pod_id) -> bool:
    return entry_pods in (None, "*") or (isinstance(entry_pods, list) and pod_id in entry_pods)


def vacation_on(d: date, pod_id: str, p: dict):
    for v in p.get("vacations") or []:
        try:
            if date.fromisoformat(v["from"]) <= d <= date.fromisoformat(v["to"]) and _for_pod(v.get("pods"), pod_id):
                return v
        except (KeyError, ValueError):
            continue
    return None


def day_events(d: date, pod_id: str, p: dict) -> tuple[str, list]:
    """(what kind of day, its events) for one unit."""
    for x in p.get("exceptions") or []:
        if x.get("date") == d.isoformat() and _for_pod(x.get("pods"), pod_id):
            return "exception", list(x.get("events") or [])
    v = vacation_on(d, pod_id, p)
    if v:
        first = date.fromisoformat(v["from"])
        ev = {"time": "00:00", "action": v.get("action") or "off", "temp": v.get("temp"), "mode": v.get("mode") or "heat"}
        return "vacation", ([ev] if d == first else [])
    u = (p.get("units") or {}).get(pod_id) or {}
    progs = u.get("programs") or {}
    if holiday_name(d):
        h = progs.get("holiday", "weekend")
        return "holiday", list(progs.get("weekend") or []) if h == "weekend" else list(h or [])
    kind = "weekend" if d.weekday() >= 5 else "workday"
    return kind, list(progs.get(kind) or [])


def _minutes(hm: str) -> int:
    h, m = str(hm).split(":")
    return int(h) * 60 + int(m)


def due_events(now_local: datetime, pod_id: str, p: dict, lead_min=None, look_back_h: int = 6) -> list[dict]:
    """Events of yesterday/today whose send time (time − warm-up lead) lies in the last
    `look_back_h` hours, each with a key unique to its day. Pure."""
    out = []
    tz = now_local.tzinfo
    for off in (-1, 0, 1):
        d = (now_local + timedelta(days=off)).date()
        _kind, evs = day_events(d, pod_id, p)
        base = datetime(d.year, d.month, d.day, tzinfo=tz)
        for i, ev in enumerate(evs):
            try:
                at = base + timedelta(minutes=_minutes(ev["time"]))
            except (KeyError, ValueError):
                continue
            send = at
            if ev.get("warm") and ev.get("action") in ("on", "set") and lead_min:
                send = at - timedelta(minutes=lead_min(ev))
            if now_local - timedelta(hours=look_back_h) < send <= now_local:
                out.append({**ev, "key": f"{d.isoformat()}#{i}#{ev.get('time')}", "send": send, "at": at})
    return sorted(out, key=lambda e: e["send"])


def upcoming(now_local: datetime, pod_id: str, p: dict, hours: int = 48) -> list[dict]:
    """The unit's events in the next `hours` (planned time, kind of day), for the page. Pure."""
    out = []
    tz = now_local.tzinfo
    for off in range(0, hours // 24 + 2):
        d = (now_local + timedelta(days=off)).date()
        kind, evs = day_events(d, pod_id, p)
        base = datetime(d.year, d.month, d.day, tzinfo=tz)
        for ev in evs:
            try:
                at = base + timedelta(minutes=_minutes(ev["time"]))
            except (KeyError, ValueError):
                continue
            if now_local < at <= now_local + timedelta(hours=hours):
                out.append({**ev, "at": at, "kind": kind, "holiday": holiday_name(d)})
    return sorted(out, key=lambda e: e["at"])


# ── learning how fast a room warms ───────────────────────────────────────────────────────────────

def fit_rate(samples: list[tuple[float, float]], outside_now):
    """°C/h at today's outside temperature from (rate, outside °C) pairs: a straight line when
    there are enough of them spread over at least 3 °C, else their median. Pure."""
    if len(samples) < 3:
        return DEFAULT_RATE
    rates = sorted(r for r, _ in samples)
    med = rates[len(rates) // 2]
    pts = [(o, r) for r, o in samples if o is not None]
    if outside_now is None or len(pts) < 6 or max(o for o, _ in pts) - min(o for o, _ in pts) < 3:
        return med
    n = len(pts)
    mx = sum(o for o, _ in pts) / n
    my = sum(r for _, r in pts) / n
    sxx = sum((o - mx) ** 2 for o, _ in pts)
    b = sum((o - mx) * (r - my) for o, r in pts) / sxx if sxx else 0.0
    est = my + b * (outside_now - mx)
    return max(0.2, min(15.0, est))


def warm_ups(pts: list[dict]) -> list[tuple]:
    """[(start, °C/h)] of the times a room was really being warmed, from the readings of its unit
    (sensibo.history). Pure. One begins when the unit starts heating after at least _REST off, or when the
    set temperature goes up by a degree or more, with the room below it; it ends when the room is there,
    the unit stops, the set temperature changes, the readings break off, or after _WARM_MAX. A unit that
    merely HOLDS a room somewhat below its set temperature is not warming it: counted as it was until
    29/12/2026, it taught 0.2 °C/h, and a start three hours ahead."""
    out, start, off_since, prev = [], None, None, None

    def close(end):
        hours = (end["t"] - start["t"]).total_seconds() / 3600
        rise = end["temp_c"] - start["temp_c"]
        if hours >= 0.15 and rise >= 0.3 and rise / hours < 15:
            out.append((start["t"], rise / hours))
    for p in pts:
        if p.get("temp_c") is None:
            continue
        heating = bool(p["on"]) and p.get("mode") == "heat" and p.get("target_c") is not None
        broken = prev is not None and p["t"] - prev["t"] > _BREAK
        if start is not None:
            if broken or not heating or abs(p["target_c"] - start["target_c"]) >= 0.5:
                close(prev)
                start = None
            elif p["temp_c"] >= p["target_c"] - 0.2 or p["t"] - start["t"] >= _WARM_MAX:
                close(p)
                start = None
        if start is None and heating and prev is not None and not broken and p["temp_c"] < p["target_c"] - 0.5:
            rested = not prev["on"] and off_since is not None and p["t"] - off_since >= _REST
            raised = prev["on"] and prev.get("target_c") is not None and p["target_c"] - prev["target_c"] >= 1
            if rested or raised:
                start = p
        if p["on"]:
            off_since = None
        elif off_since is None or broken:
            off_since = p["t"]
        prev = p
    if start is not None and prev["t"] - start["t"] >= timedelta(minutes=30):       # still going on
        close(prev)
    return out


def warm_samples(pod_id: str, days: int = 42) -> list[tuple]:
    """[(°C/h, outside °C or None)] of the room's warm-ups; read again at most once an hour."""
    import ac_model
    import sensibo
    end = datetime.now(timezone.utc)
    key = (db_reader.DB_PATH, pod_id, days)
    if key in _warm_cache and end - _warm_cache[key][0] < timedelta(hours=1):
        return _warm_cache[key][1]
    h = sensibo.history(end - timedelta(days=days), end).get(pod_id) or {}
    ups = warm_ups(h.get("points") or [])
    hourly = ac_model._hourly_outside(end - timedelta(days=days), end) if ups else {}
    out = [(r, ac_model._outside_at(t, hourly)) for t, r in ups]
    _warm_cache[key] = (end, out)
    return out


def warm_rate(pod_id: str, days: int = 42, outside_now=None) -> float:
    """°C per hour the room warms at the given outside temperature, from its own warm-ups: colder outside,
    slower warm-up, so the start comes earlier. DEFAULT_RATE without enough of them."""
    return fit_rate(warm_samples(pod_id, days), outside_now)


def outside_now():
    """The latest outside temperature Mate has (the car's spot, from Open-Meteo), or None."""
    st = db_reader.get_latest_status() or {}
    return st.get("outside_temp")


def lead_minutes(ev: dict, temp_now, rate: float) -> int:
    """Minutes before the event the unit should start so the room is at the event's temperature."""
    target = ev.get("temp")
    if target is None or temp_now is None or temp_now >= target:
        return _LEAD_MIN
    return int(max(_LEAD_MIN, min(_LEAD_MAX, (target - temp_now) / max(rate, 0.1) * 60)))


# ── acting ───────────────────────────────────────────────────────────────────────────────────────

def _state_for(ev: dict) -> dict:
    a = ev.get("action")
    if a == "off":
        return {"on": False}
    st = {"on": True}
    if ev.get("mode"):
        st["mode"] = ev["mode"]
    if ev.get("temp") is not None:
        st["targetTemperature"] = int(round(float(ev["temp"])))
    return st


def _applied() -> dict:
    try:
        return json.loads(db_reader.get_setting("climate_plan_applied", "") or "{}")
    except ValueError:
        return {}


def apply_event(pod_id: str, ev: dict, room: str) -> str:
    """Send one event; when the high-tariff rule holds the unit, the event becomes what the low
    tariff gives back (the unit stays cut or lowered until then)."""
    import sensibo
    st = _state_for(ev)
    saved = sensibo._saved()
    if pod_id in saved and st.get("on"):
        before = {"on": True}
        if "targetTemperature" in st:
            before["targetTemperature"] = st["targetTemperature"]
        saved[pod_id]["before"] = before
        db_reader.set_setting("sensibo_tariff_saved", json.dumps(saved))
        return f"{room}: {ev['time']} {ev['action']} (after the high tariff)"
    if pod_id in saved:
        saved.pop(pod_id, None)
        db_reader.set_setting("sensibo_tariff_saved", json.dumps(saved))
    sensibo.set_state(pod_id, **st)
    return f"{room}: {ev['time']} {ev['action']}" + (f" {st.get('targetTemperature')} °C" if "targetTemperature" in st else "")


def tick(now_local=None, pods_now=None) -> list[str]:
    import sensibo
    p = plans()
    tz = db_reader._local_tz()
    now_local = now_local or datetime.now(tz)
    ps = {x["id"]: x for x in (pods_now if pods_now is not None else (sensibo.last().get("pods") or []))}
    applied = _applied()
    done = []
    for pod_id, u in (p.get("units") or {}).items():
        if not u.get("enabled") or pod_id not in ps:
            continue
        pod = ps[pod_id]
        rate = None

        def lead(ev):
            nonlocal rate
            if rate is None:
                try:
                    rate = warm_rate(pod_id, outside_now=outside_now())
                except Exception:  # noqa: BLE001
                    rate = DEFAULT_RATE
            return lead_minutes(ev, pod.get("temp_c"), rate)
        fresh = [ev for ev in due_events(now_local, pod_id, p, lead) if ev["key"] not in (applied.get(pod_id) or [])]
        if not fresh:
            continue
        # Several due at once (Mate was off, or the plan was just switched on): only the latest
        # counts — sending the 06:00 "on" after the 09:00 "off" would undo the plan.
        ev = fresh[-1]
        try:
            done.append(apply_event(pod_id, ev, pod["room"]))
        except Exception as e:  # noqa: BLE001
            log.warning("climate_plan: %s %s failed: %s", pod["room"], ev["key"], e)
            continue
        applied.setdefault(pod_id, []).extend(x["key"] for x in fresh)
        applied[pod_id] = applied[pod_id][-60:]
    done += car_tick(p, ps, now_local, applied)
    db_reader.set_setting("climate_plan_applied", json.dumps(applied))
    if done:
        db_reader.set_setting("sensibo_tariff_last", now_local.strftime("%d.%m. %H:%M") + " → " + "; ".join(done))
    return done


# ── the car coming home ──────────────────────────────────────────────────────────────────────────

def _home():
    db = db_reader._get()
    rows = db.execute("SELECT latitude, longitude FROM charges WHERE location_type = 'HOME' "
                      "AND latitude IS NOT NULL AND longitude IS NOT NULL").fetchall()
    if not rows:
        return None
    return (sum(r[0] for r in rows) / len(rows), sum(r[1] for r in rows) / len(rows))


def approaching(prev_km, now_km, speed_kmh, km_limit) -> bool:
    """Driving, within the distance, and closer than at the last look. Pure."""
    return (now_km is not None and prev_km is not None and (speed_kmh or 0) > 5
            and now_km <= km_limit and now_km < prev_km - 0.05 and now_km > 0.3)


def car_tick(p, ps, now_local, applied) -> list[str]:
    # The car rule stands on its own: ticking it is enough, the unit needs no plan of times for it.
    rules = {pid: (u.get("car") or {}) for pid, u in (p.get("units") or {}).items()
             if (u.get("car") or {}).get("enabled")}
    if not rules:
        return []
    home = _home()
    st = db_reader.get_latest_status() or {}
    if not home or st.get("latitude") is None:
        return []
    km = db_reader._haversine_km(home[0], home[1], st["latitude"], st["longitude"])
    try:
        prev = float(db_reader.get_setting("climate_plan_car_km", "") or "nan")
    except ValueError:
        prev = float("nan")
    db_reader.set_setting("climate_plan_car_km", f"{km:.3f}")
    prev = None if prev != prev else prev
    done = []
    if km > 1.0:
        # a drive away from home re-arms the rule for the next way back
        if km > max(r.get("km") or 10 for r in rules.values()) + 2:
            applied.pop("_car_today", None)
    for pid, r in rules.items():
        pod = ps.get(pid)
        if not pod or pod["on"] or pid in (applied.get("_car_today") or []):
            continue
        if approaching(prev, km, st.get("speed_kmh"), float(r.get("km") or 10)):
            import sensibo
            sensibo.set_state(pid, on=True, mode=r.get("mode") or "heat",
                              **({"targetTemperature": int(r["temp"])} if r.get("temp") else {}))
            applied.setdefault("_car_today", []).append(pid)
            done.append(f"{pod['room']}: on, the car is {km:.1f} km from home")
    return done
