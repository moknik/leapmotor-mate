"""Fork: Settings → Add-ons (web/addons.py): off means no menu, no card, no tool, nothing in the background."""
import json

import pytest

pytest.importorskip("fastapi", reason="web needs fastapi (absent in the minimal CI test env)")
import addons
import db as D
import db_reader
import departure
import home_meter
import mcp_server
import nt_charging
import sensibo


@pytest.fixture
def mate(tmp_path, monkeypatch):
    pdb = D.Database(str(tmp_path / "a.db"))
    monkeypatch.setattr(db_reader, "DB_PATH", str(tmp_path / "a.db"))
    pdb._conn.execute("INSERT INTO vehicles (id, vin, car_type) VALUES (1, 'V', 'B10')")
    pdb._conn.commit()
    db_reader.set_setting("setup_complete", "1")


@pytest.fixture
def client(mate):
    pytest.importorskip("httpx")
    from starlette.testclient import TestClient
    import main
    return TestClient(main.app)


def _on():
    return {a for a in addons.ADDONS if addons.on(a)}


def test_a_new_install_has_only_the_weather(client):
    assert _on() == {"weather"}
    page = client.get("/").text
    assert 'href="meter"' not in page and 'href="climate"' not in page and "api/briefing/card" not in page
    for url in ("/meter", "/climate"):
        r = client.get(url, follow_redirects=False)
        assert r.status_code == 307 and r.headers["location"].endswith("/settings")
    charges = client.get("/charges").text
    assert "charger_enabled" not in charges and "nt_charging_enabled" not in charges and "dep_enabled" not in charges
    assert client.get("/settings").text.count('name="addon"') == len(addons.ADDONS)
    names = {t["name"] for t in mcp_server.tools_list()}
    assert "vehicle_status" in names and not names & {"home_meter", "home_control", "briefing"}


def test_an_install_that_used_them_keeps_them(mate):
    db_reader.set_setting("cez_username", "x")
    assert _on() == {"weather", "meter", "tariffs", "smart_charging", "briefing"}
    db_reader.set_setting("sensibo_api_key", "k")
    db_reader.set_setting("charger_host", "h")
    assert _on() == set(addons.ADDONS)


def test_the_form_switches_on_what_an_add_on_needs_and_guesses_nothing_after(client):
    r = client.post("/api/settings/addons", data={"addon": ["tariffs", "nonsense"]})
    assert r.status_code == 200 and _on() == {"tariffs", "meter"}
    db_reader.set_setting("departure", json.dumps({"enabled": True}))
    assert not addons.on("smart_charging")
    page = client.get("/meter").text
    assert "billing-card" in page and "compare-card" in page and 'href="climate"' not in page
    client.post("/api/settings/addons", data={"addon": ["meter"]})
    assert "billing-card" not in client.get("/meter").text


def test_an_add_on_switched_off_does_nothing_even_when_its_own_switch_is_on(mate):
    for k in ("home_meter_enabled", "nt_charging_enabled", "sensibo_enabled"):
        db_reader.set_setting(k, "1")
    db_reader.set_setting("departure", json.dumps({"enabled": True}))
    db_reader.set_setting("briefing", json.dumps({"enabled": True}))
    import briefing
    checks = (home_meter.enabled, nt_charging.enabled, sensibo.enabled,
              lambda: departure.settings()["enabled"], lambda: briefing.settings()["enabled"])
    assert all(c() for c in checks)
    addons.save(set())
    assert _on() == set() and not any(c() for c in checks)
    assert db_reader.get_setting("nt_charging_enabled") == "1"          # kept for the next time


def _turned_down(monkeypatch, target_now):
    db_reader.set_setting("sensibo_enabled", "1")
    db_reader.set_setting("sensibo_tariff_saved", json.dumps(
        {"p": {"before": {"on": True, "targetTemperature": 22}, "left": {"on": True, "targetTemperature": 20}}}))
    sent = []
    monkeypatch.setattr(sensibo, "pods", lambda: [{"id": "p", "on": True, "target_c": target_now}])
    monkeypatch.setattr(sensibo, "set_state", lambda pod, **ch: sent.append((pod, ch)))
    return sent


def test_a_unit_mate_turned_down_is_set_back_before_the_air_conditioning_goes_off(mate, monkeypatch):
    sent = _turned_down(monkeypatch, 20)
    addons.save(set())
    assert sent == [("p", {"on": True, "targetTemperature": 22})]
    assert json.loads(db_reader.get_setting("sensibo_tariff_saved")) == {} and not addons.on("climate")


def test_a_unit_changed_by_hand_is_left_alone(mate, monkeypatch):
    sent = _turned_down(monkeypatch, 24)
    addons.save(set())
    assert sent == [] and not addons.on("climate")


def test_the_air_conditioning_stays_on_when_the_unit_cannot_be_set_back(mate, monkeypatch):
    _turned_down(monkeypatch, 20)
    monkeypatch.setattr(sensibo, "pods", lambda: (_ for _ in ()).throw(OSError("offline")))
    assert addons.save(set())["failed"] == ["climate"] and addons.on("climate")


def test_offers_are_not_priced_without_the_regulated_part(mate):
    import tariff_compare
    s = tariff_compare.settings()
    assert s["dist_nt"] is None and s["dist_vt"] is None and s["dist_fixed"] is None
