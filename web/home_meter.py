"""Home electricity meter (fork add-on): ČEZ Distribuce data in Mate.

Two sources, one login (the ČEZ Distribuce account, CAS at mepas.cez.cz):

* Portál naměřených dat (pnd.cezdistribuce.cz): the meter's 15-minute profile, +A consumption as
  the mean power of each quarter hour (kW). Present only for meters that send interval data (the
  owner asks for it once, "Aktivace poskytování naměřených dat"). The portal lags 8–9 hours.
* Distribuční portál (dip.cezdistribuce.cz): the low-tariff (NT) switching times of the supply
  point's HDO signal, for today and the six days after. Stored day by day, so the history grows;
  a past day without a stored schedule borrows the latest stored one of the same weekday.

The car's share of each quarter hour is an ESTIMATE: Mate knows when the car charged at home and
how much power went into the battery at each poll, so the charge's wall energy (the wallbox
counter where there is one, else the battery energy over an assumed charger efficiency) is spread
over the quarter hours in proportion to that power, and never above what the meter recorded.

The login is the owner's; the password is stored encrypted (crypto.encrypt, like the other
secrets) and goes only to mepas.cez.cz. Nothing runs until the owner switches it on.
"""
import html
import http.cookiejar
import json
import logging
import re
import threading
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

import db_reader

log = logging.getLogger("home_meter")

PND = "https://pnd.cezdistribuce.cz/cezpnd2"
DIP = "https://dip.cezdistribuce.cz/irj/portal"
_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
       "Chrome/131.0 Safari/537.36")
_TIMEOUT_S = 40
_SYNC_EVERY_S = 6 * 3600       # the portal itself is 8–9 hours behind
_RETRY_AFTER_FAIL_S = 3600
_FIRST_SYNC_MONTHS = 13
_CHARGER_EFFICIENCY = 0.88     # battery kWh / wall kWh of a home AC charge with no wallbox counter
_HOME_RADIUS_KM = 0.3
SLOT = timedelta(minutes=15)

_lock = threading.Lock()
_running = False
_bg_started = False
_table_ready_for = None


class LoginError(Exception):
    """The ČEZ login did not go through (wrong e-mail/password, or an extra step the portal asked for)."""


# ── storage ──────────────────────────────────────────────────────────────────────────────────────

def _ensure(db) -> None:
    global _table_ready_for
    if _table_ready_for == db_reader.DB_PATH:
        return
    db.execute("""CREATE TABLE IF NOT EXISTS home_meter (
        ts  TEXT PRIMARY KEY,   -- start of the quarter hour, UTC ISO
        kw  REAL                -- mean power drawn from the grid in it (+A)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS home_hdo (
        day        TEXT PRIMARY KEY,   -- local date YYYY-MM-DD
        signal     TEXT,
        intervals  TEXT,               -- JSON [["00:00","02:00"], …] low tariff on
        fetched_at TEXT
    )""")
    db.commit()
    _table_ready_for = db_reader.DB_PATH


def _rw():
    db = db_reader._conn_rw()
    _ensure(db)
    return db


def store_profile(rows: list[tuple[str, float]]) -> int:
    if not rows:
        return 0
    db = _rw()
    try:
        db.executemany("INSERT INTO home_meter (ts, kw) VALUES (?, ?) "
                       "ON CONFLICT(ts) DO UPDATE SET kw = excluded.kw", rows)
        db.commit()
    finally:
        db.close()
    return len(rows)


def store_hdo(days: list[dict]) -> int:
    if not days:
        return 0
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    db = _rw()
    try:
        db.executemany("INSERT INTO home_hdo (day, signal, intervals, fetched_at) VALUES (?, ?, ?, ?) "
                       "ON CONFLICT(day) DO UPDATE SET signal = excluded.signal, "
                       "intervals = excluded.intervals, fetched_at = excluded.fetched_at",
                       [(d["day"], d.get("signal"), json.dumps(d["intervals"]), now) for d in days])
        db.commit()
    finally:
        db.close()
    return len(days)


def drop_unpublished() -> int:
    """Remove the zeros after the last quarter hour with a reading, and those before the first. The portal
    answers the hours it has not published yet, and the ones from before it began to, with 0 kW, not with
    nothing: taken for readings, the first made every calibration test of the air conditioning 0.00 kW
    (25-29/12/2026), the second made the month the data begins in a whole one. A real zero at the end comes
    back with the next sync, once something follows it. A meter with nothing but zeros is left alone."""
    db = _rw()
    try:
        cur = db.execute("DELETE FROM home_meter WHERE ts > (SELECT MAX(ts) FROM home_meter WHERE kw <> 0) "
                         "OR ts < (SELECT MIN(ts) FROM home_meter WHERE kw <> 0)")
        db.commit()
        return cur.rowcount
    finally:
        db.close()


def last_stored_ts():
    db = _rw()
    try:
        r = db.execute("SELECT MAX(ts) FROM home_meter").fetchone()
        return r[0] if r else None
    finally:
        db.close()


def profile(start_utc: datetime, end_utc: datetime) -> dict:
    """{slot start (aware UTC datetime): kW} for [start, end)."""
    db = _rw()
    try:
        rows = db.execute("SELECT ts, kw FROM home_meter WHERE ts >= ? AND ts < ? ORDER BY ts",
                          (_iso(start_utc), _iso(end_utc))).fetchall()
    finally:
        db.close()
    return {_parse_utc(r[0]): r[1] for r in rows}


def hdo_days() -> dict:
    """{date: [(start "HH:MM", end "HH:MM"), …]} of every stored day."""
    db = _rw()
    try:
        rows = db.execute("SELECT day, intervals FROM home_hdo ORDER BY day").fetchall()
    finally:
        db.close()
    return {date.fromisoformat(r[0]): [tuple(i) for i in json.loads(r[1] or "[]")] for r in rows}


def months_with_data() -> list[str]:
    """Local months (YYYY-MM) with readings. The stored stamps are UTC, so a local month starts a
    hour or two before its UTC one — reading the month off the stamp made the evening of the last
    day count as a month of its own."""
    db = _rw()
    try:
        r = db.execute("SELECT MIN(ts), MAX(ts) FROM home_meter").fetchone()
        rows = db.execute("SELECT DISTINCT substr(ts, 1, 7) FROM home_meter").fetchall()
    finally:
        db.close()
    if not r or not r[0]:
        return []
    tz = db_reader._local_tz()
    lo = _parse_utc(r[0]).astimezone(tz)
    hi = _parse_utc(r[1]).astimezone(tz)
    utc_months = {x[0] for x in rows}
    out, y, m = [], lo.year, lo.month
    while (y, m) <= (hi.year, hi.month):
        key = f"{y:04d}-{m:02d}"
        nxt = f"{y + (m == 12):04d}-{m % 12 + 1:02d}"
        if key in utc_months or nxt in utc_months:
            out.append(key)
        y, m = y + (m == 12), m % 12 + 1
    return out


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


# ── parsing (pure, tested) ───────────────────────────────────────────────────────────────────────

def parse_pnd_series(points: list, tz) -> list[tuple[str, float]]:
    """PND chart points [["dd.mm.yyyy HH:MM", kW, status], …] — each stamped with the END of its
    quarter hour in local time ("24:00" closes a day) — to [(UTC ISO of the slot START, kW)]. The
    autumn DST hour comes twice with the same local stamps: the second pass is the later instant."""
    out, prev = [], None
    for p in points or []:
        if not p or p[1] is None:
            continue
        try:
            d, hm = str(p[0]).split(" ")
            day = datetime.strptime(d, "%d.%m.%Y")
            h, m = (int(x) for x in hm.split(":")[:2])
        except (ValueError, IndexError):
            continue
        local_end = day + timedelta(hours=h, minutes=m)
        end = local_end.replace(tzinfo=tz)
        utc_end = end.astimezone(timezone.utc)
        if prev is not None and utc_end <= prev:
            utc_end = local_end.replace(tzinfo=tz, fold=1).astimezone(timezone.utc)
        prev = utc_end
        out.append((_iso(utc_end - SLOT), round(float(p[1]), 3)))
    return out


def parse_signals(signals: list) -> list[dict]:
    """DIP signals [{"signal", "datum": "dd.mm.yyyy", "casy": "00:00-02:00;   03:00-10:10"}] →
    [{"day": "YYYY-MM-DD", "signal", "intervals": [["00:00","02:00"], …]}]. One supply point can
    have several signals; the first one per day is the tariff one."""
    out, seen = [], set()
    for s in signals or []:
        try:
            day = datetime.strptime(str(s.get("datum")), "%d.%m.%Y").date().isoformat()
        except ValueError:
            continue
        if day in seen:
            continue
        seen.add(day)
        ivs = []
        for part in str(s.get("casy") or "").split(";"):
            m = re.match(r"\s*(\d{1,2}:\d{2})\s*-\s*(\d{1,2}:\d{2})", part)
            if m:
                ivs.append([m.group(1).zfill(5), m.group(2).zfill(5)])
        out.append({"day": day, "signal": s.get("signal"), "intervals": ivs})
    return out


def parse_token(body: str):
    """The DIP request token from /rest-auth-api?path=/token/get: JSON {"data": "…"}, a JSON string
    or the bare token. None when the body is a page (not signed in)."""
    body = (body or "").strip()
    try:
        j = json.loads(body)
        tok = j.get("data") if isinstance(j, dict) else j
    except ValueError:
        tok = body
    if isinstance(tok, str) and re.fullmatch(r"[A-Za-z0-9_\-\.]{16,200}", tok.strip()):
        return tok.strip()
    return None


def _minutes(hm: str) -> int:
    h, m = hm.split(":")
    return int(h) * 60 + int(m)


def nt_schedule_for(day: date, stored: dict):
    """(intervals, exact) for a local day: its own stored schedule, else the newest stored one of
    the same weekday (exact=False), else ([], False)."""
    if day in stored:
        return stored[day], True
    same = [d for d in stored if d.weekday() == day.weekday()]
    if not same:
        return [], False
    return stored[max(same)], False


def is_nt(local_dt: datetime, intervals) -> bool:
    """Whether the quarter hour starting at local_dt lies in a low-tariff interval."""
    mid = local_dt.hour * 60 + local_dt.minute + 7.5
    return any(_minutes(a) <= mid < _minutes(b) for a, b in intervals)


def spread_charge(samples: list[tuple[datetime, float]], start: datetime, end: datetime,
                  wall_kwh: float) -> dict:
    """Spread a charge's wall energy over 15-minute slots: {slot start UTC: kWh}. With power samples
    (time, kW), each one holds until the next (the last until `end`); with none, evenly over the
    charge. Scaled so the slots add up to wall_kwh."""
    if not wall_kwh or wall_kwh <= 0 or end <= start:
        return {}
    steps = []
    pts = sorted((t, max(p or 0.0, 0.0)) for t, p in samples if start <= t <= end)
    if pts:
        for i, (t, p) in enumerate(pts):
            t2 = pts[i + 1][0] if i + 1 < len(pts) else end
            if t2 > t:
                steps.append((t, t2, p))
    if not steps or sum((b - a).total_seconds() * p for a, b, p in steps) <= 0:
        steps = [(start, end, 1.0)]
    raw = {}
    for a, b, p in steps:
        cur = a
        while cur < b:
            slot = _floor_slot(cur)
            nxt = min(b, slot + SLOT)
            raw[slot] = raw.get(slot, 0.0) + p * (nxt - cur).total_seconds()
            cur = nxt
    total = sum(raw.values())
    return {k: wall_kwh * v / total for k, v in raw.items()} if total > 0 else {}


def _floor_slot(dt: datetime) -> datetime:
    return dt.replace(minute=dt.minute - dt.minute % 15, second=0, microsecond=0)


# ── the car's part ───────────────────────────────────────────────────────────────────────────────

def _home_charges(start_utc: datetime, end_utc: datetime) -> list[dict]:
    """Charges that overlap the window and happened at home: typed HOME, or within _HOME_RADIUS_KM
    of where the HOME ones were."""
    db = db_reader._get()
    rows = [dict(r) for r in db.execute(
        "SELECT id, started_at, ended_at, energy_added_kwh, ac_energy_kwh, location_type, "
        "latitude, longitude, charge_type FROM charges WHERE ended_at IS NOT NULL "
        "AND started_at < ? AND ended_at > ?", (_iso(end_utc), _iso(start_utc))).fetchall()]
    homes = [(r[0], r[1]) for r in db.execute(
        "SELECT latitude, longitude FROM charges WHERE location_type = 'HOME' "
        "AND latitude IS NOT NULL AND longitude IS NOT NULL").fetchall()]
    hlat = sum(h[0] for h in homes) / len(homes) if homes else None
    hlon = sum(h[1] for h in homes) / len(homes) if homes else None
    out = []
    for r in rows:
        if (r.get("charge_type") or "AC") != "AC":
            continue
        at_home = r.get("location_type") == "HOME"
        if not at_home and hlat is not None and r.get("latitude") is not None:
            at_home = db_reader._haversine_km(hlat, hlon, r["latitude"], r["longitude"]) <= _HOME_RADIUS_KM
        if at_home:
            out.append(r)
    return out


def _charge_samples(charge: dict) -> list[tuple[datetime, float]]:
    db = db_reader._get()
    rows = db.execute(
        "SELECT recorded_at, charge_voltage_v, charge_current_a FROM positions "
        "WHERE recorded_at >= ? AND recorded_at <= ? ORDER BY recorded_at",
        (charge["started_at"], charge["ended_at"])).fetchall()
    out = []
    for r in rows:
        if r[1] is None or r[2] is None:
            continue
        t = _parse_any(r[0])
        if t:
            out.append((t, abs(r[1] * r[2]) / 1000.0))
    return out


def _parse_any(s):
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def car_profile(start_utc: datetime, end_utc: datetime) -> dict:
    """{slot start UTC: kWh the car drew}: measured by the home charger from the time Mate reads it
    (ev_charger), estimated from Mate's home charges before that."""
    try:
        import ev_charger
        first = ev_charger.first_sample_at()
    except Exception:  # noqa: BLE001
        first = None
    if first and first <= start_utc:
        return ev_charger.car_slots(start_utc, end_utc)
    car = {}
    if first and first < end_utc:
        car.update(ev_charger.car_slots(first, end_utc))
        end_utc = first
    for c in _home_charges(start_utc, end_utc):
        s, e = _parse_any(c["started_at"]), _parse_any(c["ended_at"])
        if not s or not e:
            continue
        wall = c.get("ac_energy_kwh") or ((c.get("energy_added_kwh") or 0) / _CHARGER_EFFICIENCY)
        for k, v in spread_charge(_charge_samples(c), s, e, wall).items():
            if k < end_utc:
                car[k] = car.get(k, 0.0) + v
    return car


# ── what the page shows ──────────────────────────────────────────────────────────────────────────

def breakdown(start_local: datetime, end_local: datetime, tz) -> dict:
    """Quarter hours of [start, end) local with the meter kWh, the car's estimated kWh (never more
    than the meter) and whether the low tariff was on, plus totals."""
    s_utc, e_utc = start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)
    meter = profile(s_utc, e_utc)
    car = car_profile(s_utc, e_utc)
    stored = hdo_days()
    ac_on = _ac_on_slots(s_utc, e_utc)
    base = ac_baseline(meter, car, ac_on) if ac_on else None
    learned = None
    if ac_on is not None:
        try:
            import ac_model
            learned = ac_model.estimate_slots(s_utc, e_utc, meter, car)
        except Exception:  # noqa: BLE001
            learned = None
    slots, tot = [], {"kwh": 0.0, "car": 0.0, "nt": 0.0, "car_nt": 0.0, "ac": 0.0, "ac_nt": 0.0,
                      "exact_hdo": True, "has_ac": ac_on is not None, "ac_learned": learned is not None}
    for ts in sorted(meter):
        local = ts.astimezone(tz)
        kwh = meter[ts] * 0.25
        c = min(car.get(ts, 0.0), kwh)
        a = (learned.get(ts, 0.0) if learned is not None
             else ac_share(kwh - c, ac_on.get(ts, 0) if ac_on else 0, base))
        ivs, exact = nt_schedule_for(local.date(), stored)
        nt = is_nt(local, ivs)
        tot["exact_hdo"] = tot["exact_hdo"] and exact
        slots.append({"t": local, "kwh": kwh, "car": c, "ac": a, "nt": nt})
        tot["kwh"] += kwh
        tot["car"] += c
        tot["ac"] += a
        if nt:
            tot["nt"] += kwh
            tot["car_nt"] += c
            tot["ac_nt"] += a
    tot["vt"] = tot["kwh"] - tot["nt"]
    tot["rest"] = tot["kwh"] - tot["car"] - tot["ac"]
    return {"slots": slots, "totals": tot}


def _ac_on_slots(s_utc, e_utc):
    """{slot: units running} from Sensibo, or None when Mate has no Sensibo readings for the window."""
    try:
        import sensibo
        first = sensibo.first_sample_at()
        if not first or first >= e_utc:
            return None
        return sensibo.on_slots(max(s_utc, first), e_utc)
    except Exception:  # noqa: BLE001
        return None


def ac_baseline(meter: dict, car: dict, ac_on: dict):
    """kWh per quarter hour the house uses WITHOUT the air conditioning: the median of the quarter
    hours (car taken out) in which no unit ran. None with too few of them."""
    vals = sorted(meter[t] * 0.25 - min(car.get(t, 0.0), meter[t] * 0.25)
                  for t in meter if t in ac_on and not ac_on[t])
    if len(vals) < 8:
        return None
    return vals[len(vals) // 2]


def ac_share(rest_kwh: float, units_on: int, base) -> float:
    """The AC's estimated kWh of a quarter hour: what the house drew above its usual without it."""
    if not units_on or base is None:
        return 0.0
    return max(0.0, rest_kwh - base)


def parse_invoice_months(text: str) -> tuple[dict, list[str]]:
    """({"YYYY-MM": {"vt", "nt", "estimate"}}, lines not understood) from lines "2026-03 250 1600": the month
    and its kWh in the high and the low tariff, with ~ in front of a month that is only an estimate. Pure."""
    out, bad = {}, []
    for line in str(text or "").splitlines():
        if not line.strip():
            continue
        m = re.fullmatch(r"\s*(~?)\s*(\d{4})-(0[1-9]|1[0-2])\s+(\d+(?:[.,]\d+)?)\s+(\d+(?:[.,]\d+)?)\s*", line)
        if not m:
            bad.append(line.strip()[:60])
            continue
        vt, nt = (float(x.replace(",", ".")) for x in m.group(4, 5))
        out[f"{m.group(2)}-{m.group(3)}"] = {"vt": vt, "nt": nt, "estimate": bool(m.group(1))}
    return dict(sorted(out.items())), bad


def invoice_months() -> dict:
    try:
        v = json.loads(db_reader.get_setting("home_meter_invoice", "") or "{}")
    except ValueError:
        v = {}
    return v if isinstance(v, dict) else {}


def invoice_text() -> str:
    return "\n".join(f"{'~' if r['estimate'] else ''}{ym} {r['vt']:g} {r['nt']:g}" for ym, r in invoice_months().items())


def with_invoices(months: list[dict]) -> list[dict]:
    """The whole months of `monthly`, and from the invoices those the meter has no whole data for. The car
    and the air conditioning are not known in these: their kWh are all in the rest of the house."""
    out = {r["month"]: r for r in months if r["complete"]}
    for ym, r in invoice_months().items():
        kwh = r["vt"] + r["nt"]
        if ym not in out and kwh > 0:
            out[ym] = {"month": ym, "complete": True, "invoice": True, "estimate": r["estimate"], "kwh": kwh,
                       "nt": r["nt"], "vt": r["vt"], "rest": kwh, "car": 0.0, "car_nt": 0.0, "ac": 0.0, "ac_nt": 0.0,
                       "exact_hdo": True, "has_ac": False, "ac_learned": False}
    return [out[k] for k in sorted(out)]


def monthly(tz) -> list[dict]:
    """Every month's totals. `complete`: the meter has (nearly) every quarter hour of it, up to the last
    published one, so the month that is running counts and the one the data begins in the middle of does not."""
    out = []
    last = last_stored_ts()
    published = _parse_utc(last) + SLOT if last else None
    for ym in months_with_data():
        y, m = int(ym[:4]), int(ym[5:7])
        start = datetime(y, m, 1, tzinfo=tz)
        end = datetime(y + (m == 12), m % 12 + 1, 1, tzinfo=tz)
        b = breakdown(start, end, tz)
        t = b["totals"]
        if t["kwh"] > 0:
            due = (min(end.astimezone(timezone.utc), published) - start.astimezone(timezone.utc)) / SLOT
            out.append({"month": ym, "complete": len(b["slots"]) >= 0.95 * due, **t})
    return out


# ── ČEZ portals ──────────────────────────────────────────────────────────────────────────────────

class Client:
    def __init__(self, username: str, password: str):
        self.username, self.password = username, password
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar))
        self.dip_token = None

    def _req(self, url, data=None, headers=None, form=None):
        h = {"User-Agent": _UA, "Accept-Language": "cs"}
        h.update(headers or {})
        body = None
        if form is not None:
            body = urllib.parse.urlencode(form).encode()
            h["Content-Type"] = "application/x-www-form-urlencoded"
        elif data is not None:
            body = json.dumps(data).encode()
            h["Content-Type"] = "application/json"
        with self.opener.open(urllib.request.Request(url, data=body, headers=h), timeout=_TIMEOUT_S) as r:
            return r.geturl(), r.read().decode("utf-8", "replace")

    def _login_via(self, url: str) -> tuple[str, str]:
        """Open a portal URL and, when it hands over to the ČEZ login (directly or through the
        SAP portal's script redirect), sign in. Returns the final (url, body)."""
        u, body = self._req(url)
        m = re.search(r'window\.location\s*=\s*"(https://mepas\.cez\.cz/[^"]+)"', body)
        if m:
            u, body = self._req(html.unescape(m.group(1)))
        if "mepas.cez.cz" in u and 'name="execution"' in body:
            ex = re.search(r'name="execution"[^>]*value="([^"]+)"', body) \
                or re.search(r'value="([^"]+)"[^>]*name="execution"', body)
            if not ex:
                raise LoginError("login form changed")
            act = re.search(r'<form[^>]*id="fm1"[^>]*action="([^"]*)"', body) \
                or re.search(r'<form[^>]*action="([^"]*)"', body)
            post_to = urllib.parse.urljoin(u, html.unescape(act.group(1))) if act else u
            u, body = self._req(post_to, form={
                "username": self.username, "password": self.password,
                "execution": html.unescape(ex.group(1)), "_eventId": "submit", "geolocation": "",
                "submit": ""})
            if "mepas.cez.cz" in u:
                msg = re.search(r'class="[^"]*(?:alert|error)[^"]*"[^>]*>\s*([^<]{3,200})', body)
                raise LoginError((msg.group(1).strip() if msg else "login refused"))
        return u, body

    # Portál naměřených dat
    def pnd_login(self) -> dict:
        self._login_via(f"{PND}/external/dashboard/view")
        _, body = self._req(f"{PND}/external/dashboard/window/definition",
                            headers={"Accept": "application/json"})
        try:
            return json.loads(body)
        except ValueError:
            raise LoginError("measured-data portal did not open")

    def pnd_profile(self, device_set, start: datetime, end: datetime) -> list:
        _, body = self._req(f"{PND}/external/data", data={
            "format": "chart", "idAssembly": -1001, "idDeviceSet": str(device_set),
            "intervalFrom": start.strftime("%d.%m.%Y %H:%M"), "intervalTo": end.strftime("%d.%m.%Y %H:%M"),
            "compareFrom": None, "opmId": None, "electrometerId": None},
            headers={"Accept": "application/json"})
        j = json.loads(body)
        series = j.get("series") or []
        return (series[0].get("data") or []) if series else []

    # Distribuční portál
    def dip_login(self) -> None:
        _, body = self._login_via(f"{DIP}/rest-auth-api?path=/token/get")
        tok = parse_token(body)
        if not tok:
            _, body = self._req(f"{DIP}/rest-auth-api?path=/token/get",
                                headers={"Accept": "application/json, text/plain, */*"})
            tok = parse_token(body)
        if not tok:
            raise LoginError("distribution portal did not open")
        self.dip_token = tok

    def dip_signals(self, ean: str) -> list:
        _, body = self._req(f"{DIP}/prehled-om?path=supply-point-detail/signals/{urllib.parse.quote(ean)}",
                            headers={"Accept": "application/json, text/plain, */*",
                                     "X-Request-Token": self.dip_token or ""})
        j = json.loads(body)
        data = j.get("data") if isinstance(j, dict) else None
        return (data or {}).get("signals") or []


# ── sync ─────────────────────────────────────────────────────────────────────────────────────────

def _credentials():
    return (db_reader.get_setting("cez_username", ""), db_reader.get_secret("cez_password", ""),
            db_reader.get_setting("cez_ean", ""))


def enabled() -> bool:
    import addons
    return db_reader.get_setting("home_meter_enabled", "0") == "1" and addons.on("meter")


def _month_chunks(start: datetime, end: datetime):
    cur = start
    while cur < end:
        nxt = datetime(cur.year + (cur.month == 12), cur.month % 12 + 1, 1, tzinfo=cur.tzinfo)
        yield cur, min(nxt, end)
        cur = nxt


def sync_now() -> dict:
    """Log in, read the 15-minute profile since the last stored quarter hour (the first time: the
    last 13 months) and the switching times. Records the outcome in settings for the page."""
    user, pw, ean = _credentials()
    tz = db_reader._local_tz()
    result = {"profile": 0, "hdo": 0, "error": None}
    if not user or not pw:
        result["error"] = "no_credentials"
    else:
        try:
            c = Client(user, pw)
            definition = c.pnd_login()
            sets = definition.get("deviceSets") or []
            if not sets:
                raise LoginError("no meter with measured data on this account")
            device_set = sets[0]["value"]
            last = last_stored_ts()
            now_local = datetime.now(tz)
            if last:
                start = (_parse_utc(last) - timedelta(days=1)).astimezone(tz)
                start = start.replace(hour=0, minute=0, second=0, microsecond=0)
            else:
                start = (now_local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
                         - timedelta(days=31 * _FIRST_SYNC_MONTHS)).replace(day=1)
            end = (now_local + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
            for a, b in _month_chunks(start, end):
                result["profile"] += store_profile(parse_pnd_series(c.pnd_profile(device_set, a, b), tz))
            result["profile"] -= drop_unpublished()
            if ean:
                c.dip_login()
                result["hdo"] = store_hdo(parse_signals(c.dip_signals(ean)))
                try:                       # prices by tariff follow the switching times
                    import tariff_prices
                    if tariff_prices.enabled():
                        result["prices"] = tariff_prices.apply()
                except Exception as e:  # noqa: BLE001
                    log.warning("home_meter: tariff prices not applied: %s", e)
        except LoginError as e:
            result["error"] = f"login: {e}"
        except Exception as e:  # noqa: BLE001 — network/format: shown on the page, retried later
            log.warning("home_meter sync failed: %s", e)
            result["error"] = f"{type(e).__name__}: {e}"[:200]
    db_reader.set_setting("home_meter_last_sync", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    db_reader.set_setting("home_meter_last_result", json.dumps(result))
    if not result["error"]:
        db_reader.set_setting("home_meter_last_ok", datetime.now(timezone.utc).isoformat(timespec="seconds"))
        try:                       # the tariff comparison, once a month
            import tariff_compare
            tariff_compare.maybe_monthly()
        except Exception as e:  # noqa: BLE001
            log.warning("home_meter: tariff comparison skipped: %s", e)
    log.info("home_meter sync: %s", result)
    return result


def last_result() -> dict:
    try:
        r = json.loads(db_reader.get_setting("home_meter_last_result", "") or "{}")
    except ValueError:
        r = {}
    r["at"] = db_reader.get_setting("home_meter_last_sync", "")
    r["ok_at"] = db_reader.get_setting("home_meter_last_ok", "")
    return r


def _due() -> bool:
    last = _parse_any(db_reader.get_setting("home_meter_last_sync", "") or "")
    if last is None:
        return True
    ok = last_result().get("error") is None
    return (datetime.now(timezone.utc) - last).total_seconds() >= (_SYNC_EVERY_S if ok else _RETRY_AFTER_FAIL_S)


def _run() -> None:
    global _running
    try:
        sync_now()
    finally:
        _running = False


def maybe_sync(force: bool = False) -> bool:
    global _running
    try:
        if not enabled() or not (force or _due()):
            return False
        with _lock:
            if _running:
                return False
            _running = True
    except Exception as e:  # noqa: BLE001
        log.debug("home_meter maybe_sync skipped: %s", e)
        return False
    threading.Thread(target=_run, daemon=True).start()
    return True


def start_background(interval_s: int = 900) -> None:
    global _bg_started
    with _lock:
        if _bg_started:
            return
        _bg_started = True

    def _loop():
        try:                       # the zeros stored before 29/12/2026
            drop_unpublished()
        except Exception as e:  # noqa: BLE001
            log.debug("home_meter: zeros not dropped: %s", e)
        while True:
            try:
                time.sleep(interval_s)
                maybe_sync()
            except Exception:  # noqa: BLE001
                pass

    threading.Thread(target=_loop, daemon=True).start()
    log.info("home_meter background sync started (every %ss)", interval_s)
