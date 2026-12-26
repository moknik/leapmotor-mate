"""Charge for the departure, and warm the car from the grid before it (fork add-on).

Setting `departure` (JSON):
  {"enabled": true, "target_soc": 80, "workday": "07:00", "weekend": "", "holiday": "weekend",
   "precondition": {"enabled": true, "minutes": 20, "below_c": 8, "cool_above_c": 26, "temp": 22,
                    "seats": true, "steering": true}}

Charging: with the car at home on the home charger, Mate works out how long the charge to the target
takes (the kWh missing in the pack over the pack power the charger has been giving lately) and puts
that time into the low-tariff windows before the departure, as LATE as possible — the pack is
warm when you leave, and nothing charges earlier than needed. Only when the low tariff is too
short is high-tariff time before the departure added. The charger starts and stops itself on
that plan (nt_charging uses it instead of "every low-tariff window"), and stops at the target.

Warming: `minutes` before the departure, with the car at home on the cable and the outside below
`below_c` (or above `cool_above_c` for cooling), Mate starts the car's one-touch preparation —
climate at `temp`, the driver's seat and the wheel heated — once per departure, and makes sure the
charger supplies it, so the energy comes from the grid and not from the pack.
"""
import json
import logging
from datetime import datetime, timedelta

import db_reader

log = logging.getLogger("departure")

DEFAULT = {"enabled": False, "target_soc": 80, "workday": "", "weekend": "", "holiday": "weekend",
           "once": [],                # [{"at": "YYYY-MM-DDTHH:MM", "target": 100, "warm": true, "start": "04:00"}, …]: one-off
                                      # departures; "start" (optional) = charge from then, whatever the plan
           "weekly": [],              # [{"day": 1, "at": "04:50", "target": 100, "warm": true, "start": ""}, …]: a weekday
                                      # (0 = Monday) with a departure of its own instead of the workday/weekend one
           "pause_until": "",         # YYYY-MM-DD: holidays — no regular departure up to and including this day
           "precondition": {"enabled": False, "minutes": 20, "below_c": 8, "cool_above_c": 26, "temp": 22,
                            "seats": True, "steering": True}}
_DEFAULT_PACK_KW = 2.3
_MARGIN = 1.15
_FULL_SPARE_H = 1.0                   # ready this much sooner when the target is 100 %: the last per cent are slow


def settings() -> dict:
    try:
        s = json.loads(db_reader.get_setting("departure", "") or "{}")
    except ValueError:
        s = {}
    out = json.loads(json.dumps(DEFAULT))
    out.update({k: v for k, v in s.items() if k in DEFAULT and k != "precondition"})
    out["precondition"].update((s.get("precondition") or {}))
    import addons
    out["enabled"] = bool(out["enabled"]) and addons.on("smart_charging")
    return out


def _hm(s):
    try:
        h, m = str(s).split(":")
        h, m = int(h), int(m)
        return (h, m) if 0 <= h < 24 and 0 <= m < 60 else None
    except (ValueError, AttributeError):
        return None


def onces(s: dict) -> list:
    """The one-off departures as a list (a single one saved before lists is read as one). Pure."""
    o = s.get("once") or []
    return [o] if isinstance(o, dict) else [x for x in o if isinstance(x, dict)]


def _once_next(now_local: datetime, s: dict):
    """(time, entry) of the nearest one-off departure still ahead, else (None, None). Pure."""
    best = (None, None)
    for o in onces(s):
        try:
            at = datetime.fromisoformat(str(o.get("at"))).replace(tzinfo=now_local.tzinfo)
        except (TypeError, ValueError):
            continue
        if at > now_local and (best[0] is None or at < best[0]):
            best = (at, o)
    return best


def once_at(now_local: datetime, s: dict):
    """The nearest one-off departure still ahead, else None. Pure."""
    return _once_next(now_local, s)[0]


def next_departure(now_local: datetime, s: dict):
    """The next departure from now within 8 days, or None — the one-off one when it comes first.
    Pure (holidays from climate_plan)."""
    regular = _next_regular(now_local, s)
    one = once_at(now_local, s)
    if one and (regular is None or one <= regular):
        return one
    return regular


def entry_for(dep, now_local, s) -> dict:
    """The one-off or weekday row this departure comes from, {} for the plain workday/weekend one. Pure."""
    one, entry = _once_next(now_local, s)
    if one and dep == one:
        return entry or {}
    row = _weekly_row(dep.date(), s) if dep else None
    return row if row and _hm(row.get("at")) == (dep.hour, dep.minute) else {}


def _weekly_row(d, s: dict):
    """The weekday's own row, None without one or on a public holiday (that goes by `holiday`)."""
    import climate_plan
    if climate_plan.holiday_name(d):
        return None
    return next((r for r in s.get("weekly") or [] if isinstance(r, dict) and r.get("day") == d.weekday()
                 and _hm(r.get("at"))), None)


def target_for(dep, now_local, s) -> float:
    return float(entry_for(dep, now_local, s).get("target") or s["target_soc"])


def start_for(dep, now_local, s):
    """The owner's own charging start for a one-off or weekday departure (the last such time before
    it), else None. Pure."""
    hm = _hm(entry_for(dep, now_local, s).get("start"))
    if not hm:
        return None
    at = dep.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
    return at if at < dep else at - timedelta(days=1)


def _next_regular(now_local: datetime, s: dict):
    import climate_plan
    for off in range(0, 8):
        d = (now_local + timedelta(days=off)).date()
        if d.isoformat() <= str(s.get("pause_until") or ""):
            continue
        row = _weekly_row(d, s)
        if row:
            hm = _hm(row["at"])
        elif climate_plan.holiday_name(d):
            key = s.get("holiday") or "weekend"
            hm = _hm(s.get("weekend")) if key == "weekend" else _hm(key)
        else:
            hm = _hm(s.get("weekend") if d.weekday() >= 5 else s.get("workday"))
        if not hm:
            continue
        at = datetime(d.year, d.month, d.day, hm[0], hm[1], tzinfo=now_local.tzinfo)
        if at > now_local:
            return at
    return None


def plan_charge(now_local: datetime, departure: datetime, hours_needed: float, windows: list) -> list:
    """Charging intervals before the departure: low-tariff windows filled from the latest backwards,
    then high-tariff time right before the departure if that is not enough. Pure."""
    left = timedelta(hours=max(0.0, hours_needed))
    if left <= timedelta(0):
        return []
    out = []
    for s, e in sorted(windows, key=lambda w: w[1], reverse=True):
        s, e = max(s, now_local), min(e, departure)
        if e <= s or left <= timedelta(0):
            continue
        take = min(left, e - s)
        out.append((e - take, e))
        left -= take
    if left > timedelta(0):                       # not enough low tariff: the last free time before leaving
        cur = departure
        for s, e in sorted(out, key=lambda w: w[1], reverse=True):
            if e < cur and left > timedelta(0):
                take = min(left, cur - e)
                out.append((cur - take, cur))
                left -= take
            cur = min(cur, s)
        if left > timedelta(0) and cur > now_local:
            take = min(left, cur - now_local)
            out.append((cur - take, cur))
    return sorted(out)


def pack_kw_recent() -> float:
    try:
        import charge_study
        segs = [s for s in charge_study.segments(30) if s.get("pack_kw")]
        if segs:
            vals = sorted(s["pack_kw"] for s in segs[-8:])
            return max(0.8, vals[len(vals) // 2])
    except Exception:  # noqa: BLE001
        pass
    return _DEFAULT_PACK_KW


def capacity_kwh() -> float:
    vehicle, _ = db_reader.get_vehicle()
    try:
        return float((vehicle or {}).get("battery_kwh") or 67.1)
    except (TypeError, ValueError):
        return 67.1


def current_plan(now_local=None):
    """{departure, target, soc, need_kwh, hours, intervals} or None when not planning."""
    import home_meter
    import nt_charging
    s = settings()
    if not s["enabled"]:
        return None
    tz = db_reader._local_tz()
    now_local = now_local or datetime.now(tz)
    dep = next_departure(now_local, s)
    if not dep or dep - now_local > timedelta(hours=26):
        return None
    st = db_reader.get_latest_status() or {}
    soc = st.get("soc")
    if soc is None:
        return None
    target = target_for(dep, now_local, s)
    need = max(0.0, (target - float(soc)) / 100.0 * capacity_kwh())
    kw = pack_kw_recent()
    hours = need / kw * _MARGIN + (_FULL_SPARE_H if target >= 100 else 0.0) if need > 0 else 0.0
    stored = home_meter.hdo_days()
    wins = nt_charging.windows(now_local, stored) if stored else []
    margin = timedelta(minutes=1)
    wins = [(a + margin, b - margin) for a, b in wins if b - a > 3 * margin]
    start = start_for(dep, now_local, s)      # the owner's start: straight through to the departure
    ivs = [(start, dep)] if start else plan_charge(now_local, dep, hours, wins)
    held = _held(dep)
    if held:
        ivs = merge(ivs + held) if not start else ivs
    elif float(soc) > target - _WORTH_SOC and not (start and target >= 100):
        ivs = []                              # reached, or so little missing that a start is not worth it
    return {"departure": dep, "target": target, "soc": soc, "need_kwh": need, "pack_kw": kw,
            "hours": hours, "start": start, "intervals": ivs}


# ── a charge that has begun keeps its start ──────────────────────────────────────────────────────
# The plan is worked out again every minute from what is still missing, so its start kept moving a
# little ahead of the running charge: the charger would have been stopped and started all night (46
# times in a simulated one, 26/12/2026). What the charge began with is therefore kept to the target.

_HELD_KEY = "departure_charge_held"
_WORTH_SOC = 1.0


def merge(intervals: list) -> list:
    """Overlapping or touching intervals joined, in order. Pure."""
    out = []
    for a, b in sorted(intervals):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def _held(dep) -> list:
    try:
        h = json.loads(db_reader.get_setting(_HELD_KEY, "") or "{}")
        if h.get("departure") != dep.isoformat():
            return []
        return [(datetime.fromisoformat(a).astimezone(dep.tzinfo), datetime.fromisoformat(b).astimezone(dep.tzinfo))
                for a, b in h["intervals"]]
    except (ValueError, KeyError, TypeError):
        return []


def hold(plan) -> None:
    """The charge of this plan runs: keep its intervals until the target or the departure."""
    if not _held(plan["departure"]):
        db_reader.set_setting(_HELD_KEY, json.dumps(
            {"departure": plan["departure"].isoformat(),
             "intervals": [[a.isoformat(), b.isoformat()] for a, b in plan["intervals"]]}))


def release() -> None:
    if db_reader.get_setting(_HELD_KEY, ""):
        db_reader.set_setting(_HELD_KEY, "")


def should_charge(now_local, plan) -> bool:
    """Inside the plan and below the target. With the owner's own start and a 100 % target the car
    ends the charge itself, and the charger stays on for the warming before the departure."""
    if not plan or not any(a <= now_local < b for a, b in plan["intervals"]):
        return False
    return plan["soc"] < plan["target"] or bool(plan.get("start") and plan["target"] >= 100)


# ── the car's own charge limit for a departure above it ──────────────────────────────────────────

def limit_tick(now_local=None) -> str | None:
    """The car stops at its own charge limit, so a departure target above it raises the limit for
    the last day (from when the plan starts, 26 h before) and gives the old one back after the
    departure — or the everyday target when regular departures are set and it is lower. The rest of the time the car keeps charging to its usual limit."""
    import command_client
    tz = db_reader._local_tz()
    now_local = now_local or datetime.now(tz)
    raised = db_reader.get_setting("departure_limit_raised", "")
    try:
        raised = json.loads(raised) if raised else None
    except ValueError:
        raised = None
    if raised:
        if datetime.fromisoformat(raised["until"]) <= now_local:
            back = int(raised["before"])
            s = settings()
            if s["enabled"] and any(_hm(s.get(k)) for k in ("workday", "weekend", "holiday")) or s["enabled"] and s["weekly"]:
                back = min(back, int(s["target_soc"]))      # the everyday target, once there is one
            ok, msg = command_client.set_charge_limit(back)
            db_reader.log_command(f"departure limit back to {back} %", "ok" if ok else f"failed: {msg}")
            if ok:
                db_reader.set_setting("departure_limit_raised", "")
                return f"limit back to {back} %"
        return None
    plan = current_plan(now_local)
    if not plan or plan["target"] <= 0:
        return None
    cur = (command_client.get_charge_plan() or {}).get("charge_limit_percent")
    if cur is None or int(cur) >= plan["target"]:
        return None
    ok, msg = command_client.set_charge_limit(int(plan["target"]))
    db_reader.log_command(f"departure limit {cur} → {int(plan['target'])} %", "ok" if ok else f"failed: {msg}")
    if ok:
        db_reader.set_setting("departure_limit_raised", json.dumps(
            {"before": int(cur), "until": (plan["departure"] + timedelta(minutes=30)).isoformat()}))
        return f"limit {cur} → {int(plan['target'])} %"
    return f"limit failed: {msg}"


# ── warming before the departure ─────────────────────────────────────────────────────────────────

def precondition_tick(now_local=None) -> str | None:
    import nt_charging
    s = settings()
    p = s["precondition"]
    tz = db_reader._local_tz()
    now_local = now_local or datetime.now(tz)
    dep = next_departure(now_local, s)
    forced = bool(dep and entry_for(dep, now_local, s).get("warm"))
    if not (s["enabled"] and (p.get("enabled") or forced)):
        return None
    if not dep:
        return None
    start = dep - timedelta(minutes=int(p.get("minutes") or 20))
    key = dep.isoformat()
    if not (start <= now_local < dep) or db_reader.get_setting("departure_warmed", "") == key:
        return None
    st = db_reader.get_latest_status() or {}
    if not (nt_charging._at_home(st) and st.get("cable_connected")):
        db_reader.set_setting("departure_warmed", key)
        return "not at home on the cable: no warming"
    t = st.get("outside_temp")
    if t is None:
        return None
    if t < float(p.get("below_c", 8)) or (forced and t <= float(p.get("cool_above_c", 26))):
        preset = "heat"
    elif t > float(p.get("cool_above_c", 26)):
        preset = "cool"
    else:
        db_reader.set_setting("departure_warmed", key)
        return f"{t:.0f} °C outside: no warming needed"
    import command_client
    seats = {"driver": "heat"} if (preset == "heat" and p.get("seats")) else None
    bundle = command_client.build_prepare_bundle(ac_preset=preset, ac_temperature=p.get("temp"),
                                                 seats=seats, steering=bool(preset == "heat" and p.get("steering")))
    try:
        import ev_charger
        if ev_charger.enabled() and ev_charger.configured() and \
                not ev_charger.charging((ev_charger.last().get("parsed") or {}).get("state")):
            ev_charger.start()                 # the charger supplies the warming, not the pack
    except Exception as e:  # noqa: BLE001
        log.warning("departure: charger start for warming failed: %s", e)
    ok, msg = command_client.prepare_car_now(bundle)
    db_reader.log_command(f"departure warming {preset} {p.get('temp')} °C", "ok" if ok else f"failed: {msg}")
    db_reader.set_setting("departure_warmed", key)
    db_reader.set_setting("departure_last", now_local.strftime("%d.%m. %H:%M") + f" → {preset} ({t:.0f} °C venku)"
                          + ("" if ok else f" ✗ {msg}"))
    return f"warming {preset}" if ok else f"warming failed: {msg}"
