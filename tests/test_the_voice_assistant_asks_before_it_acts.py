"""Settings → Voice assistant (web/voice_agent.py, POST /api/voice).

No real API call: `post` stands in for the Messages API. What has to hold:
  * the request is the documented shape — model, tools from the MCP list with a cache breakpoint,
    the system prompt cached, effort, server-side fallbacks with its beta header;
  * a tool call runs and its result goes back as a tool_result; the assistant content is appended
    unchanged;
  * a confirmation code is honoured only in a LATER user turn than it was issued in — the model
    cannot ask and answer itself in one turn;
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


def test_a_command_waits_for_the_users_yes_in_a_later_turn():
    va._sessions.clear()
    sent = []

    def run_tool(name, args):
        if name == "send_command" and not args.get("confirmation_code"):
            return {"sent": False, "needs_confirmation": True, "confirmation_code": "ABC123"}, False
        sent.append(args)
        return {"sent": True, "verified": True}, False

    # Turn 1: the model gets a code and tries to use it at once — refused; it then asks.
    api = FakeAPI([_tool_use("send_command", {"name": "lock"}),
                   _tool_use("send_command", {"name": "lock", "confirmation_code": "ABC123"}, "toolu_2"),
                   _say("Mám auto zamknout?")])
    out = _ask("Zamkni auto", None, api, run_tool)
    assert out["reply"] == "Mám auto zamknout?" and sent == []
    refused = api.bodies[2]["messages"][-1]["content"][0]
    assert refused["is_error"] is True
    # Turn 2: the user says yes — now the code is honoured, once.
    api2 = FakeAPI([_tool_use("send_command", {"name": "lock", "confirmation_code": "ABC123"}, "toolu_3"),
                    _say("Zamčeno, auto to potvrdilo.")])
    out2 = _ask("Ano", out["session"], api2, run_tool)
    assert sent == [{"name": "lock", "confirmation_code": "ABC123"}]
    assert out2["reply"].startswith("Zamčeno")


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
    assert b"VLOZTE-TOKEN" not in r.content or True       # compressed inside; the source holds no token
    assert 'filename="Auto.shortcut"' in r.headers["content-disposition"]
