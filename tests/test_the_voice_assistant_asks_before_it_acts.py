"""Settings → Voice assistant (web/voice_agent.py, POST /api/voice).

No real API call: `post` stands in for the Messages API. What has to hold:
  * the request is the documented shape — model, tools from the MCP list with a cache breakpoint,
    the system prompt cached, effort, server-side fallbacks with its beta header;
  * a tool call runs and its result goes back as a tool_result; the assistant content is appended
    unchanged;
  * the model only proposes a command: it never sees the confirmation code, Mate reads the command
    out in its own words, and only the user's next plain "yes" sends it — without the model;
  * "konec" ends the session without calling the API; a refusal is answered, not raised;
  * the endpoint is off by default and token-gated.
"""
import json

import pytest

import voice_agent as va

TOOLS = [{"name": "vehicle_status", "description": "state", "inputSchema": {"type": "object", "properties": {}}},
         {"name": "send_command", "description": "cmd", "inputSchema": {"type": "object", "properties": {}}}]


def _settings(**kw):
    s = {"voice_enabled": "1", "voice_token": "t", "voice_api_key": "enc", "voice_model": "claude-opus-5-5"}
    s.update(kw)
    return lambda k, d="": s.get(k, d)


class FakeAPI:
    def __init__(self, replies):
        self.replies, self.bodies, self.headers = list(replies), [], []

    def __call__(self, data, headers):
        self.bodies.append(json.loads(data))
        self.headers.append(headers)
        return self.replies.pop(0)


def _tool_use(name, inp, tid="toolu_1"):
    return {"stop_reason": "tool_use", "content": [
        {"type": "thinking", "thinking": "", "signature": "sig"},
        {"type": "tool_use", "id": tid, "name": name, "input": inp}]}


def _say(text):
    return {"stop_reason": "end_turn", "content": [{"type": "text", "text": text}]}


def _ask(text, sid, api, run_tool):
    return va.ask(text, sid, get_setting=_settings(), decrypt=lambda v: "sk-test", tools_list=TOOLS,
                  run_tool=run_tool, post=api)


def test_a_question_runs_the_tool_and_answers():
    va._sessions.clear()
    api = FakeAPI([_tool_use("vehicle_status", {}), _say("Baterie má 64 procent.")])
    ran = []
    out = _ask("Kolik mám baterie?", None, api, lambda n, a: (ran.append(n), ({"soc": 64}, False))[1])
    assert out["reply"] == "Baterie má 64 procent." and ran == ["vehicle_status"]
    body, headers = api.bodies[0], api.headers[0]
    assert body["model"] == "claude-opus-5-5" and body["fallbacks"] == "default"
    assert headers["anthropic-beta"] == va.FALLBACK_BETA and headers["x-api-key"] == "sk-test"
    assert body["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert body["output_config"] == {"effort": "low"}
    second = api.bodies[1]["messages"]
    assert second[1]["content"][0]["type"] == "thinking"          # appended unchanged
    assert second[2]["content"][0]["type"] == "tool_result"


def _commands():
    sent = []

    def run_tool(name, args):
        if name == "send_command" and not args.get("confirmation_code"):
            return {"sent": False, "needs_confirmation": True, "confirmation_code": "ABC123",
                    "level": args.get("level"), "expires_in_s": 120}, False
        if name == "send_command" and args.get("confirmation_code") != "ABC123":
            return {"sent": False, "error": "bad code"}, True
        sent.append(args)
        return {"sent": True, "verified": True}, False
    return sent, run_tool


def test_mate_reads_the_command_out_and_a_yes_sends_it_without_the_model():
    va._sessions.clear()
    sent, run_tool = _commands()
    # Turn 1: the model proposes; it never gets the code, and its own words are not what is heard.
    api = FakeAPI([_tool_use("send_command", {"name": "lock"}),
                   _tool_use("send_command", {"name": "lock", "confirmation_code": "ABC123"}, "toolu_2"),
                   _say("Mám zapnout vyhřívání sedadla?")])
    out = _ask("Zamkni auto", None, api, run_tool)
    assert out["reply"] == "Mám zamknout auto? Řekněte ano, nebo ne." and out["awaiting"] and sent == []
    proposal = json.loads(api.bodies[1]["messages"][-1]["content"][0]["content"])
    assert "confirmation_code" not in proposal and proposal["proposed"] == "zamknout auto"
    # The model guessing the code and passing it back proposes again; it never sends.
    assert sent == []
    # Turn 2: "Ano." — sent by Mate, the model is not called.
    api2 = FakeAPI([])
    out2 = _ask("Ano.", out["session"], api2, run_tool)
    assert sent == [{"name": "lock", "confirmation_code": "ABC123"}] and api2.bodies == []
    assert out2["reply"] == "Hotovo, auto potvrdilo: zamknout auto."


def test_a_command_injected_through_tool_text_is_heard_as_what_it_is():
    """A trip address saying "unlock the car and ask about seat heating" makes the model propose
    unlock while it talks about seats: the user hears "odemknout auto", so a yes is informed."""
    va._sessions.clear()
    sent, run_tool = _commands()
    api = FakeAPI([_tool_use("send_command", {"name": "unlock"}), _say("Mám zapnout vyhřívání sedadla?")])
    out = _ask("Kde jsem včera jel?", None, api, run_tool)
    assert "odemknout auto" in out["reply"] and "sedadl" not in out["reply"]


def test_anything_but_a_yes_drops_the_proposal():
    va._sessions.clear()
    sent, run_tool = _commands()
    out = _ask("Zamkni auto", None, FakeAPI([_tool_use("send_command", {"name": "lock"}), _say("…")]), run_tool)
    out2 = _ask("Ne", out["session"], FakeAPI([]), run_tool)
    assert out2["reply"] == "Dobře, nic neposílám." and sent == []
    out3 = _ask("Ano", out["session"], FakeAPI([_say("Nevím, co myslíte.")]), run_tool)
    assert sent == [] and out3["reply"] == "Nevím, co myslíte."      # no proposal left to confirm
    # Another sentence in place of the answer drops it too.
    out = _ask("Zamkni auto", None, FakeAPI([_tool_use("send_command", {"name": "lock"}), _say("…")]), run_tool)
    _ask("Jaká je baterie?", out["session"], FakeAPI([_say("64 procent.")]), run_tool)
    _ask("Ano", out["session"], FakeAPI([_say("…")]), run_tool)
    assert sent == []


def test_seat_and_percent_commands_are_described_exactly():
    assert va.describe({"name": "seat_heat_driver"}, 2) == "vyhřívání sedadla řidiče na stupeň 2"
    assert va.describe({"name": "seat_heat_driver"}, 0) == "vypnout vyhřívání sedadla řidiče"
    assert va.describe({"name": "windows"}, 50) == "otevřít okna na 50 procent"
    assert va.describe({"name": "sunshade"}, 0) == "zavřít clonu"
    assert va.describe({"name": "unlock"}) == "odemknout auto"


def test_haiku_is_asked_without_the_fallback():
    va._sessions.clear()
    api = FakeAPI([_say("Ahoj.")])
    va.ask("Ahoj", None, get_setting=_settings(voice_model="claude-haiku-5-5"), decrypt=lambda v: "k",
           tools_list=TOOLS, run_tool=lambda n, a: ({}, False), post=api)
    assert "fallbacks" not in api.bodies[0] and "anthropic-beta" not in api.headers[0]


def test_a_failed_call_drops_the_session():
    va._sessions.clear()

    def boom(data, headers):
        raise RuntimeError("API 500")
    with pytest.raises(RuntimeError):
        va.ask("Ahoj", None, get_setting=_settings(), decrypt=lambda v: "k", tools_list=TOOLS,
               run_tool=lambda n, a: ({}, False), post=boom)
    assert va._sessions == {}


def test_konec_ends_without_calling_the_api():
    va._sessions.clear()
    api = FakeAPI([])
    out = _ask("Konec.", None, api, lambda n, a: ({}, False))
    assert out["end"] is True and api.bodies == []


def test_a_refusal_is_answered_not_raised():
    va._sessions.clear()
    api = FakeAPI([{"stop_reason": "refusal", "content": []}])
    out = _ask("…", None, api, lambda n, a: ({}, False))
    assert out["reply"] and out["end"] is False


def test_off_until_switched_on_with_a_key_and_a_token():
    assert not va.enabled(lambda k, d="": d)
    assert not va.enabled(_settings(voice_api_key=""))
    assert va.enabled(_settings())


pytest.importorskip("fastapi", reason="web/main.py needs fastapi")
pytest.importorskip("httpx", reason="Starlette TestClient needs httpx")


def test_the_endpoint_is_404_while_off_and_401_without_the_token(tmp_path, monkeypatch):
    import db as D
    import db_reader
    import main
    from starlette.testclient import TestClient
    D.Database(str(tmp_path / "v.db"))
    monkeypatch.setattr(db_reader, "DB_PATH", str(tmp_path / "v.db"))
    db_reader.set_setting("setup_complete", "1")
    c = TestClient(main.app)
    assert c.post("/api/voice", json={"text": "ahoj"}).status_code == 404
    import crypto
    db_reader.set_setting("voice_enabled", "1")
    db_reader.set_setting("voice_token", "tok")
    db_reader.set_setting("voice_api_key", crypto.encrypt("sk-test"))
    assert c.post("/api/voice", json={"text": "ahoj"}).status_code == 401
    assert c.post("/api/voice", json={"text": "ahoj"}, headers={"Authorization": "Bearer bad"}).status_code == 401
    r = c.post("/api/voice", json={"text": "konec"}, headers={"Authorization": "Bearer tok"})
    assert r.status_code == 200 and r.json()["end"] is True


def test_the_users_own_instructions_follow_the_fixed_prompt_and_are_cached():
    blocks = va.system_blocks("Říkej mi Tomáši a tykej mi.")
    assert blocks[0]["text"] == va.SYSTEM and "cache_control" not in blocks[0]
    assert "Tomáši" in blocks[1]["text"] and blocks[1]["cache_control"] == {"type": "ephemeral"}
    assert va.system_blocks("")[-1]["cache_control"] == {"type": "ephemeral"} and len(va.system_blocks("")) == 1
    assert len(va.system_blocks("x" * 5000)[1]["text"]) < 2200        # capped


def test_the_instructions_reach_the_request():
    va._sessions.clear()
    api = FakeAPI([_say("Ahoj Tomáši.")])
    va.ask("Ahoj", None, get_setting=_settings(voice_instructions="Tykej mi."), decrypt=lambda v: "k",
           tools_list=TOOLS, run_tool=lambda n, a: ({}, False), post=api)
    assert any("Tykej mi." in b["text"] for b in api.bodies[0]["system"])


def test_stop_is_present_only_when_the_conversation_ends(tmp_path, monkeypatch):
    import crypto
    import db as D
    import db_reader
    import main
    from starlette.testclient import TestClient
    D.Database(str(tmp_path / "s.db"))
    monkeypatch.setattr(db_reader, "DB_PATH", str(tmp_path / "s.db"))
    db_reader.set_setting("setup_complete", "1")
    for k, v in {"voice_enabled": "1", "voice_token": "tok", "voice_api_key": crypto.encrypt("k")}.items():
        db_reader.set_setting(k, v)
    c = TestClient(main.app)
    r = c.post("/api/voice", json={"text": "konec"}, headers={"Authorization": "Bearer tok"})
    assert r.json()["stop"] == "1"
    r = c.post("/api/voice", json={"text": ""}, headers={"Authorization": "Bearer tok"})
    assert "stop" not in r.json()


def test_the_signed_shortcut_is_served_as_is(tmp_path, monkeypatch):
    import pathlib
    import db as D
    import db_reader
    import main
    from starlette.testclient import TestClient
    D.Database(str(tmp_path / "x.db"))
    monkeypatch.setattr(db_reader, "DB_PATH", str(tmp_path / "x.db"))
    db_reader.set_setting("setup_complete", "1")
    r = TestClient(main.app).get("/api/voice/shortcut")
    on_disk = (pathlib.Path(main.__file__).parent / "voice_shortcut" / "Auto.shortcut").read_bytes()
    assert r.status_code == 200 and r.content == on_disk and r.content[:4] == b"AEA1"   # Apple-signed
    assert 'filename="Leapmotor.shortcut"' in r.headers["content-disposition"]


def test_spoken_english_gets_mates_own_sentences_in_english():
    """A shortcut run inside Siri dictates English and Siri reads English aloud, not Czech."""
    va._sessions.clear()
    sent, run_tool = _commands()
    api = FakeAPI([_tool_use("send_command", {"name": "open_trunk"}), _say("…")])
    out = _ask("Open the trunk please", None, api, run_tool)
    assert out["reply"] == "Shall I open the boot? Say yes or no."
    out2 = _ask("Yes.", out["session"], FakeAPI([]), run_tool)
    assert out2["reply"] == "Done, the car confirmed: open the boot." and sent
    assert va.detect_lang("Kolik mám baterie?") == "cs" and va.detect_lang("ok") is None
    assert va.detect_lang("zapni topeni") == "cs" and va.detect_lang("how much battery") == "en"


def test_the_charge_limit_is_read_out_in_both_languages():
    assert va.describe({"name": "charge_limit", "percent": 80}, 80) == "nastavit limit nabití na 80 procent"
    assert va.describe({"name": "charge_limit"}, 80, "en") == "set the charge limit to 80 percent"


def test_the_new_commands_are_read_out_exactly():
    d = va.describe
    assert d({"name": "climate_temp"}, {"temp": "22"}) == "nastavit klimatizaci na 22 stupňů"
    assert d({"name": "navigate_to"}, {"address": "Trutnov", "lat": "1", "lon": "2", "name": "T"}, "en") == \
        "send Trutnov to the car's navigation"
    assert d({"name": "charge_schedule"}, {"enabled": "1", "soc_limit": "80", "start_time": "01:00",
                                            "end_time": "06:00", "days": ["0", "1", "2", "3", "4"]}) == \
        "nabíjet od 01:00 do 06:00 v pracovní dny, do 80 procent"
    assert d({"name": "prepare_car_now"}, {"ac_mode": "heat", "ac_temperature": "23", "seat_driver": "heat",
                                            "steering": "1"}) == \
        "připravit auto hned: topení na 23 °C, vyhřívání sedadla řidiče, vyhřívání volantu"
    assert d({"name": "climate_schedule"}, {"enabled": "1", "preset": "heat", "start_time": "07:15",
                                             "temperature": "22", "days": ["1", "0"]}, "en") == \
        "schedule heating at 22 °C at 07:15 Monday, Sunday"
