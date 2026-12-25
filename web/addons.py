"""Fork: the optional add-ons (Settings → Add-ons).

Every add-on has one switch. Off means it is not in the menu, shows no card, offers no MCP tool and
does nothing in the background; its data and settings stay in the database for the next time.

Defaults: only the weather is on. An install that used an add-on before the switches existed keeps
it: while a switch was never saved, what the owner had set up (an account, a key) decides. The form
saves every switch at once, so after the first save nothing is guessed any more.
"""
import json
import logging

import db_reader

log = logging.getLogger("addons")

# id → (icon, the add-ons it cannot work without)
ADDONS = {
    "weather": ("🌬️", ()),
    "meter": ("🏠", ()),
    "tariffs": ("⚖️", ("meter",)),
    "smart_charging": ("🕖", ("meter",)),
    "charger": ("🔋", ()),
    "climate": ("❄️", ()),
    "briefing": ("📊", ()),
}
_KEY = {"weather": "trip_weather_enabled"}         # had its own switch already


def key(addon: str) -> str:
    return _KEY.get(addon, "addon_" + addon)


def _used_before(addon: str) -> bool:
    def has(*keys):
        return any((db_reader.get_setting(k, "") or "") not in ("", "0") for k in keys)
    if addon == "weather":
        return True
    if addon == "charger":
        return has("charger_enabled", "charger_host")
    if addon == "climate":
        return has("sensibo_enabled", "sensibo_api_key")
    meter = has("home_meter_enabled", "cez_username")
    if addon == "smart_charging":
        return meter or has("nt_charging_enabled", "departure")
    if addon == "briefing":
        return meter or has("briefing")
    return meter                                    # the meter itself and the tariffs on it


def on(addon: str) -> bool:
    v = db_reader.get_setting(key(addon), "")
    return v == "1" if v in ("0", "1") else _used_before(addon)


def states() -> list[dict]:
    return [{"id": a, "icon": icon, "needs": needs, "on": on(a)} for a, (icon, needs) in ADDONS.items()]


def with_needs(wanted: set) -> set:
    """The chosen add-ons plus the ones they cannot work without. Pure."""
    out = {a for a in wanted if a in ADDONS}
    for a in list(out):
        out.update(ADDONS[a][1])
    return out


def _give_back_climate() -> None:
    """Before the air conditioning is let go: units Mate itself turned down for the high tariff or
    switched off for a measurement go back to what they were. Raises when Sensibo cannot be reached."""
    import ac_model
    import sensibo
    saved = sensibo._saved()
    tests = [c for c in ac_model.calibrations(50) if c["status"] in ("running", "restoring")]
    if not saved and not tests:
        return
    now = {p["id"]: p for p in sensibo.pods()}
    for pod_id, s in list(saved.items()):
        p, left, before = now.get(pod_id), s.get("left") or {}, s.get("before") or {}
        if p and p["on"] == left.get("on") and (
                "targetTemperature" not in left or p["target_c"] == left["targetTemperature"]):
            back = {} if before.get("targetTemperature") is None else {"targetTemperature": before["targetTemperature"]}
            sensibo.set_state(pod_id, on=True, **back)
        saved.pop(pod_id)
        db_reader.set_setting("sensibo_tariff_saved", json.dumps(saved))
    for c in tests:
        p = now.get(c["pod_id"])
        if p and not p["on"]:
            t = json.loads(c["restore"] or "{}").get("targetTemperature")
            sensibo.set_state(c["pod_id"], on=True, **({} if t is None else {"targetTemperature": t}))
        ac_model._update(c["id"], status="void")


def save(wanted: set) -> dict:
    """Store every switch. Returns {"on": the add-ons now on, "added": switched on because another
    one needs them, "failed": the ones that could not be let go and stay on}."""
    want = with_needs(wanted)
    failed = []
    if on("climate") and "climate" not in want:
        try:
            _give_back_climate()
        except Exception as e:  # noqa: BLE001
            log.warning("addons: the air conditioning could not be given back: %s", e)
            want.add("climate")
            failed.append("climate")
    for a in ADDONS:
        db_reader.set_setting(key(a), "1" if a in want else "0")
    return {"on": want, "added": want - set(wanted) - set(failed), "failed": failed}
