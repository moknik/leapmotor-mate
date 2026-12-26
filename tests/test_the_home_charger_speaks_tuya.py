"""Fork: the home charger over the Tuya local protocol (web/tuya_local.py, web/ev_charger.py).

A fake charger on localhost plays the device's side of 3.3, 3.4 and 3.5 as tinytuya documents it:
session-key negotiation, encrypted status answers and a DP write."""
import hashlib
import hmac
import json
import socket
import struct
import threading
from datetime import datetime, timedelta, timezone

import pytest

pytest.importorskip("fastapi", reason="web needs fastapi (absent in the minimal CI test env)")
import tuya_local as T
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

KEY = b"0123456789abcdef"
DPS = {"101": 300, "102": json.dumps({"L1": [2301, 160, 37], "p": 37, "e": 52, "d": 1200, "t": 280}),
       "107": "[6, 8, 10, 13, 16]", "150": 16}


class FakeCharger:
    def __init__(self, version):
        self.version, self.written = version, []
        self.srv = socket.socket()
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(4)
        self.port = self.srv.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            threading.Thread(target=self._client, args=(c,), daemon=True).start()

    def _send(self, c, cmd, plain, key, retcode=True):
        v = self.version
        body = (b"\x00\x00\x00\x00" if retcode else b"") + plain
        if v == "3.5":
            c.sendall(T.pack(v, 7, cmd, body, key))
        elif v == "3.4":
            c.sendall(T.pack(v, 7, cmd, (b"\x00\x00\x00\x00" if retcode else b"") + T.ecb_encrypt(key, plain), key))
        else:
            c.sendall(T.pack(v, 7, cmd, b"\x00\x00\x00\x00" + T.ecb_encrypt(key, plain), key))

    def _client(self, c):
        key, buf, nonce = KEY, b"", None
        c.settimeout(5)
        try:
            while True:
                data = c.recv(4096)
                if not data:
                    return
                frames, buf = T.unpack_all(buf + data, self.version, key)
                for cmd, payload in frames:
                    if self.version == "3.5":
                        plain = payload
                    elif self.version == "3.3":            # a 3.3 CONTROL carries "3.3" + 12 bytes in clear
                        plain = T.ecb_decrypt(key, T._strip_version(payload))
                    else:
                        plain = T.ecb_decrypt(key, payload)
                    if cmd == T.NEG_START:
                        local = plain[:16]
                        nonce = b"fedcba9876543210"
                        self._send(c, T.NEG_RESP, nonce + hmac.new(KEY, local, hashlib.sha256).digest(), KEY)
                        x = bytes(a ^ b for a, b in zip(local, nonce))
                        self._next = (T.ecb_encrypt(KEY, x, pad=False) if self.version == "3.4"
                                      else AESGCM(KEY).encrypt(local[:12], x, None)[:16])
                    elif cmd == T.NEG_FINISH:
                        assert plain[:32] == hmac.new(KEY, nonce, hashlib.sha256).digest()
                        key = self._next
                    elif cmd in (T.DP_QUERY, T.DP_QUERY_NEW):
                        self._send(c, T.STATUS if self.version != "3.3" else T.DP_QUERY,
                                   json.dumps({"dps": DPS}).encode(), key)
                    elif cmd in (T.CONTROL, T.CONTROL_NEW):
                        j = T.parse_json(T._strip_version(plain))
                        dps = j.get("dps") or j["data"]["dps"]
                        self.written.append(dps)
                        self._send(c, T.STATUS, (self.version.encode() + b"\x00" * 12 if self.version != "3.3" else b"")
                                   + json.dumps({"dps": dps}).encode(), key)
        except (OSError, AssertionError):
            return
        finally:
            c.close()


@pytest.mark.parametrize("version", ["3.3", "3.4", "3.5"])
def test_status_and_a_write_in_every_version(version, monkeypatch):
    fake = FakeCharger(version)
    monkeypatch.setattr(T, "PORT", fake.port)
    dev = T.Device("devid", KEY.decode(), "127.0.0.1", "auto", timeout=4.0)
    assert dev.status()["101"] == 300
    assert dev.version == version                      # found by trying newest first
    assert dev.set({"140": True}) == {"140": True}
    assert fake.written == [{"140": True}]


def test_a_wrong_key_is_an_error_not_a_hang(monkeypatch):
    fake = FakeCharger("3.5")
    monkeypatch.setattr(T, "PORT", fake.port)
    with pytest.raises(T.TuyaError):
        T.Device("devid", "x" * 16, "127.0.0.1", "3.5", timeout=1.0).status()


# ── what the data points mean ─────────────────────────────────────────────────────────────────

import ev_charger as C


def test_the_data_points_as_numbers():
    p = C.parse(DPS)
    assert p["state"] == 300 and C.charging(p["state"]) and C.plugged(p["state"])
    assert p["power_kw"] == pytest.approx(3.7) and p["session_kwh"] == pytest.approx(5.2)
    assert p["phases"][0] == {"phase": "L1", "v": pytest.approx(230.1), "a": pytest.approx(16.0), "kw": pytest.approx(3.7)}
    assert p["presets"] == [6, 8, 10, 13, 16] and p["current_a"] == 16


def test_energy_only_while_charging_and_never_beyond_the_hold():
    t0 = datetime(2026, 12, 25, 20, 0, tzinfo=timezone.utc)
    pts = [(t0, 300, 3.6), (t0 + timedelta(minutes=15), 300, 3.6), (t0 + timedelta(minutes=30), 204, 0.0),
           (t0 + timedelta(hours=2), 300, 2.0)]
    slots = C.energy_slots(pts, t0, t0 + timedelta(hours=3))
    assert slots[t0] == pytest.approx(0.3)                       # 3.6 kW for 5 min (the hold)
    assert slots[t0 + timedelta(minutes=15)] == pytest.approx(0.3)
    assert t0 + timedelta(minutes=30) not in slots               # paused
    assert slots[t0 + timedelta(hours=2)] == pytest.approx(2.0 * 5 / 60)


def test_a_home_charge_gets_the_chargers_energy_and_its_price(tmp_path, monkeypatch):
    import db as D
    import db_reader
    pdb = D.Database(str(tmp_path / "c.db"))
    monkeypatch.setattr(db_reader, "DB_PATH", str(tmp_path / "c.db"))
    now = datetime.now(timezone.utc).replace(microsecond=0)
    s, e = now - timedelta(hours=2), now - timedelta(hours=1)
    pdb._conn.execute("INSERT INTO vehicles (id, vin, car_type) VALUES (1, 'VIN1', 'B10')")
    pdb._conn.execute("INSERT INTO charges (id, vehicle_id, started_at, ended_at, energy_added_kwh, charge_type, "
                      "location_type) VALUES (5, 1, ?, ?, 3.0, 'AC', 'AC')", (s.isoformat(), e.isoformat()))
    pdb._conn.commit()
    C.store_sample(s - timedelta(minutes=10), {"101": 101})
    for i in range(0, 60, 1):
        C.store_sample(s + timedelta(minutes=i), {"101": 300, "102": json.dumps({"p": 36, "e": i * 6 // 10})})
    retyped = []
    monkeypatch.setattr(db_reader, "update_charge_type", lambda cid, t: retyped.append((cid, t)))
    assert C.attach_wall_energy() == 1
    kwh = pdb._conn.execute("SELECT ac_energy_kwh FROM charges WHERE id = 5").fetchone()[0]
    assert kwh == pytest.approx(3.6, abs=0.1) and retyped == [(5, "HOME")]
    # …and the meter page takes the car's share from the charger from now on.
    import home_meter as HM
    car = HM.car_profile(s, e)
    assert sum(car.values()) == pytest.approx(3.6, abs=0.1)


def test_a_charge_is_billed_what_the_counter_gained_not_the_whole_session():
    """25/12/2026: the counter runs from plug-in over every pause."""
    t0 = datetime(2026, 12, 25, 11, 10, tzinfo=timezone.utc)
    m = lambda i: t0 + timedelta(minutes=i)
    later = [(m(-1), 204, 0.0, 38.0), (m(1), 300, 3.0, 38.1), (m(60), 300, 3.0, 41.0), (m(61), 204, 0.0, 41.1)]
    assert C.counter_delta(later, t0) == pytest.approx(3.1)
    assert C.counter_delta(later[1:], t0) == pytest.approx(3.0)            # nothing read before it
    fresh = [(m(-1), 101, 0.0, 41.1), (m(1), 300, 3.0, 0.1), (m(60), 300, 3.0, 3.0)]
    assert C.counter_delta(fresh, t0) == pytest.approx(3.0)                # a new session
    restarted = [(m(-1), 200, 0.0, 41.1), (m(1), 300, 3.0, 0.1), (m(60), 300, 3.0, 3.0)]
    assert C.counter_delta(restarted, t0) == pytest.approx(3.0)            # the counter fell


def test_charges_stored_with_the_whole_session_are_recounted_once(tmp_path, monkeypatch):
    import db as D
    import db_reader
    pdb = D.Database(str(tmp_path / "r.db"))
    monkeypatch.setattr(db_reader, "DB_PATH", str(tmp_path / "r.db"))
    s = datetime(2026, 12, 25, 11, 10, tzinfo=timezone.utc)
    ins = "INSERT INTO charges (id, vehicle_id, started_at, ended_at, energy_added_kwh, charge_type, location_type, ac_energy_kwh) VALUES (?, 1, ?, ?, ?, 'AC', 'HOME', ?)"
    pdb._conn.execute("INSERT INTO vehicles (id, vin, car_type) VALUES (1, 'VIN1', 'B10')")
    pdb._conn.execute(ins, (1, s.isoformat(), (s + timedelta(hours=1)).isoformat(), 2.4, 41.0))
    b = s + timedelta(hours=3)
    pdb._conn.execute(ins, (2, b.isoformat(), (b + timedelta(minutes=2)).isoformat(), 0.065, 41.1))
    pdb._conn.commit()
    C.store_sample(s - timedelta(minutes=1), {"101": 204, "102": json.dumps({"p": 0, "e": 380})})
    for i in range(61):
        C.store_sample(s + timedelta(minutes=i), {"101": 300, "102": json.dumps({"p": 30, "e": 380 + i // 2})})
    C.store_sample(s + timedelta(minutes=61), {"101": 204, "102": json.dumps({"p": 0, "e": 410})})
    C.store_sample(b - timedelta(minutes=1), {"101": 204, "102": json.dumps({"p": 0, "e": 410})})
    C.store_sample(b, {"101": 300, "102": json.dumps({"p": 20, "e": 410})})
    C.store_sample(b + timedelta(minutes=2), {"101": 204, "102": json.dumps({"p": 0, "e": 411})})
    priced = []
    monkeypatch.setattr(db_reader, "update_charge_type", lambda cid, t: priced.append(cid))
    assert C.recount_wall_energy() == 2 and priced == [1, 2]
    got = [r[0] for r in pdb._conn.execute("SELECT ac_energy_kwh FROM charges ORDER BY id")]
    assert got[0] == pytest.approx(3.0, abs=0.1) and got[1] is None        # too little to measure
    assert C.recount_wall_energy() == 0


def test_a_car_at_its_limit_is_left_asleep_until_the_limit_goes_up(tmp_path, monkeypatch):
    import command_client
    import db as D
    import db_reader
    import home_meter as HM
    import nt_charging as NT
    from zoneinfo import ZoneInfo
    D.Database(str(tmp_path / "l.db"))
    monkeypatch.setattr(db_reader, "DB_PATH", str(tmp_path / "l.db"))
    HM.store_hdo([{"day": "2026-12-25", "intervals": [["18:40", "21:40"]]}])
    monkeypatch.setattr(NT, "_limit_seen", {"at": None, "limit": None})
    sent, limit = [], {"charge_limit_percent": 86}
    monkeypatch.setattr(C, "start_and_wake", lambda *a: sent.append("start"))
    monkeypatch.setattr(db_reader, "log_command", lambda *a, **k: None)
    monkeypatch.setattr(db_reader, "get_latest_status", lambda *a, **k: {"soc": 85.7})
    monkeypatch.setattr(command_client, "get_charge_plan", lambda: limit)
    monkeypatch.setitem(C._last, "parsed", {"state": 204})
    at = lambda mi: datetime(2026, 12, 25, 18, 41, tzinfo=ZoneInfo("Europe/Prague")) + timedelta(minutes=mi)
    assert NT.tick_charger(at(0)) == "charger: car at its limit" and sent == []
    limit["charge_limit_percent"] = 100
    assert NT.tick_charger(at(5)) == "charger: car at its limit"           # asked every ten minutes
    assert NT.tick_charger(at(11)) == "charger: start" and sent == ["start"]
    # an unknown limit never holds a charge back
    monkeypatch.setattr(NT, "_limit_seen", {"at": None, "limit": None})
    monkeypatch.setattr(command_client, "get_charge_plan", lambda: None)
    assert NT.car_limit_reached(at(0)) is None


def test_a_start_by_hand_goes_before_the_plan(tmp_path, monkeypatch):
    """26/12/2026: with a departure planned, "Start charging" was stopped within a minute."""
    import db as D
    import db_reader
    import home_meter as HM
    import nt_charging as NT
    D.Database(str(tmp_path / "m.db"))
    monkeypatch.setattr(db_reader, "DB_PATH", str(tmp_path / "m.db"))
    HM.store_hdo([{"day": "2020-01-01", "intervals": [["03:00", "03:20"]]}])
    monkeypatch.setattr(NT, "in_window", lambda *a: False)                  # the high tariff
    monkeypatch.setattr(NT, "windows", lambda *a: [])
    sent = []
    monkeypatch.setattr(C, "start_and_wake", lambda *a: sent.append("start") or {})
    monkeypatch.setattr(C, "stop", lambda: sent.append("stop") or {})
    monkeypatch.setattr(db_reader, "log_command", lambda *a, **k: None)
    now = datetime.now(timezone.utc)

    def tick(state, minutes=0):
        monkeypatch.setitem(C._last, "parsed", {"state": state})
        return NT.tick_charger(now + timedelta(minutes=minutes))
    C.start_by_hand()
    assert tick(200, 1) == "charger: started by hand"                       # the car is waking up
    assert tick(300, 2) == tick(300, 300) == "charger: started by hand" and sent == ["start"]
    assert tick(204, 301) == "charger: outside window"                      # over: the plan again
    assert tick(300, 302) == "charger: stop"
    C.start_by_hand()
    C.stop_by_hand()                                                        # stopped by the owner
    assert not C.manual_running(300)
    C.start_by_hand()
    assert not C.manual_running(101)                                        # the cable came out
    monkeypatch.setattr(C, "start_and_wake", lambda *a: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        C.start_by_hand()
    assert not C.manual_running(300)                                        # nothing was started


def test_the_low_tariff_runs_on_the_charger_when_there_is_one(tmp_path, monkeypatch):
    import db as D
    import db_reader
    import home_meter as HM
    import nt_charging as NT
    from zoneinfo import ZoneInfo
    D.Database(str(tmp_path / "n.db"))
    monkeypatch.setattr(db_reader, "DB_PATH", str(tmp_path / "n.db"))
    HM.store_hdo([{"day": "2026-12-25", "intervals": [["03:00", "10:10"]]}])
    for k, v in (("nt_charging_enabled", "1"), ("charger_enabled", "1"), ("charger_host", "h"),
                 ("charger_dev_id", "d"), ("charger_local_key", "k")):
        db_reader.set_setting(k, v)
    sent = []
    monkeypatch.setattr(C, "start_and_wake", lambda *a: sent.append("start"))
    monkeypatch.setattr(C, "stop", lambda: sent.append("stop"))
    monkeypatch.setattr(db_reader, "log_command", lambda *a, **k: None)
    prg = ZoneInfo("Europe/Prague")
    C._last.update(parsed={"state": 200})
    assert NT.tick(datetime(2026, 12, 25, 3, 0, tzinfo=prg)) == "charger: outside window"    # 03:00 + 1 min
    assert NT.tick(datetime(2026, 12, 25, 3, 1, tzinfo=prg)) == "charger: start"
    assert NT.tick(datetime(2026, 12, 25, 3, 2, tzinfo=prg)) == "charger: in window"         # once per window
    C._last.update(parsed={"state": 300})
    assert NT.tick(datetime(2026, 12, 25, 10, 9, tzinfo=prg)) == "charger: stop"
    assert sent == ["start", "stop"]


def test_a_paused_car_is_woken_to_take_the_current(monkeypatch):
    import command_client
    import db_reader
    calls = []
    monkeypatch.setattr(db_reader, "log_command", lambda *a, **k: None)
    monkeypatch.setattr(command_client, "get_charge_plan", lambda: {"charge_limit_percent": 90})
    monkeypatch.setattr(command_client, "set_charge_limit", lambda p: (calls.append(p) or (True, "")))
    monkeypatch.setattr(C, "poll_once", lambda: {"state": 200})
    assert C.wake_car_if_idle(0) == "woke the car" and calls == [90]
    monkeypatch.setattr(C, "poll_once", lambda: {"state": 300})
    assert C.wake_car_if_idle(0) == "charging" and calls == [90]
    monkeypatch.setattr(C, "poll_once", lambda: {"state": 201})
    assert C.wake_car_if_idle(0) == "not plugged or complete"


# ── 15 A or 16 A: the comparison ─────────────────────────────────────────────────────────────

import charge_study as S


def test_a_change_of_current_starts_a_new_stretch():
    t0 = datetime(2026, 12, 25, 11, 0, tzinfo=timezone.utc)
    rows = [(t0 + timedelta(minutes=i), 300, 3.0, 16) for i in range(20)] + \
           [(t0 + timedelta(minutes=20 + i), 300, 3.1, 15) for i in range(20)] + \
           [(t0 + timedelta(minutes=40), 204, 0.0, 15)]
    segs = S.cut_segments(rows)
    assert [s["current_a"] for s in segs] == [16, 15]
    assert segs[0]["wall_kwh"] == pytest.approx(3.0 * 20 / 60, rel=0.05)


def test_the_summary_compares_per_current_and_battery_temperature():
    segs = [{"current_a": 16, "tmin_start": 12, "hours": 1.0, "wall_kwh": 3.0, "pack_kwh": 0.9},
            {"current_a": 15, "tmin_start": 12, "hours": 1.0, "wall_kwh": 3.1, "pack_kwh": 2.3},
            {"current_a": 16, "tmin_start": 22, "hours": 1.0, "wall_kwh": 3.4, "pack_kwh": 3.0}]
    rows = {(g["current_a"], g["band"]): g for g in S.summary(segs)}
    assert rows[(16, "10–15 °C")]["share"] == pytest.approx(0.3)
    assert rows[(15, "10–15 °C")]["pack_kw"] == pytest.approx(2.3)
    assert (16, "≥ 20 °C") in rows


def test_a_stretch_is_split_by_the_state_of_charge_and_its_weak_minutes_are_counted():
    t0 = datetime(2026, 12, 27, 3, 0, tzinfo=timezone.utc)
    at = [t0 + timedelta(minutes=i) for i in range(60)]
    soc = lambda i: 77.0 if i < 20 else 80.0 if i < 40 else 83.0  # noqa: E731
    wall = [(t, 300, 3.0) for t in at]
    pack = [(t, 0.9 if 20 <= i < 40 else 2.4, 12, 5, soc(i)) for i, t in enumerate(at)]
    got = S.by_soc(t0, t0 + timedelta(minutes=60), wall, pack)
    assert {k: (z["minutes"], z["weak_min"]) for k, z in got["zones"].items()} == \
        {"< 78 %": (20, 0), "78–82 %": (20, 20), "≥ 82 %": (20, 0)}
    assert got["weak_min"] == 20 and got["weak_soc"] == (80.0, 80.0)
    rows = S.soc_summary([{"current_a": 16, **got}, {"current_a": 16, **got}])
    assert [r["zone"] for r in rows] == ["< 78 %", "78–82 %", "≥ 82 %"]
    assert rows[1]["n"] == 2 and rows[1]["weak_min"] == 40
    assert rows[1]["share"] == pytest.approx(0.3) and rows[0]["pack_kw"] == pytest.approx(2.4)


def test_a_minute_without_the_cars_reading_is_not_weak():
    t0 = datetime(2026, 12, 27, 3, 0, tzinfo=timezone.utc)
    wall = [(t0 + timedelta(minutes=i), 300, 3.0) for i in range(30)]
    pack = [(t0 + timedelta(minutes=i), 2.4, 12, 5, 79.0) for i in range(5)]
    got = S.by_soc(t0, t0 + timedelta(minutes=30), wall, pack)
    assert got["weak_min"] == 0 and got["weak_soc"] is None and got["zones"]["78–82 %"]["minutes"] < 12


def test_the_ab_test_alternates_on_each_new_charge(tmp_path, monkeypatch):
    import db as D
    import db_reader
    D.Database(str(tmp_path / "ab.db"))
    monkeypatch.setattr(db_reader, "DB_PATH", str(tmp_path / "ab.db"))
    monkeypatch.setattr(db_reader, "log_command", lambda *a, **k: None)
    set_to = []
    monkeypatch.setattr(C, "set_current", lambda a: set_to.append(a))
    assert S.on_reading(200, 300) is None                    # test off
    db_reader.set_setting("charger_ab_test", "1")
    assert S.on_reading(200, 300) == "16 A"
    assert S.on_reading(300, 300) is None                    # same charge
    assert S.on_reading(204, 300) == "15 A"
    assert set_to == [16, 15]


def test_the_home_charging_cards_are_on_the_charges_page(tmp_path, monkeypatch):
    pytest.importorskip("httpx")
    from starlette.testclient import TestClient
    import db as D
    import db_reader
    import main
    D.Database(str(tmp_path / "ch.db"))
    monkeypatch.setattr(db_reader, "DB_PATH", str(tmp_path / "ch.db"))
    db_reader.set_setting("setup_complete", "1")
    db_reader.set_setting("charger_enabled", "1")
    db_reader.set_setting("addon_smart_charging", "1")
    c = TestClient(main.app)
    page = c.get("/charges").text
    assert "charger-status" in page and "api/departure/settings" in page and "api/charger/ab-test" in page
    assert "charger-status" not in c.get("/meter").text
