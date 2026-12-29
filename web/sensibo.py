"""Home air conditioning through Sensibo (fork add-on): data, control, heating by the tariff.

Sensibo's public API (https://home.sensibo.com/api/v2, the owner's API key from
home.sensibo.com/me/api):
  GET  /users/me/pods?fields=id,room,acState,measurements,connectionStatus,remoteCapabilities
  POST /pods/{id}/acStates   {"acState": {…the whole state…}}

Mate reads every unit every two minutes and keeps the readings (sensibo_samples): room temperature
and humidity, whether the AC runs, its mode, target, fan. They feed the home meter page (the AC's
estimated share of each quarter hour) and the tariff automation:

Heating by the tariff, per unit: "off" switches a heating unit off for the high tariff, "setback"
lowers its target by N °C; when the low tariff comes back the unit gets back the state it had —
unless the owner changed it in the meantime, which Mate then leaves alone. The change is made a
minute before the high tariff and undone a minute after the low tariff switches on (the same
windows as the car's charging, from the ČEZ switching times).
"""
import json
import logging
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

import db_reader

log = logging.getLogger("sensibo")

API = "https://home.sensibo.com/api/v2"
_TIMEOUT_S = 20
_POLL_S = 120
_FIELDS = "id,room,acState,measurements,connectionStatus,remoteCapabilities"
MODES = ("heat", "cool", "fan", "dry", "auto")

_lock = threading.Lock()
_bg_started = False
_table_ready_for = None
_last = {"at": None, "pods": [], "error": None}


class SensiboError(Exception):
    pass


# ── storage ──────────────────────────────────────────────────────────────────────────────────────

def _ensure(db):
    global _table_ready_for
    if _table_ready_for == db_reader.DB_PATH:
        return
    db.execute("""CREATE TABLE IF NOT EXISTS sensibo_samples (
        ts        TEXT,              -- UTC ISO of the reading
        pod_id    TEXT,
        room      TEXT,
        ac_on     INTEGER,
        mode      TEXT,
        target_c  REAL,
        fan       TEXT,
        temp_c    REAL,              -- room temperature measured by the Sensibo
        humidity  REAL,
        PRIMARY KEY (ts, pod_id)
    )""")
    db.commit()
    _table_ready_for = db_reader.DB_PATH


def _rw():
    db = db_reader._conn_rw()
    _ensure(db)
    return db


# ── API ──────────────────────────────────────────────────────────────────────────────────────────

def enabled() -> bool:
    import addons
    return db_reader.get_setting("sensibo_enabled", "0") == "1" and addons.on("climate")


def _key() -> str:
    return db_reader.get_secret("sensibo_api_key", "")


def _call(method: str, path: str, body=None, params=None):
    key = _key()
    if not key:
        raise SensiboError("no API key")
    qs = urllib.parse.urlencode({**(params or {}), "apiKey": key})
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"{API}{path}?{qs}", data=data, method=method,
                                 headers={"Content-Type": "application/json", "Accept": "application/json",
                                          "User-Agent": "leapmotor-mate"})
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as r:
            j = json.load(r)
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = json.load(e).get("reason") or ""
        except Exception:  # noqa: BLE001
            pass
        raise SensiboError(f"HTTP {e.code} {detail}".strip())
    except Exception as e:  # noqa: BLE001
        raise SensiboError(str(e))
    if isinstance(j, dict) and j.get("status") not in (None, "success"):
        raise SensiboError(str(j.get("reason") or j.get("status")))
    return j.get("result") if isinstance(j, dict) else j


def parse_pod(p: dict) -> dict:
    """One unit as Mate uses it. Pure."""
    st = p.get("acState") or {}
    m = p.get("measurements") or {}
    caps = ((p.get("remoteCapabilities") or {}).get("modes") or {})
    return {
        "id": p.get("id"), "room": (p.get("room") or {}).get("name") or p.get("id"),
        "online": (p.get("connectionStatus") or {}).get("isAlive"),
        "on": bool(st.get("on")), "mode": st.get("mode"), "target_c": st.get("targetTemperature"),
        "unit": st.get("temperatureUnit") or "C", "fan": st.get("fanLevel"), "swing": st.get("swing"),
        "temp_c": m.get("temperature"), "humidity": m.get("humidity"),
        "modes": list(caps.keys()) or list(MODES),
        "fans": (caps.get(st.get("mode") or "") or {}).get("fanLevels") or [],
        "temps": ((caps.get(st.get("mode") or "") or {}).get("temperatures") or {}).get("C", {}).get("values") or [],
        "state": st,
    }


def pods() -> list[dict]:
    return [parse_pod(p) for p in (_call("GET", "/users/me/pods", params={"fields": _FIELDS}) or [])]


def set_state(pod_id: str, **changes) -> dict:
    """Change some of a unit's settings; the rest of its state is sent back as it is."""
    cur = next((p for p in (_last.get("pods") or []) if p["id"] == pod_id), None)
    if cur is None:
        cur = next((p for p in pods() if p["id"] == pod_id), None)
    if cur is None:
        raise SensiboError(f"unknown unit {pod_id}")
    state = {k: v for k, v in (cur.get("state") or {}).items()
             if k in ("on", "mode", "targetTemperature", "temperatureUnit", "fanLevel", "swing", "horizontalSwing", "light")}
    state.update(changes)
    res = _call("POST", f"/pods/{urllib.parse.quote(pod_id)}/acStates", body={"acState": state})
    try:
        db_reader.log_command(f"sensibo {cur.get('room')} {json.dumps(changes, ensure_ascii=False)}", "ok")
    except Exception:  # noqa: BLE001
        pass
    return res or {}


# ── polling ──────────────────────────────────────────────────────────────────────────────────────

def poll_once(now=None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    try:
        ps = pods()
    except Exception as e:  # noqa: BLE001
        _last.update(at=now, error=str(e)[:200])
        raise
    db = _rw()
    try:
        ts = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        db.executemany("INSERT OR REPLACE INTO sensibo_samples (ts, pod_id, room, ac_on, mode, target_c, fan, "
                       "temp_c, humidity) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       [(ts, p["id"], p["room"], int(p["on"]), p["mode"], p["target_c"], p["fan"],
                         p["temp_c"], p["humidity"]) for p in ps])
        db.commit()
    finally:
        db.close()
    _last.update(at=now, pods=ps, error=None)
    return ps


def last():
    return dict(_last)


def on_slots(start_utc, end_utc) -> dict:
    """{slot start UTC: number of units running} from the readings (each holds 5 minutes)."""
    from datetime import timedelta
    from home_meter import _floor_slot
    db = _rw()
    try:
        rows = db.execute("SELECT ts, pod_id, ac_on FROM sensibo_samples WHERE ts >= ? AND ts < ? ORDER BY ts",
                          ((start_utc - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                           end_utc.strftime("%Y-%m-%dT%H:%M:%SZ"))).fetchall()
    finally:
        db.close()
    seen = {}
    for ts, pod, on in rows:
        t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        for dt in (0, 5):
            slot = _floor_slot(t + timedelta(minutes=dt))
            if start_utc <= slot < end_utc:
                seen.setdefault(slot, {})[pod] = max(seen.get(slot, {}).get(pod, 0), on or 0)
    return {k: sum(v.values()) for k, v in seen.items()}


def conditions_by_pod(start_utc, end_utc) -> dict:
    """{slot start UTC: {pod_id: {"on": share of the quarter hour it ran, 0–1, "target", "room": °C while
    it ran (None when it did not), "mode"}}} from the readings."""
    from home_meter import _floor_slot
    db = _rw()
    try:
        rows = db.execute("SELECT ts, pod_id, ac_on, mode, target_c, temp_c FROM sensibo_samples "
                          "WHERE ts >= ? AND ts < ? ORDER BY ts",
                          (start_utc.strftime("%Y-%m-%dT%H:%M:%SZ"), end_utc.strftime("%Y-%m-%dT%H:%M:%SZ"))).fetchall()
    finally:
        db.close()
    acc = {}
    for ts, pod, on, mode, target, room in rows:
        slot = _floor_slot(datetime.fromisoformat(ts.replace("Z", "+00:00")))
        a = acc.setdefault(slot, {}).setdefault(pod, {"n": 0, "on": 0, "target": [], "room": [], "mode": None})
        a["n"] += 1
        if on:
            a["on"] += 1
            a["mode"] = mode
            if target is not None and room is not None:
                a["target"].append(target)
                a["room"].append(room)

    def avg(v):
        return sum(v) / len(v) if v else None
    return {s: {p: {"on": a["on"] / a["n"], "target": avg(a["target"]), "room": avg(a["room"]), "mode": a["mode"]}
                for p, a in v.items()} for s, v in acc.items()}


def on_fraction_by_pod(start_utc, end_utc) -> dict:
    """{slot start UTC: {pod_id: share of the quarter hour it ran, 0–1}} from the readings."""
    return {s: {p: c["on"] for p, c in v.items()} for s, v in conditions_by_pod(start_utc, end_utc).items()}


def history(start_utc, end_utc, bucket_min: int = 0) -> dict:
    """{pod_id: {"room", "points": [{t, on, mode, target_c, temp_c, humidity}]}} of the window.
    With bucket_min the readings are averaged per bucket (temperature, humidity, target) and `on`
    becomes the share of readings with the unit running — for weeks and months."""
    db = _rw()
    try:
        rows = db.execute("SELECT ts, pod_id, room, ac_on, mode, target_c, temp_c, humidity FROM sensibo_samples "
                          "WHERE ts >= ? AND ts < ? ORDER BY ts",
                          (start_utc.strftime("%Y-%m-%dT%H:%M:%SZ"), end_utc.strftime("%Y-%m-%dT%H:%M:%SZ"))).fetchall()
    finally:
        db.close()
    out = {}
    for ts, pod, room, on, mode, target, temp, hum in rows:
        t = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if bucket_min:
            t = t.replace(minute=t.minute - t.minute % bucket_min if bucket_min < 60 else 0, second=0)
            if bucket_min >= 60:
                t = t.replace(hour=t.hour - t.hour % (bucket_min // 60))
        d = out.setdefault(pod, {"room": room, "points": {}})
        d["room"] = room or d["room"]
        b = d["points"].setdefault(t, {"t": t, "n": 0, "on": 0.0, "mode": mode, "target": [], "temp": [], "hum": []})
        b["n"] += 1
        b["on"] += 1 if on else 0
        b["mode"] = mode or b["mode"]
        if target is not None and on:
            b["target"].append(target)
        if temp is not None:
            b["temp"].append(temp)
        if hum is not None:
            b["hum"].append(hum)
    for d in out.values():
        pts = []
        for b in sorted(d["points"].values(), key=lambda x: x["t"]):
            avg = (lambda v: sum(v) / len(v) if v else None)
            pts.append({"t": b["t"], "on": b["on"] / b["n"], "mode": b["mode"], "target_c": avg(b["target"]),
                        "temp_c": avg(b["temp"]), "humidity": avg(b["hum"])})
        d["points"] = pts
    return out


def first_sample_at():
    db = _rw()
    try:
        r = db.execute("SELECT MIN(ts) FROM sensibo_samples").fetchone()
    finally:
        db.close()
    return datetime.fromisoformat(r[0].replace("Z", "+00:00")) if r and r[0] else None


# ── heating by the tariff ────────────────────────────────────────────────────────────────────────

def tariff_rules() -> dict:
    """{pod_id: {"action": "keep"|"off"|"setback", "setback": °C}}."""
    try:
        r = json.loads(db_reader.get_setting("sensibo_tariff", "") or "{}")
        return r if isinstance(r, dict) else {}
    except ValueError:
        return {}


def _saved() -> dict:
    try:
        return json.loads(db_reader.get_setting("sensibo_tariff_saved", "") or "{}")
    except ValueError:
        return {}


def tariff_tick(now_local=None, pods_now=None) -> list[str]:
    """In the high tariff: apply each unit's rule to a unit that heats, remembering what it was. In
    the low tariff: give back what was remembered, if the unit still is as Mate left it."""
    import home_meter
    import nt_charging
    rules = {k: v for k, v in tariff_rules().items() if (v or {}).get("action") in ("off", "setback")}
    saved = _saved()
    if not rules and not saved:
        return []
    stored = home_meter.hdo_days()
    if not stored:
        return ["no switching times"]
    tz = db_reader._local_tz()
    now_local = now_local or datetime.now(tz)
    low = nt_charging.in_window(now_local, stored)
    ps = {p["id"]: p for p in (pods_now if pods_now is not None else (_last.get("pods") or []))}
    done = []
    if not low:
        for pod_id, rule in rules.items():
            p = ps.get(pod_id)
            if not p or pod_id in saved or not p["on"] or p["mode"] != "heat":
                continue
            before = {"on": True, "targetTemperature": p["target_c"]}
            if rule["action"] == "off":
                set_state(pod_id, on=False)
                left = {"on": False}
            else:
                step = float(rule.get("setback") or 2)
                new_t = int(round((p["target_c"] or 21) - step))
                set_state(pod_id, targetTemperature=new_t)
                left = {"on": True, "targetTemperature": new_t}
            saved[pod_id] = {"before": before, "left": left}
            done.append(f"{p['room']}: {rule['action']}")
    else:
        for pod_id, s in list(saved.items()):
            p = ps.get(pod_id)
            if not p:
                continue
            left = s.get("left") or {}
            untouched = (p["on"] == left.get("on")) and (
                "targetTemperature" not in left or p["target_c"] == left.get("targetTemperature"))
            if untouched:
                b = s.get("before") or {}
                set_state(pod_id, on=True, **({"targetTemperature": b["targetTemperature"]}
                                             if b.get("targetTemperature") is not None else {}))
                done.append(f"{p['room']}: restored")
            else:
                done.append(f"{p['room']}: changed by hand, left alone")
            saved.pop(pod_id, None)
    db_reader.set_setting("sensibo_tariff_saved", json.dumps(saved))
    if done:
        db_reader.set_setting("sensibo_tariff_last",
                              now_local.strftime("%d.%m. %H:%M") + " → " + "; ".join(done))
    return done


def start_background() -> None:
    global _bg_started
    with _lock:
        if _bg_started:
            return
        _bg_started = True

    def _loop():
        while True:
            time.sleep(_POLL_S)
            if not (enabled() and _key()):
                continue
            try:
                ps = poll_once()
                tariff_tick(pods_now=ps)
            except Exception as e:  # noqa: BLE001
                log.debug("sensibo poll failed: %s", e)
                continue
            try:                   # the owner's schedules
                import climate_plan
                climate_plan.tick(pods_now=ps)
            except Exception as e:  # noqa: BLE001
                log.debug("climate_plan skipped: %s", e)
            try:                   # learning how much each unit draws
                import ac_model
                ac_model.calibration_tick(pods_now=ps)
                ac_model.maybe_refit()
            except Exception as e:  # noqa: BLE001
                log.debug("ac_model skipped: %s", e)

    threading.Thread(target=_loop, daemon=True).start()
    log.info("sensibo polling started (every %ss)", _POLL_S)
