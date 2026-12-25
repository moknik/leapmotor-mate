"""What the electricity bill will come to (fork add-on): the billing period's actual cost so far, a
forecast of the rest, the advances paid and planned, and the advance that would settle it.

Actual: every quarter hour of the meter priced at the low/high tariff (tariff_prices) plus the fixed
monthly fees. Forecast for the months to come, from the house's own behaviour:
  day kWh (car taken out) = base + k × degree-days
fitted on the days Mate has (15-minute data and the outside temperature), with degree-days for the
coming months taken from long-term normal temperatures of the Czech lowlands (NORMALS) (monthly means; the spread
of single days around them is counted, so a mild month still has cold days). The car is added at its
last 30 days' rate, and the low-tariff share is the last 60 days'.

Settings: billing_start (YYYY-MM-DD), billing_months, billing_advances (JSON list of
{"from": "YYYY-MM", "amount": Kč}), billing_include_car.
"""
import json
import math
from datetime import date, datetime, timedelta, timezone

import db_reader

HDD_BASE = 15.5
# Long-term monthly mean temperatures, °C (Czech lowlands, about 1991–2020).
NORMALS = {1: -1.2, 2: 0.3, 3: 3.9, 4: 9.3, 5: 14.0, 6: 17.4, 7: 19.4, 8: 18.9, 9: 14.2, 10: 9.0, 11: 4.2, 12: 0.4}
DAY_SPREAD = 4.0       # °C, how far single days scatter around the month's mean


def settings() -> dict:
    try:
        adv = json.loads(db_reader.get_setting("billing_advances", "") or "[]")
    except ValueError:
        adv = []
    try:
        start = date.fromisoformat(db_reader.get_setting("billing_start", "") or "")
    except ValueError:             # not set yet: from the first month the meter has data for
        import home_meter
        start = date.fromisoformat((home_meter.months_with_data() or [f"{date.today().year}-01"])[0] + "-01")
    try:
        months = max(1, min(24, int(db_reader.get_setting("billing_months", "12") or 12)))
    except ValueError:
        months = 12
    return {"start": start, "months": months, "advances": adv if isinstance(adv, list) else [],
            "include_car": db_reader.get_setting("billing_include_car", "1") == "1"}


def _add_months(d: date, n: int) -> date:
    y, m = divmod(d.month - 1 + n, 12)
    return date(d.year + y, m + 1, 1)


def advance_for(month: date, advances: list) -> float:
    """The advance due in a month: the latest entry from that month or before. Pure."""
    best = None
    for a in advances:
        try:
            f = date.fromisoformat(str(a["from"]) + "-01") if len(str(a["from"])) == 7 else date.fromisoformat(str(a["from"]))
            amt = float(a["amount"])
        except (KeyError, ValueError, TypeError):
            continue
        if f <= month and (best is None or f >= best[0]):
            best = (f, amt)
    return best[1] if best else 0.0


def expected_hdd(mean_c: float, spread: float = DAY_SPREAD, base: float = HDD_BASE) -> float:
    """Expected degree-days of one day whose temperature scatters normally around `mean_c`. Pure."""
    z = (base - mean_c) / spread
    pdf = math.exp(-z * z / 2) / math.sqrt(2 * math.pi)
    cdf = 0.5 * (1 + math.erf(z / math.sqrt(2)))
    return (base - mean_c) * cdf + spread * pdf


def fit_line(xy: list[tuple[float, float]]):
    """Least squares y = a + b x; (a, b). Pure."""
    n = len(xy)
    if n < 2:
        return (xy[0][1], 0.0) if xy else (0.0, 0.0)
    mx = sum(x for x, _ in xy) / n
    my = sum(y for _, y in xy) / n
    sxx = sum((x - mx) ** 2 for x, _ in xy)
    b = sum((x - mx) * (y - my) for x, y in xy) / sxx if sxx else 0.0
    return my - b * mx, b


_ARCHIVE = "https://archive-api.open-meteo.com/v1/archive"
_FORECAST = "https://api.open-meteo.com/v1/forecast"


def _ensure_outside(db):
    db.execute("CREATE TABLE IF NOT EXISTS outside_daily (day TEXT PRIMARY KEY, temp_c REAL)")
    db.commit()


def home_point():
    """Home, rounded to about a kilometre (it is all the weather needs), from the HOME charges."""
    import climate_plan
    h = climate_plan._home()
    return (round(h[0], 2), round(h[1], 2)) if h else None


def daily_outside(start: date, end: date) -> dict:
    """{local date: daily mean °C} at home: the cached days, the missing ones fetched from Open-Meteo
    (the ERA5 archive for older days, the forecast API's past days for the last week)."""
    import urllib.parse
    import urllib.request
    db = db_reader._conn_rw()
    try:
        _ensure_outside(db)
        have = dict(db.execute("SELECT day, temp_c FROM outside_daily WHERE day >= ? AND day <= ?",
                               (start.isoformat(), end.isoformat())).fetchall())
    finally:
        db.close()
    missing = [start + timedelta(days=i) for i in range((end - start).days + 1)
               if (start + timedelta(days=i)).isoformat() not in have]
    pt = home_point()
    if missing and pt:
        got = {}
        today = date.today()
        old = [d for d in missing if d <= today - timedelta(days=6)]
        recent = [d for d in missing if d > today - timedelta(days=6)]
        calls = []
        if old:
            calls.append((_ARCHIVE, {"start_date": min(old).isoformat(), "end_date": max(old).isoformat()}))
        if recent:
            calls.append((_FORECAST, {"past_days": 7, "forecast_days": 1}))
        for url, extra in calls:
            qs = urllib.parse.urlencode({"latitude": pt[0], "longitude": pt[1], "daily": "temperature_2m_mean",
                                         "timezone": "Europe/Prague", **extra})
            try:
                req = urllib.request.Request(f"{url}?{qs}", headers={"User-Agent": "leapmotor-mate"})
                with urllib.request.urlopen(req, timeout=25) as r:
                    j = json.load(r)
                for d, t in zip(j["daily"]["time"], j["daily"]["temperature_2m_mean"]):
                    if t is not None and date.fromisoformat(d) < today:
                        got[d] = t
            except Exception:  # noqa: BLE001 — no weather: the forecast stays incomplete
                continue
        if got:
            db = db_reader._conn_rw()
            try:
                _ensure_outside(db)
                db.executemany("INSERT OR REPLACE INTO outside_daily (day, temp_c) VALUES (?, ?)", got.items())
                db.commit()
            finally:
                db.close()
            have.update(got)
    return {date.fromisoformat(k): v for k, v in have.items()}


def _daily(tz, start_local, end_local):
    """{local date: {"kwh", "car", "nt", "hdd"}} for complete days with readings."""
    import ac_model
    import home_meter
    b = home_meter.breakdown(start_local, end_local, tz)
    days = {}
    for s in b["slots"]:
        d = days.setdefault(s["t"].date(), {"kwh": 0.0, "car": 0.0, "nt": 0.0, "n": 0})
        d["kwh"] += s["kwh"]
        d["car"] += s["car"]
        d["nt"] += s["kwh"] if s["nt"] else 0.0
        d["n"] += 1
    outside = daily_outside(start_local.date(), (end_local - timedelta(days=1)).date())
    hourly = ac_model._hourly_outside(start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc))
    by_day = {}
    for t, v in hourly.items():
        by_day.setdefault(t.astimezone(tz).date(), []).append(v)
    out = {}
    for d, v in days.items():
        if v["n"] < 90:
            continue
        t = outside.get(d)
        if t is None:
            temps = by_day.get(d)
            t = sum(temps) / len(temps) if temps and len(temps) >= 12 else None
        v["hdd"] = max(0.0, HDD_BASE - t) if t is not None else None
        out[d] = v
    return out


def forecast(now_local=None) -> dict:
    import tariff_prices
    tz = db_reader._local_tz()
    now_local = now_local or datetime.now(tz)
    cfg = settings()
    nt_p, vt_p = tariff_prices.prices()
    fixed = tariff_prices.fixed_month() or 0.0
    if nt_p is None or vt_p is None:
        return {"ready": False, "reason": "prices"}
    start = cfg["start"]
    end = _add_months(start, cfg["months"])
    hist_from = datetime(start.year, start.month, start.day, tzinfo=tz) - timedelta(days=200)
    daily = _daily(tz, max(hist_from, datetime(2026, 7, 31, tzinfo=tz)), now_local.replace(hour=0, minute=0, second=0, microsecond=0))
    fit_pts = [(d["hdd"], d["kwh"] - d["car"]) for d in daily.values() if d["hdd"] is not None]
    a, k = fit_line(fit_pts) if len(fit_pts) >= 10 else (None, None)
    recent = sorted(daily)[-60:]
    nt_share = (sum(daily[d]["nt"] for d in recent) / sum(daily[d]["kwh"] for d in recent)) if recent and sum(daily[d]["kwh"] for d in recent) else 0.8
    last30 = sorted(daily)[-30:]
    car_day = (sum(daily[d]["car"] for d in last30) / len(last30)) if (last30 and cfg["include_car"]) else 0.0
    price_mix = nt_share * nt_p + (1 - nt_share) * vt_p

    import home_meter
    months = []
    for i in range(cfg["months"]):
        m0 = _add_months(start, i)
        m1 = _add_months(start, i + 1)
        ndays = (m1 - m0).days
        today = now_local.date()
        row = {"month": m0, "advance": advance_for(m0, cfg["advances"]), "fixed": fixed}
        actual_kwh = actual_cost = 0.0
        actual_days = 0
        if m0 <= today:
            b = home_meter.breakdown(datetime(m0.year, m0.month, 1, tzinfo=tz),
                                     min(datetime(m1.year, m1.month, 1, tzinfo=tz), now_local), tz)["totals"]
            c = tariff_prices.costs(b)
            actual_kwh, actual_cost = b["kwh"], c["cost"] or 0.0
            actual_days = len({d for d in daily if m0 <= d < m1})
        rest_days = max(0, (m1 - max(m0, today)).days) if m1 > today else 0
        if rest_days and a is not None:
            hdd = expected_hdd(NORMALS[m0.month])
            per_day = max(0.0, a + k * hdd) + car_day
            f_kwh = per_day * rest_days
        elif rest_days:
            f_kwh = None
        else:
            f_kwh = 0.0
        row.update(actual_kwh=actual_kwh, actual_cost=actual_cost, actual_days=actual_days,
                   forecast_kwh=f_kwh, forecast_cost=(f_kwh * price_mix if f_kwh is not None else None),
                   past=m1 <= today, current=m0 <= today < m1)
        row["kwh"] = actual_kwh + (f_kwh or 0.0)
        row["cost"] = actual_cost + (row["forecast_cost"] or 0.0) + fixed
        months.append(row)
    total = sum(r["cost"] for r in months)
    paid = sum(r["advance"] for r in months if r["month"] <= now_local.date())
    planned = sum(r["advance"] for r in months if r["month"] > now_local.date())
    remaining = sum(1 for r in months if r["month"] > now_local.date())
    complete = all(r["forecast_kwh"] is not None for r in months)
    return {"ready": True, "complete": complete, "months": months, "total": total, "kwh": sum(r["kwh"] for r in months),
            "paid": paid, "planned": planned, "balance": paid + planned - total,
            "advance_needed": ((total - paid) / remaining) if remaining else None,
            "model": {"base": a, "per_hdd": k, "days": len(fit_pts), "nt_share": nt_share, "car_day": car_day,
                      "price_mix": price_mix},
            "start": start, "end": end - timedelta(days=1)}
