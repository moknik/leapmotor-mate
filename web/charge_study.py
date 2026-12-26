"""15 A or 16 A? A long-running comparison of home charging (fork add-on).

On 25/12/2026 a B10 on the dé charger took 0.9 kW into the pack at 16 A but 2.3 kW at 15 A, with the
same ~3 kW from the socket and a cold pack (11–12 °C, battery heating requested); some days 16 A works
as expected. This module measures it over every charge instead of guessing:

* segments: the charger's readings cut into stretches of one charging current (a change of current
  mid-charge starts a new one), each with the energy from the socket (charger), the energy into the
  pack (the car's own pack voltage × current, from Mate's positions), the pack's coldest cell at the
  start and end, the outside temperature and the SoC;
* the comparison per current and per pack-temperature band: how much of a socket kWh reaches the
  battery, and how fast it charges;
* the same per current and state of charge: the car is said to ask for a warmer pack from about
  78–80 % on, and the 0.9 kW above was measured at 80–81 %. A stretch that passes 78 or 82 % counts
  in each part with its own minutes. The minutes when less than half of the socket's power reached
  the pack are counted too ("weak"), with the SoC they happened at;
* optionally an A/B test: each new charge alternates between 15 A and 16 A, so both get comparable
  conditions (setting `charger_ab_test`).

What goes in neither column is the car's own use while charging: the battery heater, the on-board
charger's loss, the 12 V side. A warm pack charges and drives more efficiently, so heat is not
wasted outright — the comparison shows what each current costs per kWh in the battery.
"""
import logging
from datetime import datetime, timedelta, timezone

import db_reader
import ev_charger

log = logging.getLogger("charge_study")

_GAP = timedelta(minutes=10)
_MIN_SEG = timedelta(minutes=10)
_HOLD = timedelta(minutes=5)
_WEAK_SHARE = 0.5       # less of the socket's power than this in the pack = a weak minute…
_WEAK_AFTER = timedelta(minutes=2)      # …not counted while a charge starts and the car's reading lags
SOC_ZONES = ((None, 78, "< 78 %"), (78, 82, "78–82 %"), (82, None, "≥ 82 %"))
BANDS = ((None, 10, "< 10 °C"), (10, 15, "10–15 °C"), (15, 20, "15–20 °C"), (20, None, "≥ 20 °C"))


def _utc(s):
    dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _charger_rows(since: datetime):
    db = ev_charger._rw()
    try:
        rows = db.execute("SELECT ts, state, power_kw, current_a FROM charger_samples WHERE ts >= ? ORDER BY ts",
                          (since.strftime("%Y-%m-%dT%H:%M:%SZ"),)).fetchall()
    finally:
        db.close()
    return [(_utc(r[0]), r[1], r[2] or 0.0, r[3]) for r in rows]


def cut_segments(rows) -> list[dict]:
    """Stretches of charging at one set current from charger readings (time, state, kW, A). Pure."""
    segs, cur = [], None
    for t, st, kw, amps in rows:
        if not ev_charger.charging(st):
            if cur:
                segs.append(cur)
                cur = None
            continue
        if cur and (amps != cur["current_a"] or t - cur["last"] > _GAP):
            segs.append(cur)
            cur = None
        if cur is None:
            cur = {"start": t, "last": t, "current_a": amps, "pts": []}
        cur["last"] = t
        cur["pts"].append((t, st, kw))
    if cur:
        segs.append(cur)
    out = []
    for s in segs:
        end = s["last"] + timedelta(minutes=1)
        if end - s["start"] < _MIN_SEG:
            continue
        wall = sum(ev_charger.energy_slots(s["pts"], s["start"], end).values())
        out.append({"start": s["start"], "end": end, "current_a": s["current_a"], "wall_kwh": wall,
                    "pts": s["pts"]})
    return out


def _pack(start: datetime, end: datetime) -> dict:
    """Energy into the pack and its temperatures in a window, from Mate's positions."""
    db = db_reader._get()
    rows = db.execute(
        "SELECT recorded_at, charge_voltage_v, charge_current_a, battery_min_temp, outside_temp, soc "
        "FROM positions WHERE recorded_at >= ? AND recorded_at <= ? ORDER BY recorded_at",
        ((start - _HOLD).isoformat(), end.isoformat())).fetchall()
    pts = []
    for r in rows:
        try:
            t = _utc(r[0])
        except ValueError:
            continue
        v, a = r[1], r[2]
        kw = (abs(v * a) / 1000.0) if (v is not None and a is not None and a < 0) else 0.0
        pts.append((t, kw, r[3], r[4], r[5]))
    kwh = 0.0
    for i, (t, kw, *_rest) in enumerate(pts):
        t2 = min(pts[i + 1][0] if i + 1 < len(pts) else end, t + _HOLD, end)
        a = max(t, start)
        if t2 > a:
            kwh += kw * (t2 - a).total_seconds() / 3600.0
    inside = [p for p in pts if p[0] >= start] or pts
    temps = [p[2] for p in inside if p[2] is not None]
    outs = [p[3] for p in inside if p[3] is not None]
    socs = [p[4] for p in inside if p[4] is not None]
    return {"pack_pts": pts, "pack_kwh": kwh, "tmin_start": temps[0] if temps else None, "tmin_end": temps[-1] if temps else None,
            "outside_c": sum(outs) / len(outs) if outs else None,
            "soc_start": socs[0] if socs else None, "soc_end": socs[-1] if socs else None}


def _zone(soc):
    for lo, hi, name in SOC_ZONES:
        if (lo is None or soc >= lo) and (hi is None or soc < hi):
            return name


def by_soc(start: datetime, end: datetime, wall_pts, pack_pts) -> dict:
    """The stretch minute by minute: {"zones": {name: minutes, wall_kwh, pack_kwh, weak_min},
    "weak_min", "weak_soc": (lowest, highest) or None}. A minute without a fresh reading of both the
    charger and the car is left out. Pure."""
    zones, weak = {}, []
    iw = ip = -1
    t = start + timedelta(seconds=30)
    while t < end:
        while iw + 1 < len(wall_pts) and wall_pts[iw + 1][0] <= t:
            iw += 1
        while ip + 1 < len(pack_pts) and pack_pts[ip + 1][0] <= t:
            ip += 1
        w = wall_pts[iw] if iw >= 0 and t - wall_pts[iw][0] <= _HOLD else None
        p = pack_pts[ip] if ip >= 0 and t - pack_pts[ip][0] <= _HOLD else None
        if w and p and p[4] is not None:
            z = zones.setdefault(_zone(p[4]), {"minutes": 0, "wall_kwh": 0.0, "pack_kwh": 0.0, "weak_min": 0})
            z["minutes"] += 1
            z["wall_kwh"] += w[2] / 60.0
            z["pack_kwh"] += p[1] / 60.0
            if t - start > _WEAK_AFTER and w[2] > 0 and p[1] < w[2] * _WEAK_SHARE:
                z["weak_min"] += 1
                weak.append(p[4])
        t += timedelta(minutes=1)
    return {"zones": zones, "weak_min": len(weak), "weak_soc": (min(weak), max(weak)) if weak else None}


def segments(days: int = 90) -> list[dict]:
    since = datetime.now(timezone.utc) - timedelta(days=days)
    out = []
    for s in cut_segments(_charger_rows(since)):
        s.update(_pack(s["start"], s["end"]))
        s.update(by_soc(s["start"], s["end"], s.pop("pts"), s.pop("pack_pts")))
        hours = (s["end"] - s["start"]).total_seconds() / 3600.0
        s["hours"] = hours
        s["pack_kw"] = s["pack_kwh"] / hours if hours else None
        s["wall_kw"] = s["wall_kwh"] / hours if hours else None
        s["share"] = (s["pack_kwh"] / s["wall_kwh"]) if s["wall_kwh"] > 0.05 else None
        out.append(s)
    return out


def _band(t):
    for lo, hi, name in BANDS:
        if (lo is None or (t is not None and t >= lo)) and (hi is None or (t is not None and t < hi)):
            return name
    return "?"


def summary(segs: list[dict]) -> list[dict]:
    """Per (current, pack-temperature band at the start): segments, hours, kWh, share, pack kW."""
    groups = {}
    for s in segs:
        if s["current_a"] is None:
            continue
        key = (int(s["current_a"]), _band(s["tmin_start"]))
        g = groups.setdefault(key, {"current_a": key[0], "band": key[1], "n": 0, "hours": 0.0,
                                    "wall_kwh": 0.0, "pack_kwh": 0.0})
        g["n"] += 1
        g["hours"] += s["hours"]
        g["wall_kwh"] += s["wall_kwh"]
        g["pack_kwh"] += s["pack_kwh"]
    order = [b[2] for b in BANDS] + ["?"]
    out = sorted(groups.values(), key=lambda g: (order.index(g["band"]), g["current_a"]))
    for g in out:
        g["share"] = g["pack_kwh"] / g["wall_kwh"] if g["wall_kwh"] > 0.05 else None
        g["pack_kw"] = g["pack_kwh"] / g["hours"] if g["hours"] else None
    return out


def soc_summary(segs: list[dict]) -> list[dict]:
    """Per (current, state-of-charge zone): stretches, hours, kWh, share, pack kW, weak minutes."""
    groups = {}
    for s in segs:
        if s["current_a"] is None:
            continue
        for zone, z in (s.get("zones") or {}).items():
            g = groups.setdefault((int(s["current_a"]), zone), {
                "current_a": int(s["current_a"]), "zone": zone, "n": 0, "hours": 0.0,
                "wall_kwh": 0.0, "pack_kwh": 0.0, "weak_min": 0})
            g["n"] += 1
            g["hours"] += z["minutes"] / 60.0
            for k in ("wall_kwh", "pack_kwh", "weak_min"):
                g[k] += z[k]
    order = [z[2] for z in SOC_ZONES]
    out = sorted(groups.values(), key=lambda g: (order.index(g["zone"]), g["current_a"]))
    for g in out:
        g["share"] = g["pack_kwh"] / g["wall_kwh"] if g["wall_kwh"] > 0.05 else None
        g["pack_kw"] = g["pack_kwh"] / g["hours"] if g["hours"] else None
    return out


# ── A/B: alternate the current per charge ────────────────────────────────────────────────────────

def ab_enabled() -> bool:
    return db_reader.get_setting("charger_ab_test", "0") == "1"


def on_reading(prev_state, state) -> str | None:
    """Called with each charger reading. When a charge begins (the charger goes to charging after
    not charging) and the A/B test is on, set the other current than last time. Returns what it did."""
    if not ab_enabled() or not ev_charger.charging(state) or ev_charger.charging(prev_state):
        return None
    last = db_reader.get_setting("charger_ab_last", "15")
    nxt = 16 if last == "15" else 15
    try:
        ev_charger.set_current(nxt)
        db_reader.set_setting("charger_ab_last", str(nxt))
        db_reader.log_command(f"charger A/B test {nxt} A", "ok")
        log.info("charge_study: A/B test, this charge at %s A", nxt)
        return f"{nxt} A"
    except Exception as e:  # noqa: BLE001
        log.warning("charge_study: could not set %s A: %s", nxt, e)
        return None
