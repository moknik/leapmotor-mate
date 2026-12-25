"""The morning briefing (fork add-on): one short message about the car and the house.

Sent at the time set (setting `briefing`, JSON {"enabled", "time": "06:30", "days": "daily" |
"workdays"}) to the ntfy topic Mate's push notifications use, once a day; the same text is the MCP
tool `briefing`, so the voice assistant can read it out too.
"""
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

import db_reader

log = logging.getLogger("briefing")

_lock = threading.Lock()
_bg_started = False


def settings() -> dict:
    try:
        s = json.loads(db_reader.get_setting("briefing", "") or "{}")
    except ValueError:
        s = {}
    import addons
    return {"enabled": bool(s.get("enabled")) and addons.on("briefing"), "time": s.get("time") or "06:30",
            "days": s.get("days") if s.get("days") in ("daily", "workdays") else "daily"}


def _money(v):
    return f"{v:,.0f} Kč".replace(",", " ")


def compose(now_local=None) -> str:
    """The briefing text, in Czech. Every part is best-effort: a part without data is left out."""
    tz = db_reader._local_tz()
    now_local = now_local or datetime.now(tz)
    lines = []
    st = db_reader.get_latest_status() or {}
    # ── the car
    car = []
    if st.get("soc") is not None:
        car.append(f"{st['soc']:.0f} %")
    if st.get("range_km") is not None:
        car.append(f"dojezd {st['range_km']:.0f} km")
    if st.get("charging"):
        car.append("nabíjí")
    elif st.get("cable_connected"):
        car.append("na kabelu")
    if car:
        lines.append("🚗 Auto: " + ", ".join(car))
    try:
        import departure
        plan = departure.current_plan(now_local)
        s = departure.settings()
        if plan:
            ivs = ", ".join(f"{a.strftime('%H:%M')}–{b.strftime('%H:%M')}" for a, b in plan["intervals"])
            lines.append(f"🕖 Odjezd {plan['departure'].strftime('%H:%M')}, cíl {plan['target']:.0f} %"
                         + (f", nabíjení {ivs}" if ivs else ", nabito"))
            if s["precondition"].get("enabled"):
                lines.append(f"🔥 Předehřátí {s['precondition'].get('minutes', 20)} min před odjezdem (při < {s['precondition'].get('below_c', 8)} °C)")
    except Exception as e:  # noqa: BLE001
        log.debug("briefing departure: %s", e)
    # ── outside
    if st.get("outside_temp") is not None:
        lines.append(f"🌡️ Venku {st['outside_temp']:.0f} °C")
    # ── the house yesterday (the meter is 8–9 hours late, so up to when it reaches)
    try:
        import addons
        import home_meter
        import tariff_prices
        if not addons.on("meter"):
            raise LookupError("add-on off")
        y0 = (now_local - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        b = home_meter.breakdown(y0, y0 + timedelta(days=1), tz)
        tot = b["totals"]
        if tot["kwh"] > 0:
            c = tariff_prices.costs(tot)
            last = b["slots"][-1]["t"] + timedelta(minutes=15) if b["slots"] else None
            part = f"⚡ Včera {tot['kwh']:.0f} kWh"
            if c.get("cost") is not None:
                part += f" ≈ {_money(c['cost'])}"
            if tot.get("car", 0) > 0.5:
                part += f" (auto {tot['car']:.0f} kWh)"
            if last and last.hour != 0:
                part += f", data do {last.strftime('%H:%M')}"
            lines.append(part)
    except Exception as e:  # noqa: BLE001
        log.debug("briefing meter: %s", e)
    # ── the air conditioning
    try:
        import addons
        import climate_plan
        import sensibo
        if not addons.on("climate"):
            raise LookupError("add-on off")
        pods = sensibo.last().get("pods") or []
        if pods:
            lines.append("❄️ " + ", ".join(
                f"{p['room']} {p['temp_c']:.1f} °C" + (f" {p['humidity']:.0f} %" if p.get("humidity") is not None else "")
                + (" (topí)" if p["on"] and p["mode"] == "heat" else "") for p in pods if p.get("temp_c") is not None))
            p = climate_plan.plans()
            today = []
            for x in pods:
                if (p["units"].get(x["id"]) or {}).get("enabled"):
                    for ev in climate_plan.upcoming(now_local, x["id"], p, 18)[:2]:
                        today.append(f"{ev['at'].strftime('%H:%M')} {x['room']} "
                                     + {"on": "zapnout", "off": "vypnout", "set": "nastavit"}[ev["action"]]
                                     + (f" {ev['temp']} °C" if ev.get("temp") and ev["action"] != "off" else ""))
            if today:
                lines.append("📅 " + "; ".join(today))
            damp = [x["room"] for x in pods if (x.get("humidity") or 0) >= 65]
            if damp:
                lines.append("💧 Vysoká vlhkost: " + ", ".join(damp))
    except Exception as e:  # noqa: BLE001
        log.debug("briefing climate: %s", e)
    # ── anything that needs a look
    try:
        import home_meter
        r = home_meter.last_result()
        if r.get("error") and home_meter.enabled():
            lines.append("⚠️ ČEZ: " + str(r["error"])[:80])
    except Exception:  # noqa: BLE001
        pass
    return "\n".join(lines) or "Žádná data."


def day_summary(day_start, tz) -> dict:
    """One local day, best-effort per part: electricity (kWh, car, AC, NT/VT, cost, data until),
    driving (trips, km), outside temperature, the rooms (average °C, humidity, hours running)."""
    out = {"date": day_start.date()}
    end = day_start + timedelta(days=1)
    try:
        import addons
        import home_meter
        import tariff_prices
        if not addons.on("meter"):
            raise LookupError("add-on off")
        b = home_meter.breakdown(day_start, end, tz)
        t = b["totals"]
        if t["kwh"] > 0:
            out["power"] = {**t, **tariff_prices.costs(t),
                            "until": (b["slots"][-1]["t"] + timedelta(minutes=15)) if b["slots"] else None}
    except Exception as e:  # noqa: BLE001
        log.debug("day power: %s", e)
    try:
        trips = db_reader.get_trips(limit=200, since=day_start.astimezone(timezone.utc).isoformat(),
                                    until=end.astimezone(timezone.utc).isoformat())
        if trips:
            out["trips"] = {"n": len(trips), "km": sum(x.get("distance_km") or 0 for x in trips)}
    except Exception as e:  # noqa: BLE001
        log.debug("day trips: %s", e)
    try:
        import billing
        t = billing.daily_outside(day_start.date(), day_start.date()).get(day_start.date())
        if t is not None:
            out["outside_avg"] = t
    except Exception as e:  # noqa: BLE001
        log.debug("day outside: %s", e)
    try:
        import addons
        import sensibo
        if not addons.on("climate"):
            raise LookupError("add-on off")
        h = sensibo.history(day_start.astimezone(timezone.utc), end.astimezone(timezone.utc))
        rooms = []
        for v in h.values():
            pts = v["points"]
            temps = [p["temp_c"] for p in pts if p.get("temp_c") is not None]
            hums = [p["humidity"] for p in pts if p.get("humidity") is not None]
            if temps:
                rooms.append({"room": v["room"], "temp": sum(temps) / len(temps), "tmin": min(temps), "tmax": max(temps),
                              "hum": (sum(hums) / len(hums)) if hums else None,
                              "on_h": sum(p["on"] for p in pts) * 2 / 60})
        if rooms:
            out["rooms"] = sorted(rooms, key=lambda r: r["room"] or "")
    except Exception as e:  # noqa: BLE001
        log.debug("day rooms: %s", e)
    return out


def card(now_local=None) -> dict:
    """What the Overview's briefing card shows: the state now, today so far and yesterday."""
    tz = db_reader._local_tz()
    now_local = now_local or datetime.now(tz)
    today0 = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    out = {"now": now_local, "status": {"soc": None, "range_km": None, "outside_temp": None, **(db_reader.get_latest_status() or {})},
           "today": day_summary(today0, tz), "yesterday": day_summary(today0 - timedelta(days=1), tz)}
    try:
        import departure
        out["departure"] = departure.current_plan(now_local)
    except Exception:  # noqa: BLE001
        out["departure"] = None
    try:
        import addons
        import climate_plan
        import sensibo
        if not addons.on("climate"):
            raise LookupError("add-on off")
        p = climate_plan.plans()
        nxt = []
        for x in sensibo.last().get("pods") or []:
            if (p["units"].get(x["id"]) or {}).get("enabled"):
                for ev in climate_plan.upcoming(now_local, x["id"], p, 18)[:2]:
                    nxt.append({"room": x["room"], **ev})
        out["ac_next"] = sorted(nxt, key=lambda e: e["at"])[:4]
    except Exception:  # noqa: BLE001
        out["ac_next"] = []
    return out


def _ntfy():
    """poller/ntfy_push.py, Mate's one ntfy sender (loaded the way main._ntfy_push does)."""
    import sys
    from pathlib import Path
    if "ntfy_push" in sys.modules:
        return sys.modules["ntfy_push"]
    poller = str(Path(__file__).resolve().parent.parent / "poller")
    sys.path.insert(0, poller)
    try:
        import ntfy_push
    finally:
        sys.path.remove(poller)
    return ntfy_push


def send(now_local=None) -> tuple[bool, str]:
    np = _ntfy()
    server = db_reader.get_setting("ntfy_server", "") or np.DEFAULT_SERVER
    topic = db_reader.get_setting("ntfy_topic", "")
    if not topic:
        return False, "no ntfy topic (Settings → push notifications)"
    body = compose(now_local)
    return np.post(np.Request(server, topic, db_reader.get_secret("ntfy_token", ""), "Ranní přehled", body))


def due(now_local, s: dict, last_day: str) -> bool:
    """Whether the briefing is due now. Pure."""
    if not s["enabled"]:
        return False
    if s["days"] == "workdays":
        import climate_plan
        if now_local.weekday() >= 5 or climate_plan.holiday_name(now_local.date()):
            return False
    try:
        h, m = (int(x) for x in s["time"].split(":"))
    except ValueError:
        return False
    at = now_local.replace(hour=h, minute=m, second=0, microsecond=0)
    return at <= now_local < at + timedelta(hours=2) and last_day != now_local.date().isoformat()


def start_background() -> None:
    global _bg_started
    with _lock:
        if _bg_started:
            return
        _bg_started = True

    def _loop():
        while True:
            time.sleep(60)
            try:
                now_local = datetime.now(db_reader._local_tz())
                if due(now_local, settings(), db_reader.get_setting("briefing_sent_day", "")):
                    db_reader.set_setting("briefing_sent_day", now_local.date().isoformat())
                    ok, msg = send(now_local)
                    log.info("briefing sent: %s %s", ok, msg)
            except Exception as e:  # noqa: BLE001
                log.debug("briefing loop: %s", e)

    threading.Thread(target=_loop, daemon=True).start()
