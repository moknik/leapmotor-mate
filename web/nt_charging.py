"""Charge only in the low tariff (fork add-on, uses home_meter's switching times).

While the switch is on and the car stands at home with the cable in, Mate keeps the car's charging
schedule (cmd 190) set to the CURRENT or NEXT low-tariff interval, trimmed by a minute at each end:
the car itself starts a minute after the low tariff switches on and stops a minute before the high
tariff comes. Contiguous intervals (22:40–24:00 + 00:00–02:00) are one window.

The command is sent ahead of the change, not at it: when one window has ended, the next is written
straight away, so a late cloud never lets the car charge into the high tariff. A schedule already
set to the wanted window is not written again (remembered in a setting, so ~5 commands a day on a
D45d). Away from home the schedule is switched off once, so public charging is not held back; the
same when the switch is turned off. The charge limit and the car's other schedule flags are kept.
"""
import logging
import threading
import time
from datetime import datetime, timedelta

import db_reader
import home_meter

log = logging.getLogger("nt_charging")

_MARGIN = timedelta(minutes=1)
_MIN_WINDOW = timedelta(minutes=10)
_TICK_S = 60

_lock = threading.Lock()
_bg_started = False


def enabled() -> bool:
    import addons
    return db_reader.get_setting("nt_charging_enabled", "0") == "1" and addons.on("smart_charging")


def windows(now_local: datetime, stored: dict) -> list[tuple[datetime, datetime]]:
    """Low-tariff windows (local, aware) from yesterday to the day after tomorrow, contiguous ones
    merged. Days without a stored schedule borrow the same weekday's (home_meter.nt_schedule_for)."""
    tz = now_local.tzinfo
    raw = []
    for off in range(-1, 3):
        d = (now_local + timedelta(days=off)).date()
        ivs, _ = home_meter.nt_schedule_for(d, stored)
        base = datetime(d.year, d.month, d.day, tzinfo=tz)
        for a, b in ivs:
            s = base + timedelta(minutes=home_meter._minutes(a))
            e = base + timedelta(minutes=home_meter._minutes(b))
            if e > s:
                raw.append((s, e))
    raw.sort()
    merged = []
    for s, e in raw:
        if merged and s <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return merged


def wanted_window(now_local: datetime, stored: dict):
    """(start "HH:MM", end "HH:MM") the car's schedule should hold now: the window we are in, else
    the next one; trimmed by _MARGIN at both ends. None when no schedule is known."""
    for s, e in windows(now_local, stored):
        if e - s < _MIN_WINDOW + 2 * _MARGIN:
            continue
        if e - _MARGIN <= now_local:
            continue
        return (s + _MARGIN).strftime("%H:%M"), (e - _MARGIN).strftime("%H:%M")
    return None


def _at_home(status: dict) -> bool:
    lat, lon = status.get("latitude"), status.get("longitude")
    db = db_reader._get()
    homes = db.execute("SELECT latitude, longitude FROM charges WHERE location_type = 'HOME' "
                       "AND latitude IS NOT NULL AND longitude IS NOT NULL").fetchall()
    if not homes or lat is None or lon is None:
        return False
    hlat = sum(h[0] for h in homes) / len(homes)
    hlon = sum(h[1] for h in homes) / len(homes)
    return db_reader._haversine_km(hlat, hlon, lat, lon) <= home_meter._HOME_RADIUS_KM


def _send(enable: bool, start: str | None, end: str | None) -> tuple[bool, str]:
    import command_client
    cur = command_client.get_charge_schedule() or {}
    soc = int(cur.get("chargesoc") or 100)
    start = start or cur.get("starttime") or "00:00"
    end = end or cur.get("endtime") or "00:00"
    ok, msg = command_client.save_charge_schedule(enabled=enable, soc_limit=soc,
                                                  start_time=start, end_time=end)
    action = f"nt_charging {'on' if enable else 'off'} {start}-{end}"
    try:
        db_reader.log_command(action, "ok" if ok else f"failed: {msg}")
    except Exception:  # noqa: BLE001
        pass
    return bool(ok), str(msg or "")


def _via_charger() -> bool:
    try:
        import ev_charger
        return ev_charger.enabled() and ev_charger.configured()
    except Exception:  # noqa: BLE001
        return False


def in_window(now_local: datetime, stored: dict) -> bool:
    """Whether now lies inside a low-tariff window trimmed by _MARGIN at both ends."""
    return any(s + _MARGIN <= now_local < e - _MARGIN for s, e in windows(now_local, stored))


_limit_seen = {"at": None, "limit": None}


def car_limit_reached(now_local: datetime):
    """The car's own charge limit when the battery already stands at it or less than 1 % below, else
    None. Starting then only wakes the car and leaves a charge of a minute or two in the history
    (25/12/2026). Asked again every ten minutes, so a limit raised during the window still counts."""
    if _limit_seen["at"] and timedelta(0) <= now_local - _limit_seen["at"] < timedelta(minutes=10):
        return _limit_seen["limit"]
    soc = (db_reader.get_latest_status() or {}).get("soc")
    if soc is None:
        return None
    try:
        import command_client
        limit = int((command_client.get_charge_plan() or {}).get("charge_limit_percent"))
    except Exception:  # noqa: BLE001 — unknown limit: start, as before
        return None
    if float(soc) <= limit - 1:
        return None
    _limit_seen.update(at=now_local, limit=limit)
    return limit


def tick_charger(now_local: datetime) -> str:
    """The home charger does it: start a minute into the low tariff, stop a minute before it ends.
    A start is sent once per window, so a car that is full, or a charge the owner stopped, is left
    alone; a stop whenever the charger is still charging outside the window. A charge the owner
    started by hand is left running, whatever the tariff or the plan says."""
    import ev_charger
    p = (ev_charger.last().get("parsed") or {})
    state = p.get("state")
    if state is None:
        return "charger: no reading yet"
    stored = home_meter.hdo_days()
    if not stored:
        return "no switching times"
    plan = None
    try:                           # charging for the departure replaces "every low-tariff window"
        import departure
        plan = departure.current_plan(now_local)
    except Exception as e:  # noqa: BLE001
        log.warning("departure plan failed: %s", e)
    if plan is not None:
        inside = departure.should_charge(now_local, plan)
        if inside:
            departure.hold(plan)
        elif plan["soc"] >= plan["target"]:
            departure.release()
        win = next((a for a, b in plan["intervals"] if a <= now_local < b), None)
    else:
        inside = in_window(now_local, stored)
        win = next((s for s, e in windows(now_local, stored) if s + _MARGIN <= now_local < e - _MARGIN), None)
    if ev_charger.manual_running(state, now_local):
        return "charger: started by hand"
    if inside:
        key = f"start {win.isoformat() if win else ''}"
        if ev_charger.plugged(state) and not ev_charger.charging(state) and state != 201 \
                and db_reader.get_setting("nt_charging_charger_last", "") != key:
            limit = car_limit_reached(now_local)
            if limit is not None:
                if db_reader.get_setting("nt_charging_full_window", "") != key:
                    db_reader.set_setting("nt_charging_full_window", key)
                    db_reader.set_setting("nt_charging_last_action",
                                          f"{now_local.strftime('%d.%m. %H:%M')} → ⏸ limit {limit} %")
                return "charger: car at its limit"
            ev_charger.start_and_wake()
            db_reader.set_setting("nt_charging_charger_last", key)
            db_reader.set_setting("nt_charging_last_action", f"{now_local.strftime('%d.%m. %H:%M')} → ▶ charger")
            db_reader.log_command("nt_charging charger start", "ok")
            return "charger: start"
        return "charger: in window"
    if ev_charger.charging(state):
        ev_charger.stop()
        db_reader.set_setting("nt_charging_charger_last", "stop")
        db_reader.set_setting("nt_charging_last_action", f"{now_local.strftime('%d.%m. %H:%M')} → ■ charger")
        db_reader.log_command("nt_charging charger stop", "ok")
        return "charger: stop"
    return "charger: outside window"


def tick(now_local: datetime | None = None) -> str:
    """One pass. Returns what it did (for the log and tests)."""
    tz = db_reader._local_tz()
    now_local = now_local or datetime.now(tz)
    last = db_reader.get_setting("nt_charging_last", "")
    try:
        import departure
        departure.precondition_tick(now_local)
        departure.limit_tick(now_local)
        dep_on = departure.settings()["enabled"]
    except Exception as e:  # noqa: BLE001
        log.warning("departure warming failed: %s", e)
        dep_on = False
    if (enabled() or dep_on) and _via_charger():
        # The charger runs it now: the car's own schedule must not block it, so switch that off once.
        if last and last != "off":
            ok, _msg = _send(False, None, None)
            if ok:
                db_reader.set_setting("nt_charging_last", "off")
        return tick_charger(now_local)
    if not enabled():
        if last and last != "off":
            ok, msg = _send(False, None, None)
            db_reader.set_setting("nt_charging_last", "off" if ok else last)
            return "switched off" if ok else f"switch-off failed: {msg}"
        return "idle"
    status = db_reader.get_latest_status() or {}
    if not _at_home(status):
        if last and last != "off":
            ok, msg = _send(False, None, None)
            db_reader.set_setting("nt_charging_last", "off" if ok else last)
            return "away: schedule off" if ok else f"away, switch-off failed: {msg}"
        return "away"
    if not status.get("cable_connected"):
        return "no cable"
    want = wanted_window(now_local, home_meter.hdo_days())
    if not want:
        return "no switching times"
    key = f"{want[0]}-{want[1]}"
    if last == key:
        return "up to date"
    ok, msg = _send(True, *want)
    db_reader.set_setting("nt_charging_last", key if ok else last)
    db_reader.set_setting("nt_charging_last_action",
                          f"{now_local.strftime('%d.%m. %H:%M')} → {key}" + ("" if ok else f" ✗ {msg}"))
    log.info("nt_charging: window %s (%s)", key, "ok" if ok else msg)
    return f"set {key}" if ok else f"failed: {msg}"


def start_background() -> None:
    global _bg_started
    with _lock:
        if _bg_started:
            return
        _bg_started = True

    def _loop():
        while True:
            try:
                time.sleep(_TICK_S)
                tick()
            except Exception as e:  # noqa: BLE001
                log.warning("nt_charging tick failed: %s", e)

    threading.Thread(target=_loop, daemon=True).start()
    log.info("nt_charging started (every %ss)", _TICK_S)
