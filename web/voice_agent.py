"""Voice assistant — talk to the car in your own words (Settings → Voice assistant).

A phone shortcut dictates a sentence, POSTs it to /api/voice and reads the answer aloud. Mate asks
Claude (Messages API) with the MCP server's own tools — the same reads, and the same commands with
their two-step confirmation — runs the tools here, and returns a short spoken reply. The conversation
is kept for a few minutes per session, so "yes" answers "shall I unlock it?".

Raw HTTP on purpose: the desktop app runs a frozen Python bundle that cannot install packages, so the
Anthropic SDK is not available to it; the request shapes follow the Messages API documentation.

Off by default. Settings:
  voice_enabled "1" · voice_token (the shortcut's bearer token) · voice_api_key (encrypted) ·
  voice_model (default claude-opus-5-5) · voice_effort (default low — spoken answers, short turns) ·
  voice_instructions (the user's own standing instructions: how to address them, tone, style)

Commands to the car: the model gets a confirmation code from the first send_command call and must
ask the user; a code is honoured only in a LATER user turn than the one it was issued in, so the
model cannot ask and answer itself within one turn.
"""
from __future__ import annotations

import json
import secrets
import time
import urllib.error
import urllib.request

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2026-10-21"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MODELS = ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5")
DEFAULT_MODEL = "claude-opus-5-5"
SESSION_TTL_S = 300
MAX_INSTRUCTIONS = 2000
MAX_TOOL_ROUNDS = 8
END_WORDS = ("konec", "díky to je vše", "děkuji to je vše", "nic dalšího", "stop", "hotovo")

SYSTEM = (
    "Jsi hlasový asistent elektromobilu Leapmotor B10 v aplikaci LeapMotor Mate. Mluvíš česky "
    "a uživateli vykáš, pokud jeho vlastní pokyny níže neříkají jinak.\n"
    "Tvé odpovědi telefon čte nahlas: odpovídej krátce, jednou až třemi větami, bez markdownu, "
    "seznamů a emoji. Čísla piš tak, aby se dala přečíst (64 procent, 233 kilometrů, 3,56 koruny).\n"
    "Údaje o autě, jízdách, nabíjení a nákladech zjišťuj nástroji, nikdy si je nevymýšlej. "
    "Časy v nástrojích jsou UTC, pokud není uvedeno jinak; uživatel je v Praze.\n"
    "Příkazy do auta: nejdřív zavolej send_command bez confirmation_code, pak se uživatele zeptej "
    "jednou větou, co přesně uděláš, a skonči. Teprve až v další zprávě jasně souhlasí, zavolej "
    "send_command znovu se stejným jménem (a stupněm či procenty) a s confirmation_code. "
    "Bez výslovného souhlasu příkaz nikdy neposílej. Po odeslání řekni, co auto skutečně potvrdilo."
)


class Session:
    __slots__ = ("messages", "turn", "issued", "used_at")

    def __init__(self):
        self.messages: list = []
        self.turn = 0
        self.issued: dict[str, int] = {}     # confirmation code → user turn it was issued in
        self.used_at = time.time()


_sessions: dict[str, Session] = {}


def enabled(get_setting) -> bool:
    return (get_setting("voice_enabled", "0") == "1" and bool(get_setting("voice_token", ""))
            and bool(get_setting("voice_api_key", "")))


def new_token() -> str:
    return secrets.token_urlsafe(32)


def api_tools(tools_list: list) -> list:
    """The MCP tool list in the Messages API's shape; the last one carries the cache breakpoint so
    the tool definitions and the system prompt are cached between turns."""
    out = [{"name": t["name"], "description": t["description"], "input_schema": t["inputSchema"]}
           for t in tools_list]
    if out:
        out[-1] = {**out[-1], "cache_control": {"type": "ephemeral"}}
    return out


def system_blocks(instructions: str) -> list:
    """The fixed prompt, then the user's own instructions (how to address them, style) as a second
    block. They can shape tone and wording but not the rule that commands wait for a yes — that rule
    is enforced in code, not only asked for. The cache breakpoint sits on the last block."""
    blocks = [{"type": "text", "text": SYSTEM}]
    own = (instructions or "").strip()[:MAX_INSTRUCTIONS]
    if own:
        blocks.append({"type": "text", "text": "Vlastní pokyny uživatele (mají přednost ve způsobu "
                       "oslovení, tónu a stylu, ne v pravidlech pro příkazy do auta):\n" + own})
    blocks[-1] = {**blocks[-1], "cache_control": {"type": "ephemeral"}}
    return blocks


def _session(sid: str | None) -> tuple[str, Session]:
    now = time.time()
    for k, s in list(_sessions.items()):
        if now - s.used_at > SESSION_TTL_S:
            _sessions.pop(k, None)
    if not sid or sid not in _sessions:
        sid = sid or secrets.token_hex(8)
        _sessions[sid] = Session()
    s = _sessions[sid]
    s.used_at = now
    return sid, s


def _call(api_key: str, body: dict, post=None) -> dict:
    data = json.dumps(body).encode()
    headers = {"content-type": "application/json", "x-api-key": api_key,
               "anthropic-version": API_VERSION, "anthropic-beta": FALLBACK_BETA}
    if post:
        return post(data, headers)
    req = urllib.request.Request(API_URL, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"Claude API {e.code}: {detail}") from None


def _text(content: list) -> str:
    return " ".join(b.get("text", "") for b in content if b.get("type") == "text").strip()


def ask(text: str, sid: str | None, *, get_setting, decrypt, tools_list, run_tool, post=None) -> dict:
    """One spoken turn: the user's sentence in, Claude's short answer out (after any tool calls)."""
    text = (text or "").strip()
    sid, s = _session(sid)
    if not text:
        return {"reply": "Nerozuměl jsem, zkuste to prosím znovu.", "session": sid, "end": False}
    if text.lower().strip(" .!") in END_WORDS:
        _sessions.pop(sid, None)
        return {"reply": "Dobře, na shledanou.", "session": sid, "end": True}
    model = get_setting("voice_model", DEFAULT_MODEL)
    model = model if model in MODELS else DEFAULT_MODEL
    effort = get_setting("voice_effort", "low") or "low"
    api_key = decrypt(get_setting("voice_api_key", ""))
    if not api_key:
        return {"reply": "V nastavení Mate chybí klíč pro Claude API.", "session": sid, "end": True}

    s.turn += 1
    s.messages.append({"role": "user", "content": text})
    tools = api_tools(tools_list)
    for _ in range(MAX_TOOL_ROUNDS):
        body = {"model": model, "max_tokens": 16000,
                "system": system_blocks(get_setting("voice_instructions", "")),
                "tools": tools, "messages": s.messages,
                "output_config": {"effort": effort}, "fallbacks": "default"}
        resp = _call(api_key, body, post)
        content = resp.get("content") or []
        # Appended whole and unchanged — thinking blocks included — so the next request continues
        # this conversation as the API expects.
        s.messages.append({"role": "assistant", "content": content})
        stop = resp.get("stop_reason")
        if stop == "refusal":
            return {"reply": "Na tohle vám odpovědět nemohu.", "session": sid, "end": False}
        if stop != "tool_use":
            return {"reply": _text(content) or "Hotovo.", "session": sid,
                    "end": False, "awaiting": bool(s.issued)}
        results = []
        for block in content:
            if block.get("type") != "tool_use":
                continue
            name, args = block.get("name"), dict(block.get("input") or {})
            if name == "send_command" and args.get("confirmation_code"):
                code = str(args["confirmation_code"])
                if s.issued.get(code) is None or s.issued[code] >= s.turn:
                    data = {"sent": False, "error": "Nejdřív se uživatele zeptej a počkej na jeho "
                                                     "odpověď v další zprávě."}
                    results.append({"type": "tool_result", "tool_use_id": block["id"],
                                    "content": json.dumps(data, ensure_ascii=False), "is_error": True})
                    continue
                s.issued.pop(code, None)
            data, is_error = run_tool(name, args)
            if name == "send_command" and isinstance(data, dict) and data.get("confirmation_code"):
                s.issued[str(data["confirmation_code"])] = s.turn
            results.append({"type": "tool_result", "tool_use_id": block["id"],
                            "content": json.dumps(data, ensure_ascii=False, default=str),
                            **({"is_error": True} if is_error else {})})
        s.messages.append({"role": "user", "content": results})
    return {"reply": "Tohle se mi nepodařilo dokončit, zkuste to jinak.", "session": sid, "end": False}
