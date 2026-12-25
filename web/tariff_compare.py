"""Would another supplier have been cheaper? (fork add-on) — the owner's own quarter hours priced
at the current tariff and at the offers of other suppliers in the same rate.

* the current tariff: low/high tariff prices and the fixed monthly fees (tariff_prices);
* offers the owner enters as the SUPPLIER's part only (as price lists show them): low/high tariff
  price of the energy and the supplier's monthly fee, all with VAT. The regulated part (distribution,
  system services, renewables, OTE, tax and the circuit breaker fee) is the same whoever supplies,
  so it is kept once in the settings and added to every offer;
* optionally a spot (dynamic) tariff: each quarter hour at the day-ahead market price of OTE
  (15-minute results, EUR/MWh, at the ČNB rate of that month) plus the supplier's margin and VAT.
  Off by default: priced on consumption as it was, it says little.

Evaluated once a month (or on the button) over the last twelve months of meter data and kept in a
setting; OTE prices and ČNB rates are cached in the database so each day is downloaded once.
"""
import json
import logging
import urllib.request
from datetime import date, datetime, timedelta, timezone

import db_reader

log = logging.getLogger("tariff_compare")

OTE = "https://www.ote-cr.cz/pw-data/chart-data/01?language=cs&report_date={d}"
CNB = ("https://www.cnb.cz/cs/financni-trhy/devizovy-trh/kurzy-devizoveho-trhu/kurzy-devizoveho-trhu/"
       "denni_kurz.txt?date={d}")
VAT = 1.21
_table_ready_for = None
DEFAULTS = {"spot_margin": 0.40, "dist_vt": None, "dist_nt": None, "dist_fixed": None, "spot_fixed": None,
            "show_spot": False}


def _ensure(db):
    global _table_ready_for
    if _table_ready_for == db_reader.DB_PATH:
        return
    db.execute("CREATE TABLE IF NOT EXISTS ote_prices (ts TEXT PRIMARY KEY, eur_mwh REAL)")
    db.execute("CREATE TABLE IF NOT EXISTS ote_days (day TEXT PRIMARY KEY, n INTEGER)")
    db.execute("CREATE TABLE IF NOT EXISTS cnb_eur (month TEXT PRIMARY KEY, rate REAL)")
    db.commit()
    _table_ready_for = db_reader.DB_PATH


def _rw():
    db = db_reader._conn_rw()
    _ensure(db)
    return db


def _get(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (leapmotor-mate)"})
    with urllib.request.urlopen(req, timeout=25) as r:
        return r.read().decode("utf-8", "replace")


def parse_ote(day: date, body: str, tz) -> list[tuple[str, float]]:
    """OTE chart data of a day → [(UTC ISO of the quarter hour's start, EUR/MWh)]. The points run
    in real time from local midnight, so a DST day simply has 92 or 100 of them. Pure."""
    j = json.loads(body)
    line = next((l for l in j["data"]["dataLine"] if "15min" in str(l.get("title")).lower()), None)
    if not line:
        return []
    start = datetime(day.year, day.month, day.day, tzinfo=tz).astimezone(timezone.utc)
    out = []
    for p in line.get("point") or []:
        try:
            i, y = int(p["x"]), float(p["y"])
        except (KeyError, ValueError, TypeError):
            continue
        out.append(((start + timedelta(minutes=15 * (i - 1))).strftime("%Y-%m-%dT%H:%M:%SZ"), y))
    return out


def parse_cnb(body: str):
    for line in body.splitlines():
        parts = line.split("|")
        if len(parts) == 5 and parts[3] == "EUR":
            return float(parts[4].replace(",", ".")) / float(parts[2])
    return None


def ensure_prices(start: date, end: date) -> int:
    """Download the missing OTE days and ČNB month rates between two dates; returns days fetched."""
    tz = db_reader._local_tz()
    db = _rw()
    try:
        have = {r[0] for r in db.execute("SELECT day FROM ote_days WHERE n >= 90").fetchall()}
        months = {r[0] for r in db.execute("SELECT month FROM cnb_eur").fetchall()}
    finally:
        db.close()
    fetched = 0
    d = start
    while d <= end:
        if d.isoformat() not in have:
            try:
                rows = parse_ote(d, _get(OTE.format(d=d.isoformat())), tz)
            except Exception as e:  # noqa: BLE001
                log.warning("tariff_compare: OTE %s failed: %s", d, e)
                rows = []
            if rows:
                db = _rw()
                try:
                    db.executemany("INSERT OR REPLACE INTO ote_prices (ts, eur_mwh) VALUES (?, ?)", rows)
                    db.execute("INSERT OR REPLACE INTO ote_days (day, n) VALUES (?, ?)", (d.isoformat(), len(rows)))
                    db.commit()
                finally:
                    db.close()
                fetched += 1
        ym = d.strftime("%Y-%m")
        if ym not in months:
            try:
                mid = date(d.year, d.month, 15)
                rate = parse_cnb(_get(CNB.format(d=mid.strftime("%d.%m.%Y"))))
            except Exception as e:  # noqa: BLE001
                log.warning("tariff_compare: ČNB %s failed: %s", ym, e)
                rate = None
            if rate:
                db = _rw()
                try:
                    db.execute("INSERT OR REPLACE INTO cnb_eur (month, rate) VALUES (?, ?)", (ym, rate))
                    db.commit()
                finally:
                    db.close()
                months.add(ym)
        d += timedelta(days=1)
    return fetched


def _prices(start_utc, end_utc) -> dict:
    db = _rw()
    try:
        rows = db.execute("SELECT ts, eur_mwh FROM ote_prices WHERE ts >= ? AND ts < ?",
                          (start_utc.strftime("%Y-%m-%dT%H:%M:%SZ"), end_utc.strftime("%Y-%m-%dT%H:%M:%SZ"))).fetchall()
        rates = dict(db.execute("SELECT month, rate FROM cnb_eur").fetchall())
    finally:
        db.close()
    return {datetime.fromisoformat(t.replace("Z", "+00:00")): v for t, v in rows}, rates


def settings() -> dict:
    try:
        s = json.loads(db_reader.get_setting("tariff_compare", "") or "{}")
    except ValueError:
        s = {}
    out = dict(DEFAULTS)
    out.update({k: v for k, v in s.items() if k in DEFAULTS})
    out["offers"] = s.get("offers") if isinstance(s.get("offers"), list) else []
    return out


def spot_price(eur_mwh: float, rate: float, margin: float, dist: float) -> float:
    """Kč/kWh with VAT of one quarter hour on a spot tariff. Pure."""
    return (eur_mwh * rate / 1000.0 + margin) * VAT + dist


def evaluate(now_local=None) -> dict:
    import home_meter
    import tariff_prices
    tz = db_reader._local_tz()
    now_local = now_local or datetime.now(tz)
    nt_p, vt_p = tariff_prices.prices()
    fixed = tariff_prices.fixed_month() or 0.0
    if nt_p is None or vt_p is None:
        return {"ready": False, "reason": "prices"}
    end = now_local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)          # whole months only
    start = (end - timedelta(days=366)).replace(day=1)
    def _full(ym):
        # A month counts when at least half of its quarter hours drew something. The measured-data
        # portal sends the days before the meter's activation as zeros, so a count of rows alone
        # took July 2026 (ten kWh on its last evening) for a whole month.
        y, mo = int(ym[:4]), int(ym[5:])
        m0 = datetime(y, mo, 1, tzinfo=tz)
        m1 = datetime(y + (mo == 12), mo % 12 + 1, 1, tzinfo=tz)
        prof = home_meter.profile(m0.astimezone(timezone.utc), m1.astimezone(timezone.utc))
        return sum(1 for v in prof.values() if v and v > 0) >= 0.5 * (m1 - m0).total_seconds() / 900
    months_with = [m for m in home_meter.months_with_data()
                   if start.strftime("%Y-%m") <= m < end.strftime("%Y-%m") and _full(m)]
    if not months_with:
        return {"ready": False, "reason": "no_months"}
    first = datetime(int(months_with[0][:4]), int(months_with[0][5:]), 1, tzinfo=tz)
    s = settings()
    if s["show_spot"]:
        ensure_prices(first.date(), (end - timedelta(days=1)).date())
        spot, rates = _prices(first.astimezone(timezone.utc), end.astimezone(timezone.utc))
    else:
        spot, rates = {}, {}
    b = home_meter.breakdown(first, end, tz)
    n_months = len(months_with)
    cur = {"kwh": 0.0, "cost": 0.0}
    sp = {"cost": 0.0, "covered": 0, "slots": 0}
    regulated = s["dist_nt"] is not None and s["dist_vt"] is not None
    # an offer is the supplier's part; the regulated part is added (same for every supplier)
    offers = [{"name": o.get("name") or "?", "nt": float(o.get("nt") or 0) + s["dist_nt"],
               "vt": float(o.get("vt") or 0) + s["dist_vt"],
               "fixed": float(o.get("fixed") or 0) + (s["dist_fixed"] or 0), "note": o.get("note") or "",
               "cost": 0.0} for o in s["offers"]] if regulated else []
    for slot in b["slots"]:
        kwh = slot["kwh"]
        cur["kwh"] += kwh
        cur["cost"] += kwh * (nt_p if slot["nt"] else vt_p)
        for o in offers:
            o["cost"] += kwh * (o["nt"] if slot["nt"] else o["vt"])
        if not s["show_spot"]:
            continue
        utc = slot["t"].astimezone(timezone.utc)
        eur = spot.get(utc)
        rate = rates.get(slot["t"].strftime("%Y-%m"))
        dist = (s["dist_nt"] if slot["nt"] else s["dist_vt"]) or 0.0
        sp["slots"] += 1
        if eur is not None and rate:
            sp["cost"] += kwh * spot_price(eur, rate, s["spot_margin"], dist)
            sp["covered"] += 1
        else:                      # a quarter hour without a market price: at the current tariff
            sp["cost"] += kwh * (nt_p if slot["nt"] else vt_p)
    spot_fixed = s["spot_fixed"] if s["spot_fixed"] is not None else fixed
    scale = 12.0 / n_months
    rows = [{"name": "current", "energy": cur["cost"], "fixed": fixed * n_months}]
    if s["show_spot"]:
        rows.append({"name": "spot", "energy": sp["cost"], "fixed": spot_fixed * n_months,
                     "coverage": sp["covered"] / sp["slots"] if sp["slots"] else 0})
    rows += [{"name": o["name"], "energy": o["cost"], "fixed": o["fixed"] * n_months, "note": o["note"],
              "nt": o["nt"], "vt": o["vt"], "fixed_month": o["fixed"]} for o in offers]
    for r in rows:
        r["total"] = r["energy"] + r["fixed"]
        r["year"] = r["total"] * scale
        r["avg_kwh"] = r["energy"] / cur["kwh"] if cur["kwh"] else None
    base = rows[0]["year"]
    for r in rows:
        r["vs_current"] = r["year"] - base
    rows[1:] = sorted(rows[1:], key=lambda r: r["year"])                 # cheapest offer first
    out = {"ready": True, "computed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "from": first.date().isoformat(), "to": (end - timedelta(days=1)).date().isoformat(),
           "months": n_months, "kwh": cur["kwh"], "kwh_year": cur["kwh"] * scale, "rows": rows,
           "need_regulated": bool(s["offers"]) and not regulated}
    db_reader.set_setting("tariff_compare_result", json.dumps(out))
    return out


def result() -> dict:
    try:
        return json.loads(db_reader.get_setting("tariff_compare_result", "") or "{}")
    except ValueError:
        return {}


def maybe_monthly() -> None:
    """Re-evaluate when the last result is from an earlier month (called from the meter sync)."""
    import addons
    if not addons.on("tariffs"):
        return
    r = result()
    this = datetime.now(db_reader._local_tz()).strftime("%Y-%m")
    if r.get("computed_at", "")[:7] == this and r.get("ready"):
        return
    try:
        evaluate()
    except Exception as e:  # noqa: BLE001
        log.warning("tariff_compare: evaluation failed: %s", e)
