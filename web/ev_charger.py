"""The home charger "dé EV Charger" (Tuya, local LAN) in Mate — fork add-on.

Data points (from evcc's tuya-depow driver, github.com/evcc-io/evcc charger/tuya-depow.go):
  101 work state: 1xx offline · 100 offline, 101 no vehicle · 2xx vehicle connected: 200 connected,
      201 charge complete, 202 waiting (schedule), 203 waiting (delay), 204 paused · 3xx charging ·
      4xx/5xx faults
  102 metrics JSON {"L1":[V,A,P],"L2":…,"L3":…,"t":temp,"p":power,"d":session s,"e":session kWh},
      all ×0.1 (V, A, kW, °C, s, kWh); pushed about once a minute while charging
  107 current presets "[6, 8, 10, 13, 16]"
  140 start/stop (write-only: true start, false stop)
  150 charging current (A)
  152 installation maximum (A)

While switched on, Mate reads the charger once a minute and keeps every reading (charger_samples).
They give the home meter page the car's real share of each quarter hour (no estimate needed from
the time the charger is read), and every home charge its energy at the wall (ac_energy_kwh — the
figure Mate prices a home charge on), after which the charge is priced again.
"""
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

import db_reader
import tuya_local

log = logging.getLogger("ev_charger")

_POLL_S = 60
_MAX_KW = 11.0                     # the most the charger can give (3 × 16 A)
_HOLD = timedelta(minutes=5)       # a power reading stands for at most this long
_lock = threading.Lock()
_bg_started = False
_table_ready_for = None
_last = {"at": None, "dps": None, "error": None}

STATES = {100: "offline", 101: "no_vehicle", 200: "connected", 201: "complete", 202: "waiting_schedule",
          203: "waiting_delay", 204: "paused"}


def _ensure(db):
    global _table_ready_for
    if _table_ready_for == db_reader.DB_PATH:
        return
    db.execute("""CREATE TABLE IF NOT EXISTS charger_samples (
        ts          TEXT PRIMARY KEY,   -- UTC ISO of the reading
        state       INTEGER,            -- DP 101
        power_kw    REAL,               -- DP 102 p
        session_kwh REAL,               -- DP 102 e
        session_s   REAL,               -- DP 102 d
        current_a   REAL,               -- set current (DP 150)
        metrics     TEXT                -- DP 102 as sent
    )""")
    db.commit()
    _table_ready_for = db_reader.DB_PATH


def _rw():
    db = db_reader._conn_rw()
    _ensure(db)
    return db


# ── settings ─────────────────────────────────────────────────────────────────────────────────────

def enabled() -> bool:
    import addons
    return db_reader.get_setting("charger_enabled", "0") == "1" and addons.on("charger")


def configured() -> bool:
    return bool(db_reader.get_setting("charger_host", "") and db_reader.get_setting("charger_dev_id", "")
                and db_reader.get_setting("charger_local_key", ""))


def device() -> tuya_local.Device:
    return tuya_local.Device(db_reader.get_setting("charger_dev_id", ""),
                             db_reader.get_secret("charger_local_key", ""),
                             db_reader.get_setting("charger_host", ""),
                             db_reader.get_setting("charger_version", "auto") or "auto")


# ── parsing (pure, tested) ───────────────────────────────────────────────────────────────────────

def parse(dps: dict) -> dict:
    """The data points as numbers: state, power kW, session kWh/s, per-phase V/A/kW, current, presets."""
    out = {"state": None, "power_kw": None, "session_kwh": None, "session_s": None, "temp_c": None,
           "phases": [], "current_a": None, "presets": [], "max_a": None}
    try:
        out["state"] = int(dps.get("101")) if dps.get("101") is not None else None
    except (TypeError, ValueError):
        pass
    m = dps.get("102")
    if isinstance(m, str):
        try:
            m = json.loads(m)
        except ValueError:
            m = None
    if isinstance(m, dict):
        def f(v):
            try:
                return float(v) / 10.0
            except (TypeError, ValueError):
                return None
        out["power_kw"], out["session_kwh"] = f(m.get("p")), f(m.get("e"))
        out["session_s"], out["temp_c"] = f(m.get("d")), f(m.get("t"))
        for ph in ("L1", "L2", "L3"):
            v = m.get(ph)
            if isinstance(v, list) and len(v) >= 3:
                out["phases"].append({"phase": ph, "v": f(v[0]), "a": f(v[1]), "kw": f(v[2])})
    for k, key in (("current_a", "150"), ("max_a", "152")):
        try:
            out[k] = float(dps.get(key)) if dps.get(key) is not None else None
        except (TypeError, ValueError):
            pass
    p = dps.get("107")
    try:
        out["presets"] = [int(x) for x in (json.loads(p) if isinstance(p, str) else (p or []))]
    except (ValueError, TypeError):
        out["presets"] = []
    return out


def charging(state) -> bool:
    return state is not None and state // 100 == 3


def plugged(state) -> bool:
    return state is not None and state // 100 in (2, 3)


def energy_slots(samples: list[tuple[datetime, int, float]], start: datetime, end: datetime) -> dict:
    """{slot start: kWh} from readings (time, state, kW): each reading holds until the next, at most
    _HOLD; only while the state says charging."""
    from home_meter import _floor_slot, SLOT
    out = {}
    pts = sorted(samples)
    for i, (t, st, kw) in enumerate(pts):
        if not charging(st) or not kw:
            continue
        t2 = min(pts[i + 1][0] if i + 1 < len(pts) else t + _HOLD, t + _HOLD, end)
        cur = max(t, start)
        while cur < t2:
            slot = _floor_slot(cur)
            nxt = min(t2, slot + SLOT)
            out[slot] = out.get(slot, 0.0) + kw * (nxt - cur).total_seconds() / 3600.0
            cur = nxt
    return out


# ── storage and reading ──────────────────────────────────────────────────────────────────────────

def store_sample(now: datetime, dps: dict) -> dict:
    p = parse(dps)
    db = _rw()
    try:
        db.execute("INSERT OR REPLACE INTO charger_samples (ts, state, power_kw, session_kwh, session_s, "
                   "current_a, metrics) VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), p["state"], p["power_kw"],
                    p["session_kwh"], p["session_s"], p["current_a"],
                    dps.get("102") if isinstance(dps.get("102"), str) else json.dumps(dps.get("102"))))
        db.commit()
    finally:
        db.close()
    return p


def samples(start_utc: datetime, end_utc: datetime) -> list:
    db = _rw()
    try:
        rows = db.execute("SELECT ts, state, power_kw, session_kwh FROM charger_samples "
                          "WHERE ts >= ? AND ts < ? ORDER BY ts",
                          ((start_utc - _HOLD).strftime("%Y-%m-%dT%H:%M:%SZ"),
                           end_utc.strftime("%Y-%m-%dT%H:%M:%SZ"))).fetchall()
    finally:
        db.close()
    return [(datetime.fromisoformat(r[0].replace("Z", "+00:00")), r[1], r[2], r[3]) for r in rows]


def first_sample_at():
    db = _rw()
    try:
        r = db.execute("SELECT MIN(ts) FROM charger_samples").fetchone()
    finally:
        db.close()
    return datetime.fromisoformat(r[0].replace("Z", "+00:00")) if r and r[0] else None


def car_slots(start_utc: datetime, end_utc: datetime) -> dict:
    """The car's kWh per quarter hour measured by the charger in the window."""
    return energy_slots([(t, s, p) for t, s, p, _ in samples(start_utc, end_utc)], start_utc, end_utc)


def counter_delta(rows: list, start: datetime):
    """kWh the session counter gained from `start` on, from readings (time, state, kW, kWh). Pure.

    The counter runs from the moment the cable goes in, over every pause, so a charge is what it
    GAINED: on 25/12/2026 the third charge of one session was billed the 43 kWh of all three. A
    counter that falls has started a new session, from zero."""
    base, gained = None, 0.0
    for t, st, _kw, e in rows:
        if e is None or not plugged(st):
            continue
        if t < start:
            base = e
            continue
        if base is None:
            # No reading from before: all of it only if it can have come since the start.
            hours = (t - start).total_seconds() / 3600.0
            base = 0.0 if e <= _MAX_KW * hours + 0.1 else e
        gained += e - base if e >= base else e
        base = e
    return gained


def wall_energy(start_utc: datetime, end_utc: datetime):
    """kWh the charger delivered between two instants: what its session counter gained, or the
    integral of its power readings where that is more. None without readings."""
    rows = samples(start_utc, end_utc + timedelta(minutes=2))
    if not rows:
        return None
    integral = sum(energy_slots([(t, s, p) for t, s, p, _ in rows], start_utc, end_utc).values())
    best = max(counter_delta(rows, start_utc), integral)
    return round(best, 3) if best > 0 else None


def last():
    return dict(_last)


# ── commands (from the owner's buttons, or the low-tariff automation) ───────────────────────────

def start(current_a=None) -> dict:
    """Start charging. The charger's start flag is write-only and evcc's driver sends the current
    with it; a bare start after a pause left a B10 waiting (state 200) on 25/12/2026, so the
    current goes along: the one asked for, else the one the charger last reported."""
    if not current_a:
        current_a = (_last.get("parsed") or {}).get("current_a") or 16
    return device().set({"140": True, "150": int(current_a)})


_WAKE_AFTER_S = 45


def wake_car_if_idle(delay_s: float = _WAKE_AFTER_S) -> str:
    """After a start: a B10 that the charger paused falls asleep and does not take the current back
    by itself (25/12/2026: the charger stood at 200 "connected" until the car was woken). So when
    the charger still is not charging after `delay_s`, the car is woken with a command that changes
    nothing — its own charge limit sent again — and it asks for the current."""
    time.sleep(delay_s)
    try:
        p = poll_once()
    except Exception as e:  # noqa: BLE001
        return f"no reading: {e}"
    if charging(p.get("state")) or not plugged(p.get("state")) or p.get("state") == 201:
        return "charging" if charging(p.get("state")) else "not plugged or complete"
    try:
        import command_client
        plan = command_client.get_charge_plan() or {}
        limit = plan.get("charge_limit_percent")
        if not limit:
            return "car limit unknown"
        ok, msg = command_client.set_charge_limit(int(limit))
        db_reader.log_command(f"charger wake car (limit {limit} %)", "ok" if ok else f"failed: {msg}")
        log.info("ev_charger: woke the car to take the current (%s)", "ok" if ok else msg)
        return "woke the car" if ok else f"wake failed: {msg}"
    except Exception as e:  # noqa: BLE001
        log.warning("ev_charger: waking the car failed: %s", e)
        return f"wake failed: {e}"


def start_and_wake(current_a=None) -> dict:
    """Start, then make sure the car takes the current (wake_car_if_idle, in the background)."""
    res = start(current_a)
    threading.Thread(target=wake_car_if_idle, daemon=True).start()
    return res


def stop() -> dict:
    return device().set({"140": False})


_MANUAL_KEY = "charger_manual_start"
_MANUAL_GRACE = timedelta(minutes=10)     # for the car to wake up and take the current


def start_by_hand() -> dict:
    """The owner's own start: it goes before the low tariff and the departure plan until they stop
    it, the charge ends or the cable comes out (manual_running)."""
    db_reader.set_setting(_MANUAL_KEY, datetime.now(timezone.utc).isoformat())
    try:
        return start_and_wake()
    except Exception:
        db_reader.set_setting(_MANUAL_KEY, "")
        raise


def stop_by_hand() -> dict:
    db_reader.set_setting(_MANUAL_KEY, "")
    return stop()


def manual_running(state, now=None) -> bool:
    """Whether a charge the owner started is still theirs; forgets it once it is over."""
    since = db_reader.get_setting(_MANUAL_KEY, "")
    if not since:
        return False
    if charging(state):
        return True
    age = (now or datetime.now(timezone.utc)) - _aware(since)
    if plugged(state) and state != 201 and age < _MANUAL_GRACE:
        return True
    db_reader.set_setting(_MANUAL_KEY, "")
    return False


def set_current(a: int) -> dict:
    return device().set({"150": int(a)})


# ── background ───────────────────────────────────────────────────────────────────────────────────

def poll_once(now=None) -> dict:
    now = now or datetime.now(timezone.utc)
    dev = device()
    try:
        dps = dev.status()
        if dev.version != db_reader.get_setting("charger_version", ""):
            db_reader.set_setting("charger_version", dev.version)
        prev = (_last.get("parsed") or {}).get("state")
        p = store_sample(now, dps)
        _last.update(at=now, dps=dps, error=None, parsed=p)
        try:                       # the 15 A / 16 A comparison picks the current of a new charge
            import charge_study
            charge_study.on_reading(prev, p.get("state"))
        except Exception as e:  # noqa: BLE001
            log.debug("charge_study skipped: %s", e)
        return p
    except Exception as e:  # noqa: BLE001
        _last.update(at=now, error=str(e)[:200])
        raise


def _aware(s) -> datetime:
    d = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def attach_wall_energy() -> int:
    """Give recent finished home charges without a wall figure the charger's energy, and price them
    again. Returns how many were updated."""
    first = first_sample_at()
    if not first:
        return 0
    db = db_reader._get()
    rows = db.execute(
        "SELECT id, started_at, ended_at, location_type FROM charges WHERE ended_at IS NOT NULL "
        "AND ac_energy_kwh IS NULL AND charge_type = 'AC' AND merged_into_id IS NULL AND started_at >= ? "
        "AND ended_at >= ?", (first.isoformat(),
                              (datetime.now(timezone.utc) - timedelta(days=3)).isoformat())).fetchall()
    n = 0
    for r in rows:
        kwh = wall_energy(_aware(r["started_at"]), _aware(r["ended_at"]))
        if not kwh or kwh < 0.2:
            continue
        w = db_reader._conn_rw()
        try:
            w.execute("UPDATE charges SET ac_energy_kwh = ? WHERE id = ?", (kwh, r["id"]))
            w.commit()
        finally:
            w.close()
        # Charged on our own charger: it is a home charge, priced on the wall energy.
        db_reader.update_charge_type(r["id"], "HOME")
        n += 1
        log.info("ev_charger: charge %s gets %.2f kWh from the charger", r["id"], kwh)
    return n


def recount_wall_energy() -> int:
    """Once: charges stored with the whole session's energy (see counter_delta) get their own, and
    their price again. Only a figure that is too high is touched, and a price the owner typed stays
    (update_charge_type). Returns how many changed."""
    first = first_sample_at()
    if not first or db_reader.get_setting("charger_energy_recounted", "") == "1":
        return 0
    rows = db_reader._get().execute(
        "SELECT id, started_at, ended_at, ac_energy_kwh FROM charges WHERE ended_at IS NOT NULL "
        "AND ac_energy_kwh > 0 AND charge_type = 'AC' AND location_type = 'HOME' "
        "AND merged_into_id IS NULL AND started_at >= ?", (first.isoformat(),)).fetchall()
    n = 0
    for r in rows:
        kwh = wall_energy(_aware(r["started_at"]), _aware(r["ended_at"]))
        if not kwh or r["ac_energy_kwh"] - kwh < 0.05:
            continue
        w = db_reader._conn_rw()
        try:
            w.execute("UPDATE charges SET ac_energy_kwh = ? WHERE id = ?",
                      (kwh if kwh >= 0.2 else None, r["id"]))
            w.commit()
        finally:
            w.close()
        db_reader.update_charge_type(r["id"], "HOME")
        n += 1
        log.info("ev_charger: charge %s recounted, %.2f -> %.2f kWh", r["id"], r["ac_energy_kwh"], kwh)
    db_reader.set_setting("charger_energy_recounted", "1")
    return n


def start_background() -> None:
    global _bg_started
    with _lock:
        if _bg_started:
            return
        _bg_started = True

    def _loop():
        while True:
            time.sleep(_POLL_S)
            if not (enabled() and configured()):
                continue
            try:
                poll_once()
                recount_wall_energy()
                attach_wall_energy()
            except Exception as e:  # noqa: BLE001
                log.debug("ev_charger poll failed: %s", e)

    threading.Thread(target=_loop, daemon=True).start()
    log.info("ev_charger polling started (every %ss)", _POLL_S)
