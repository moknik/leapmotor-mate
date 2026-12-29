"""How much the air conditioning draws: a learned model and calibration tests (fork add-on).

The home meter sees the whole house once a quarter hour; Sensibo sees whether each unit runs but not
what it draws. Two ways to learn each unit's running power (kW):

1. Regression over the history. Each quarter hour's house energy (the car taken out) is fitted as
   a base load per four-hour band of the day, plus a heating term on the outside temperature
   (degrees below 18 °C), plus, for every unit, its running power times the share of the quarter
   hour it ran. Least squares, refitted daily over the last six weeks; R² and the number of days
   show how much it can be trusted. It gets better as heating days accumulate.

2. Calibration tests. Once a day per unit, in the low tariff, between 10:00 and 15:30, with the car
   not charging and the unit heating, Mate switches the unit off for the next full quarter hour
   (about 20–30 minutes in all) and gives its state back after. When the meter data arrives (ČEZ is
   8–9 hours late) the quarter hour before is compared with the one it was off: the difference is
   one measurement of that unit's power. Their median takes over from the regression once there
   are three.

A unit does not draw the same all the time: an inverter works harder the further the room is from what
was asked for, and the colder it is outside. So the power above is the unit's power in its USUAL
conditions, and each quarter hour gets a load factor (`load`), 1 in those conditions. A calibration test
is divided by the factor of its own quarter hour before the median is taken.

The estimate of a quarter hour is then Σ unit kW × load × share it ran × ¼ h, never more than what the
house drew.
"""
import json
import logging
import math
from datetime import datetime, timedelta, timezone

import db_reader

log = logging.getLogger("ac_model")

BANDS_H = 4                      # base load per 4-hour band of the day
DAYS = 42
_MIN_SLOTS = 96 * 5              # at least ~5 days of quarter hours with Sensibo readings
_RIDGE = 1e-3
_table_ready_for = None
CAL_FROM, CAL_TO = (10, 0), (15, 30)
GAP_GAIN = 0.2                   # load per °C the room is further from the set one than usual, until fitted
_GAP_GAINS = (0.0, 0.1, 0.2, 0.3, 0.4, 0.5)
_LOAD_MIN, _LOAD_MAX = 0.3, 2.0


# ── maths (pure) ─────────────────────────────────────────────────────────────────────────────────

def solve(a: list[list[float]], b: list[float]) -> list[float] | None:
    """Gaussian elimination with partial pivoting; None when singular."""
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for c in range(n):
        p = max(range(c, n), key=lambda r: abs(m[r][c]))
        if abs(m[p][c]) < 1e-12:
            return None
        m[c], m[p] = m[p], m[c]
        for r in range(n):
            if r != c and m[r][c]:
                f = m[r][c] / m[c][c]
                for k in range(c, n + 1):
                    m[r][k] -= f * m[c][k]
    return [m[i][n] / m[i][i] for i in range(n)]


def fit(rows: list[tuple[list[float], float]]):
    """Ordinary least squares (tiny ridge) on (features, y). Returns (coefficients, R²) or None."""
    if not rows:
        return None
    k = len(rows[0][0])
    xtx = [[0.0] * k for _ in range(k)]
    xty = [0.0] * k
    for x, y in rows:
        for i in range(k):
            xty[i] += x[i] * y
            for j in range(k):
                xtx[i][j] += x[i] * x[j]
    for i in range(k):
        xtx[i][i] += _RIDGE * len(rows)
    beta = solve(xtx, xty)
    if beta is None:
        return None
    ys = [y for _, y in rows]
    mean = sum(ys) / len(ys)
    ss_tot = sum((y - mean) ** 2 for y in ys) or 1e-9
    ss_res = sum((y - sum(b * xi for b, xi in zip(beta, x))) ** 2 for x, y in rows)
    return beta, 1 - ss_res / ss_tot


def distances(cond: dict, outside):
    """(gap, lift) of a unit's quarter hour in °C: how far the room is from the set temperature, and how far
    the set temperature is from outside, both in the direction the unit works. None where it is not known,
    or the mode has no temperature to reach (fan, dry, auto)."""
    sign = {"heat": 1, "cool": -1}.get(cond.get("mode"))
    if sign is None or cond.get("target") is None:
        return None, None
    gap = None if cond.get("room") is None else sign * (cond["target"] - cond["room"])
    return gap, None if outside is None else max(2.0, sign * (cond["target"] - outside))


def load(gap, lift, ref: dict | None, gain: float) -> float:
    """How hard the unit works against its usual (`ref`: its mean gap and lift): 1 is as usual."""
    ref, out = ref or {}, 1.0
    if gap is not None and ref.get("gap") is not None:
        out *= max(0.0, 1.0 + gain * (gap - ref["gap"]))
    if lift is not None and ref.get("lift"):
        out *= lift / ref["lift"]
    return min(_LOAD_MAX, max(_LOAD_MIN, out))


def usual(by_pod: dict, hourly: dict) -> dict:
    """{pod: {"gap", "lift"}}: each unit's means over the quarter hours it ran."""
    acc = {}
    for t, units in by_pod.items():
        for p, c in units.items():
            if c["on"]:
                for k, v in zip(("gap", "lift"), distances(c, _outside_at(t, hourly))):
                    if v is not None:
                        acc.setdefault(p, {}).setdefault(k, []).append(v)
    return {p: {k: round(sum(v) / len(v), 2) for k, v in d.items()} for p, d in acc.items()}


def features(local_dt: datetime, hdd: float, on_by_pod: dict, pods: list[str]) -> list[float]:
    band = [0.0] * (24 // BANDS_H)
    band[local_dt.hour // BANDS_H] = 1.0
    return band + [hdd] + [on_by_pod.get(p, 0.0) for p in pods]


def median(vals):
    v = sorted(vals)
    if not v:
        return None
    n = len(v)
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2


# ── data ─────────────────────────────────────────────────────────────────────────────────────────

def _hourly_outside(start_utc, end_utc) -> dict:
    """{hour (UTC, floored): °C} from Mate's positions (the car's spot, mostly home)."""
    db = db_reader._get()
    rows = db.execute("SELECT recorded_at, outside_temp FROM positions WHERE outside_temp IS NOT NULL "
                      "AND recorded_at >= ? AND recorded_at < ?", (start_utc.isoformat(), end_utc.isoformat())).fetchall()
    acc = {}
    for ts, t in rows:
        try:
            dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        except ValueError:
            continue
        dt = (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).replace(minute=0, second=0, microsecond=0)
        acc.setdefault(dt, []).append(t)
    return {k: sum(v) / len(v) for k, v in acc.items()}


def _outside_at(slot, hourly):
    h = slot.replace(minute=0, second=0, microsecond=0)
    for d in (0, -1, 1, -2, 2):
        t = hourly.get(h + timedelta(hours=d))
        if t is not None:
            return t
    return None


def _hdd_for(slot, hourly) -> float:
    t = _outside_at(slot, hourly)
    return 0.0 if t is None else max(0.0, 18.0 - t)


def dataset(days: int = DAYS):
    """([(local time, heating degrees, {pod: (share it ran, gap, lift)}, kWh without the car)], pods, usual)."""
    import home_meter
    import sensibo
    tz = db_reader._local_tz()
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=days)
    first = sensibo.first_sample_at()
    if not first:
        return [], [], {}
    start = max(start, first)
    meter = home_meter.profile(start, end)
    car = home_meter.car_profile(start, end)
    by_pod = sensibo.conditions_by_pod(start, end)
    pods = sorted({p for v in by_pod.values() for p in v})
    hourly = _hourly_outside(start, end)
    rows = []
    for t, kw in meter.items():
        if t not in by_pod:
            continue
        kwh = kw * 0.25
        rest = kwh - min(car.get(t, 0.0), kwh)
        units = {p: (c["on"], *distances(c, _outside_at(t, hourly))) for p, c in by_pod[t].items()}
        rows.append((t.astimezone(tz), _hdd_for(t, hourly), units, rest))
    return rows, pods, usual(by_pod, hourly)


# ── the model ────────────────────────────────────────────────────────────────────────────────────

def refit() -> dict:
    data, pods, ref = dataset()
    out = {"fitted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "slots": len(data),
           "days": round(len(data) / 96, 1), "pods": {}, "r2": None, "ref": ref, "gap_gain": GAP_GAIN}
    if len(data) >= _MIN_SLOTS and pods:
        best = None
        for gain in _GAP_GAINS:                        # the one that explains the house best
            res = fit([(features(lt, hdd, {p: on * load(gap, lift, ref.get(p), gain)
                                           for p, (on, gap, lift) in units.items()}, pods), y)
                       for lt, hdd, units, y in data])
            if res and (best is None or res[1] > best[1]):
                best = (*res, gain)
        if best:
            beta, r2, out["gap_gain"] = best
            nb = 24 // BANDS_H
            out["r2"] = round(r2, 3)
            out["base_kwh"] = [round(b, 4) for b in beta[:nb]]
            out["hdd_kwh"] = round(beta[nb], 5)
            for p, b in zip(pods, beta[nb + 1:]):
                out["pods"][p] = {"reg_kw": round(max(0.0, b * 4), 3)}
    db_reader.set_setting("ac_model", json.dumps(out))
    return out


def model() -> dict:
    try:
        m = json.loads(db_reader.get_setting("ac_model", "") or "{}")
    except ValueError:
        m = {}
    cal = calibrations()
    ref, gain = m.get("ref") or {}, m.get("gap_gain", GAP_GAIN)
    for pod in {c["pod_id"] for c in cal if c["status"] == "done"}:
        vals = [c["delta_kw"] / load(c["gap_c"], c["lift_c"], ref.get(pod), gain)
                for c in cal if c["pod_id"] == pod and c["status"] == "done" and c["delta_kw"] is not None]
        pm = m.setdefault("pods", {}).setdefault(pod, {})
        pm["cal_n"] = len(vals)
        pm["cal_kw"] = round(median(vals), 3) if vals else None
        if len(vals) >= 2:
            s = sorted(vals)
            q1, q3 = s[len(s) // 4], s[(3 * len(s)) // 4]
            pm["cal_spread"] = round((q3 - q1) / (abs(pm["cal_kw"]) or 1), 2)
    for pod, pm in (m.get("pods") or {}).items():
        if (pm.get("cal_n") or 0) >= 3 and pm.get("cal_kw") is not None:
            pm["kw"], pm["source"] = max(0.0, pm["cal_kw"]), "calibration"
        elif pm.get("reg_kw") is not None and m.get("r2") is not None:
            pm["kw"], pm["source"] = pm["reg_kw"], "regression"
        else:
            pm["kw"], pm["source"] = None, None
    return m


def maybe_refit() -> None:
    try:
        m = json.loads(db_reader.get_setting("ac_model", "") or "{}")
        last = datetime.fromisoformat(m["fitted_at"]) if m.get("fitted_at") else None
    except (ValueError, KeyError):
        last = None
    if last is None or "ref" not in m or datetime.now(timezone.utc) - last > timedelta(hours=20):
        try:
            refit()
        except Exception as e:  # noqa: BLE001
            log.warning("ac_model refit failed: %s", e)


def estimate_slots(start_utc, end_utc, meter: dict, car: dict):
    """{slot: kWh of the AC} from the model, or None when no unit has a learned power yet."""
    import sensibo
    m = model()
    kw = {p: v.get("kw") for p, v in (m.get("pods") or {}).items() if v.get("kw") is not None}
    if not kw:
        return None
    by_pod = sensibo.conditions_by_pod(start_utc, end_utc)
    hourly = _hourly_outside(start_utc - timedelta(hours=2), end_utc + timedelta(hours=2))
    ref, gain = m.get("ref") or {}, m.get("gap_gain", GAP_GAIN)
    out = {}
    for t, units in by_pod.items():
        if t not in meter:
            continue
        kwh = meter[t] * 0.25
        rest = kwh - min(car.get(t, 0.0), kwh)
        out[t] = min(max(rest, 0.0), sum(
            kw[p] * c["on"] * load(*distances(c, _outside_at(t, hourly)), ref.get(p), gain) * 0.25
            for p, c in units.items() if p in kw))
    return out


# ── calibration tests ────────────────────────────────────────────────────────────────────────────

def _ensure(db):
    global _table_ready_for
    if _table_ready_for == db_reader.DB_PATH:
        return
    db.execute("""CREATE TABLE IF NOT EXISTS ac_calibration (
        id        INTEGER PRIMARY KEY,
        pod_id    TEXT, room TEXT,
        off_at    TEXT,              -- UTC ISO when Mate switched it off
        q_before  TEXT,              -- start of the quarter hour before (unit running)
        q_off     TEXT,              -- start of the quarter hour it was off
        restore   TEXT,              -- what to give back: JSON {on, targetTemperature}
        restored  INTEGER DEFAULT 0,
        before_kwh REAL, off_kwh REAL, delta_kw REAL,
        status    TEXT,              -- running / waiting_data / done / void
        gap_c REAL, lift_c REAL      -- the unit's distances in the quarter hour before (see distances)
    )""")
    have = {r[1] for r in db.execute("PRAGMA table_info(ac_calibration)").fetchall()}
    for col in ("gap_c", "lift_c"):
        if col not in have:
            db.execute(f"ALTER TABLE ac_calibration ADD COLUMN {col} REAL")
    db.commit()
    _table_ready_for = db_reader.DB_PATH


def _rw():
    db = db_reader._conn_rw()
    _ensure(db)
    return db


def calibration_enabled() -> bool:
    return db_reader.get_setting("ac_calibration_enabled", "0") == "1"


def calibrations(limit: int = 200) -> list[dict]:
    db = _rw()
    try:
        db.row_factory = None
        rows = db.execute("SELECT id, pod_id, room, off_at, q_before, q_off, restore, restored, before_kwh, "
                          "off_kwh, delta_kw, status, gap_c, lift_c FROM ac_calibration ORDER BY id DESC LIMIT ?",
                          (limit,)).fetchall()
    finally:
        db.close()
    keys = ("id", "pod_id", "room", "off_at", "q_before", "q_off", "restore", "restored", "before_kwh",
            "off_kwh", "delta_kw", "status", "gap_c", "lift_c")
    return [dict(zip(keys, r)) for r in rows]


def _distances_before(c: dict) -> dict:
    """The columns gap_c and lift_c of a test, from the readings of the quarter hour before it."""
    import sensibo
    qb = datetime.fromisoformat(c["q_before"].replace("Z", "+00:00"))
    cond = sensibo.conditions_by_pod(qb, qb + timedelta(minutes=15)).get(qb, {}).get(c["pod_id"])
    gap, lift = distances(cond, _outside_at(qb, _hourly_outside(qb - timedelta(hours=2), qb + timedelta(hours=3)))) \
        if cond else (None, None)
    return {"gap_c": gap, "lift_c": lift}


def _quarter_ceil(dt):
    q = dt.replace(minute=dt.minute - dt.minute % 15, second=0, microsecond=0)
    return q if q == dt else q + timedelta(minutes=15)


def _iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def calibration_tick(now_utc=None, pods_now=None) -> list[str]:
    """Start a test when one is due, end the running one at the end of its quarter hour, and
    evaluate the ones whose meter data has arrived."""
    import nt_charging
    import home_meter
    import sensibo
    now_utc = now_utc or datetime.now(timezone.utc)
    tz = db_reader._local_tz()
    local = now_utc.astimezone(tz)
    ps = {p["id"]: p for p in (pods_now if pods_now is not None else (sensibo.last().get("pods") or []))}
    done = []
    tests = calibrations(50)
    # 1. end a running test once its quarter hour is over, and make sure the unit really came back:
    #    on 25/12/2026 a test ended as "restored" with the unit still off. So the unit is switched
    #    back on and the test stays "restoring" until a reading shows it running; the command is
    #    repeated up to five times.
    for c in tests:
        if c["status"] not in ("running", "restoring"):
            continue
        q_off = datetime.fromisoformat(c["q_off"].replace("Z", "+00:00"))
        if now_utc < q_off + timedelta(minutes=15):
            continue
        p = ps.get(c["pod_id"])
        back = json.loads(c["restore"] or "{}")
        tries = int(c["restored"] or 0)
        if p is None:
            continue                                   # no fresh reading of it: next round
        if c["status"] == "restoring" and p["on"]:
            _update(c["id"], status="waiting_data")
            _note(local, f"{c['room']}: back on after the test")
            done.append(f"{c['room']}: back on")
            continue
        if c["status"] == "running" and p["on"]:
            _update(c["id"], status="waiting_data", restored=1)
            _note(local, f"{c['room']}: test over (was switched on by hand)")
            done.append(f"{c['room']}: test over (changed by hand, left alone)")
            continue
        if tries >= 5:
            _update(c["id"], status="void")
            _note(local, f"{c['room']}: could not be switched back on after the test — check it")
            done.append(f"{c['room']}: restore failed")
            continue
        try:
            sensibo.set_state(c["pod_id"], on=True, **({"targetTemperature": back["targetTemperature"]}
                                                       if back.get("targetTemperature") is not None else {}))
            done.append(f"{c['room']}: test over, switching back on")
        except Exception as e:  # noqa: BLE001
            log.warning("ac_model: switching %s back on failed: %s", c["room"], e)
            done.append(f"{c['room']}: switch-on failed ({e})")
        _update(c["id"], restored=tries + 1, status="restoring")
    # 2. evaluate tests whose meter data arrived; first the ones measured on the portal's zeros for
    #    hours it had not published (home_meter.drop_unpublished) are opened again
    for c in tests:
        if c["status"] == "done" and c["before_kwh"] == 0 and c["off_kwh"] == 0:
            _update(c["id"], status="waiting_data", before_kwh=None, off_kwh=None, delta_kw=None)
            c["status"] = "waiting_data"
        elif c["status"] == "done" and c["gap_c"] is None and c["lift_c"] is None and c["q_before"]:
            d = _distances_before(c)                   # measured before these were kept
            if any(v is not None for v in d.values()):
                _update(c["id"], **d)
    for c in tests:
        if c["status"] != "waiting_data":
            continue
        qb = datetime.fromisoformat(c["q_before"].replace("Z", "+00:00"))
        qo = datetime.fromisoformat(c["q_off"].replace("Z", "+00:00"))
        meter = home_meter.profile(qb, qo + timedelta(minutes=15))
        if qb not in meter or qo not in meter or not (meter[qb] or meter[qo]):
            if now_utc - qo > timedelta(days=3):
                _update(c["id"], status="void")
            continue
        car = home_meter.car_profile(qb, qo + timedelta(minutes=15))
        if car.get(qb) or car.get(qo):                 # the car's kilowatts would drown the unit's
            _update(c["id"], status="void")
            continue
        b, o = meter[qb] * 0.25, meter[qo] * 0.25
        _update(c["id"], before_kwh=round(b, 4), off_kwh=round(o, 4), delta_kw=round((b - o) * 4, 3), status="done",
                **_distances_before(c))
        done.append(f"{c['room']}: measured {(b - o) * 4:.2f} kW")
    # 3. start a new test when due
    if not calibration_enabled() or any(c["status"] in ("running", "restoring") for c in tests):
        return done
    if not ((CAL_FROM <= (local.hour, local.minute) <= CAL_TO)):
        return done
    stored = home_meter.hdo_days()
    q_off = _quarter_ceil(now_utc + timedelta(minutes=3))
    end_local = (q_off + timedelta(minutes=15)).astimezone(tz)
    if not stored or not (nt_charging.in_window(local, stored) and nt_charging.in_window(end_local, stored)):
        return done
    try:
        import ev_charger
        if ev_charger.charging((ev_charger.last().get("parsed") or {}).get("state")):
            return done
    except Exception:  # noqa: BLE001
        pass
    today = local.date().isoformat()
    tested_today = {c["pod_id"] for c in tests
                    if c["off_at"] and datetime.fromisoformat(c["off_at"].replace("Z", "+00:00")).astimezone(tz).date().isoformat() == today}
    saved = sensibo._saved()
    for pod_id, p in ps.items():
        if pod_id in tested_today or pod_id in saved or not p["on"] or p["mode"] != "heat":
            continue
        # The last full quarter hour before the switch-off, with the unit running.
        q_before = now_utc.replace(minute=now_utc.minute - now_utc.minute % 15, second=0, microsecond=0) \
            - timedelta(minutes=15)
        sensibo.set_state(pod_id, on=False)
        db = _rw()
        try:
            db.execute("INSERT INTO ac_calibration (pod_id, room, off_at, q_before, q_off, restore, status) "
                       "VALUES (?, ?, ?, ?, ?, ?, 'running')",
                       (pod_id, p["room"], _iso(now_utc), _iso(q_before), _iso(q_off),
                        json.dumps({"on": True, "targetTemperature": p["target_c"]})))
            db.commit()
        finally:
            db.close()
        db_reader.set_setting("sensibo_tariff_last",
                              local.strftime("%d.%m. %H:%M") + f" → {p['room']}: calibration test (off for one quarter hour)")
        done.append(f"{p['room']}: test started")
        break                                  # one unit at a time
    return done


def _note(local, text):
    db_reader.set_setting("sensibo_tariff_last", local.strftime("%d.%m. %H:%M") + " → " + text)


def _update(cid, **cols):
    db = _rw()
    try:
        db.execute(f"UPDATE ac_calibration SET {', '.join(k + '=?' for k in cols)} WHERE id=?", (*cols.values(), cid))
        db.commit()
    finally:
        db.close()
