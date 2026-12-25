"""Home electricity price by tariff (fork add-on, uses home_meter's switching times).

The owner types two prices — low tariff (NT) and high tariff (VT), per kWh, everything included —
and Mate's own time-of-use pricing does the rest:

* the HOME charge type is put on time-of-use ('tou'), split by the real power curve ('split'),
* the VT price becomes the HOME base price (what applies outside every band),
* one band per low-tariff interval, priced for HOME only, built from the ČEZ switching times per
  weekday (the newest stored schedule of each weekday; weekdays with the same times share a band).

Bands for the other charge types the owner entered on the Costs page stay as they are; only the
HOME-only bands this module writes are replaced. After a change the HOME charges are priced again
(update_charge_type recomputes everything not priced by hand), so the battery's blended price —
Mate's weighted average of what the energy in the pack cost, which every trip is costed at —
follows. The switching times are re-applied after each meter sync, when they changed.
"""
import json
import logging

import db_reader
import home_meter

log = logging.getLogger("tariff_prices")


def enabled() -> bool:
    return db_reader.get_setting("tariff_prices_enabled", "0") == "1"


def prices():
    def _f(key):
        try:
            v = float(str(db_reader.get_setting(key, "")).replace(",", "."))
            return v if v >= 0 else None
        except ValueError:
            return None
    return _f("tariff_price_nt"), _f("tariff_price_vt")


def fixed_month():
    """Fixed monthly payments (breaker, supplier's standing charge, infrastructure), or None."""
    try:
        v = float(str(db_reader.get_setting("tariff_fixed_month", "")).replace(",", "."))
        return v if v >= 0 else None
    except ValueError:
        return None


def costs(totals: dict) -> dict:
    """Money for a breakdown's totals at the tariff prices: all, the car, the rest. None without prices."""
    nt, vt = prices()
    if nt is None or vt is None:
        return {"cost": None, "car_cost": None, "ac_cost": None, "rest_cost": None}
    cost = totals["nt"] * nt + totals["vt"] * vt
    car = totals["car_nt"] * nt + (totals["car"] - totals["car_nt"]) * vt
    ac = totals.get("ac_nt", 0.0) * nt + (totals.get("ac", 0.0) - totals.get("ac_nt", 0.0)) * vt
    return {"cost": cost, "car_cost": car, "ac_cost": ac, "rest_cost": cost - car - ac}


def weekday_patterns(stored: dict) -> dict:
    """{weekday 0=Mon…6=Sun: [(start, end), …]} — the newest stored schedule of each weekday."""
    out = {}
    for d in sorted(stored):
        out[d.weekday()] = [tuple(i) for i in stored[d]]
    return out


def build_bands(stored: dict, nt_price: float) -> list[dict]:
    """HOME-only bands (one per low-tariff interval) grouped by the weekdays that share the times."""
    groups = {}
    for wd, ivs in weekday_patterns(stored).items():
        groups.setdefault(tuple(ivs), []).append(wd)
    bands = []
    for ivs, days in sorted(groups.items(), key=lambda kv: min(kv[1])):
        for a, b in ivs:
            bands.append({"start": a, "end": b, "days": sorted(days),
                          "prices": {"HOME": round(nt_price, 4), "AC": None, "FAST": None, "HPC": None}})
    return bands


def _is_ours(band: dict) -> bool:
    p = band.get("prices") or {}
    return p.get("HOME") is not None and all(p.get(t) is None for t in ("AC", "FAST", "HPC"))


def apply(reprice: bool = True) -> dict:
    """Write the bands, base price and HOME mode; then price the HOME charges again. Returns a short
    report. Does nothing when switched off, without prices, or without switching times."""
    nt, vt = prices()
    stored = home_meter.hdo_days()
    if not enabled():
        return {"applied": False, "reason": "off"}
    if nt is None or vt is None:
        return {"applied": False, "reason": "no_prices"}
    if not stored:
        return {"applied": False, "reason": "no_hdo"}
    cfg = db_reader.get_cost_config()
    keep = [b for b in cfg["bands"] if not _is_ours(b)]
    bands = build_bands(stored, nt) + keep
    db_reader.set_setting("tou_bands", json.dumps(bands))
    db_reader.set_setting("tou_method", "split")
    db_reader.set_setting("price_home_kwh", str(round(vt, 4)))
    modes = dict(cfg["modes"])
    modes["HOME"] = "tou"
    db_reader.save_cost_modes(modes)
    fp = json.dumps([nt, vt, weekday_patterns(stored)], sort_keys=True, default=str)
    changed = fp != db_reader.get_setting("tariff_prices_applied", "")
    db_reader.set_setting("tariff_prices_applied", fp)
    n = reprice_home_charges() if (reprice and changed) else 0
    log.info("tariff_prices: %d HOME bands, NT %.2f / VT %.2f, %d charges repriced",
             len(bands) - len(keep), nt, vt, n)
    return {"applied": True, "bands": len(bands) - len(keep), "repriced": n, "changed": changed}


def reprice_home_charges() -> int:
    """Price every HOME charge (group parent) again from the current configuration. Charges priced
    by hand keep their price (update_charge_type leaves cost_manual alone)."""
    db = db_reader._get()
    ids = [r[0] for r in db.execute(
        "SELECT id FROM charges WHERE location_type = 'HOME' AND ended_at IS NOT NULL "
        "AND merged_into_id IS NULL ORDER BY started_at").fetchall()]
    n = 0
    for cid in ids:
        try:
            db_reader.update_charge_type(cid, "HOME")
            n += 1
        except Exception as e:  # noqa: BLE001 — one odd charge must not stop the rest
            log.warning("tariff_prices: charge %s not repriced: %s", cid, e)
    return n


def battery_price():
    """The battery's blended price per kWh now (Mate's WAC over priced charges), or None."""
    try:
        vehicle, _ = db_reader.get_vehicle()
        from datetime import datetime, timezone
        return db_reader.blended_price_at((vehicle or {}).get("id"),
                                          datetime.now(timezone.utc).isoformat())
    except Exception as e:  # noqa: BLE001
        log.debug("battery price unavailable: %s", e)
        return None
