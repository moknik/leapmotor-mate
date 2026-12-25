"""Fork: the bill forecast (web/billing.py) and the tariff comparison (web/tariff_compare.py)."""
import json
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

pytest.importorskip("fastapi", reason="web needs fastapi (absent in the minimal CI test env)")
import billing as B
import db as D
import db_reader
import home_meter as HM
import tariff_compare as TC

PRG = ZoneInfo("Europe/Prague")


def test_the_advance_of_a_month_is_the_latest_one_set():
    adv = [{"from": "2026-08", "amount": 5860}, {"from": "2026-11", "amount": 9000}]
    assert B.advance_for(date(2026, 10, 1), adv) == 5860
    assert B.advance_for(date(2026, 12, 1), adv) == 9000
    assert B.advance_for(date(2026, 7, 1), adv) == 0


def test_degree_days_count_the_cold_days_of_a_mild_month():
    assert B.expected_hdd(0.4) == pytest.approx(15.1, abs=0.1)        # December: about the plain difference
    assert 0.5 < B.expected_hdd(14.0) < 3.0                          # May: some cold days still
    assert B.expected_hdd(25.0) < 0.05


def test_a_line_through_the_house():
    a, b = B.fit_line([(0, 10), (10, 30), (20, 50)])
    assert (a, b) == pytest.approx((10, 2))


@pytest.fixture
def house(tmp_path, monkeypatch):
    pdb = D.Database(str(tmp_path / "b.db"))
    monkeypatch.setattr(db_reader, "DB_PATH", str(tmp_path / "b.db"))
    pdb._conn.execute("INSERT INTO vehicles (id, vin, car_type) VALUES (1, 'V', 'B10')")
    pdb._conn.commit()
    start = datetime(2026, 11, 1, tzinfo=PRG)
    rows, pos = [], []
    for day in range(30):
        t_out = 10 - day * 0.5                                        # 10 → −4.5 °C
        kw = (20 + 2 * max(0, 15.5 - t_out)) / 24                     # 20 kWh + 2 kWh per degree-day
        d0 = start + timedelta(days=day)
        for q in range(96):
            rows.append((HM._iso((d0 + timedelta(minutes=15 * q)).astimezone(timezone.utc)), kw))
        for h in range(24):
            pos.append(((d0 + timedelta(hours=h)).astimezone(timezone.utc).isoformat(), t_out))
    HM.store_profile(rows)
    pdb._conn.executemany("INSERT INTO positions (vehicle_id, recorded_at, outside_temp) VALUES (1, ?, ?)", pos)
    pdb._conn.commit()
    HM.store_hdo([{"day": "2026-11-02", "intervals": [["00:00", "20:00"]]}])
    for k, v in (("tariff_price_nt", "3.49"), ("tariff_price_vt", "4.39"), ("tariff_fixed_month", "1031.67"),
                 ("billing_start", "2026-11-01"), ("billing_months", "3"),
                 ("billing_advances", json.dumps([{"from": "2026-11", "amount": 9000}]))):
        db_reader.set_setting(k, v)
    return pdb


def test_the_forecast_learns_the_house_and_settles_against_the_advances(house):
    f = B.forecast(datetime(2026, 12, 1, 0, 30, tzinfo=PRG))
    assert f["ready"] and f["model"]["per_hdd"] == pytest.approx(2.0, abs=0.05)
    nov, dec, jan = f["months"]
    assert nov["past"] and nov["actual_kwh"] == pytest.approx(sum(20 + 2 * max(0, 15.5 - (10 - d * 0.5)) for d in range(30)), rel=0.01)
    assert dec["forecast_kwh"] == pytest.approx(31 * (20 + 2 * B.expected_hdd(0.4)), rel=0.02)
    assert f["paid"] == 18000 and f["planned"] == 9000                # Nov + Dec paid, Jan to come
    assert f["balance"] == pytest.approx(27000 - f["total"])


def test_spot_prices_are_read_in_real_time_from_midnight():
    body = json.dumps({"data": {"dataLine": [{"title": "Množství (MWh)", "point": []},
                                             {"title": "15min cena (EUR/MWh)", "point": [{"x": "1", "y": 100.0}, {"x": "9", "y": 50.0}]}]}})
    rows = TC.parse_ote(date(2026, 10, 25), body, PRG)                # the autumn DST day
    assert rows == [("2026-10-24T22:00:00Z", 100.0), ("2026-10-25T00:00:00Z", 50.0)]
    assert TC.parse_cnb("15.12.2026 #240\nzemě|měna|množství|kód|kurz\nEMU|euro|1|EUR|24,490") == 24.49
    assert TC.spot_price(100.0, 25.0, 0.40, 0.38) == pytest.approx((2.5 + 0.4) * 1.21 + 0.38)


def test_offers_are_the_suppliers_part_and_spot_stays_off_by_default(house, monkeypatch):
    db_reader.set_setting("tariff_compare", json.dumps({"dist_vt": 1.15, "dist_nt": 0.38, "dist_fixed": 874.67,
                                                         "offers": [{"name": "Drahý", "nt": 3.5, "vt": 3.5, "fixed": 157},
                                                                    {"name": "Levný", "nt": 2.0, "vt": 2.5, "fixed": 157}]}))
    called = []
    monkeypatch.setattr(TC, "ensure_prices", lambda a, b: called.append(1) or 0)
    r = TC.evaluate(datetime(2026, 12, 5, tzinfo=PRG))
    names = [x["name"] for x in r["rows"]]
    assert names == ["current", "Levný", "Drahý"] and not called           # cheapest first, no OTE download
    levny = r["rows"][1]
    assert levny["nt"] == pytest.approx(2.38) and levny["vt"] == pytest.approx(3.65)
    assert levny["fixed_month"] == pytest.approx(1031.67) and levny["vs_current"] < 0


def test_the_comparison_prices_the_same_quarter_hours_three_ways(house, monkeypatch):
    db_reader.set_setting("tariff_compare", json.dumps({"spot_margin": 0.4, "dist_vt": 1.15, "dist_nt": 0.38,
                                                         "dist_fixed": 874.67, "show_spot": True,
                                                         "offers": [{"name": "Levný", "nt": 2.62, "vt": 2.85, "fixed": 157}]}))
    monkeypatch.setattr(TC, "ensure_prices", lambda a, b: 0)
    db = TC._rw()
    db.executemany("INSERT INTO ote_prices (ts, eur_mwh) VALUES (?, ?)",
                   [(HM._iso((datetime(2026, 11, 1, tzinfo=PRG) + timedelta(minutes=15 * i)).astimezone(timezone.utc)), 80.0)
                    for i in range(96 * 30)])
    db.execute("INSERT INTO cnb_eur (month, rate) VALUES ('2026-11', 25.0)")
    db.commit()
    db.close()
    r = TC.evaluate(datetime(2026, 12, 5, tzinfo=PRG))
    rows = {x["name"]: x for x in r["rows"]}
    assert r["months"] == 1 and rows["spot"]["coverage"] == pytest.approx(1.0)
    assert rows["Levný"]["vs_current"] < 0
    assert rows["spot"]["avg_kwh"] == pytest.approx((2.0 + 0.4) * 1.21 + 1.15, rel=0.2)   # mostly high tariff here
    assert TC.result()["ready"]


def test_the_cards_render(house):
    pytest.importorskip("httpx")
    from starlette.testclient import TestClient
    import main
    db_reader.set_setting("setup_complete", "1")
    db_reader.set_setting("addon_meter", "1")
    db_reader.set_setting("addon_tariffs", "1")
    c = TestClient(main.app)
    assert "billing-card" in c.get("/meter").text
    assert c.get("/api/meter/billing").status_code == 200
    assert c.get("/api/meter/compare").status_code == 200
    r = c.post("/api/meter/billing/settings", data={"billing_start": "2026-08-01", "billing_months": "12",
                                                  "adv_from": ["2026-08", "2026-11", ""], "adv_amount": ["5860", "9000", ""],
                                                  "billing_include_car": "1"})
    assert r.status_code == 200
    assert json.loads(db_reader.get_setting("billing_advances")) == [{"from": "2026-08", "amount": 5860.0}, {"from": "2026-11", "amount": 9000.0}]


def test_a_month_of_zeros_before_the_meter_started_is_not_compared(house, monkeypatch):
    # The portal sends October as zeros, as it did the days before the owner's meter was activated.
    HM.store_profile([(HM._iso((datetime(2026, 10, 1, tzinfo=PRG) + timedelta(minutes=15 * i)).astimezone(timezone.utc)), 0.0)
                      for i in range(96 * 31)])
    monkeypatch.setattr(TC, "ensure_prices", lambda a, b: 0)
    r = TC.evaluate(datetime(2026, 12, 5, tzinfo=PRG))
    assert r["months"] == 1 and r["from"] == "2026-11-01"
