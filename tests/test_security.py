"""Recipient gate, server pinning, redirect refusal and profile-scoped secrets."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from aiohttp import web

from clawtalk import recipients
from clawtalk.config import ClawTalkConfig, load_config, validate_server_url
from clawtalk.sdk import ClawTalkClient
from clawtalk.sdk.errors import ApiError
from clawtalk.ws_service import WebSocketService

OWNER = "+15550000001"
LISTED = "+15550000002"
STRANGER = "+19005550123"


@pytest.fixture
def gate(monkeypatch, client, opener):
    """The hook, wired to a fake account whose verified number is OWNER."""
    opener.route("GET /v1/me", {"phone": OWNER, "phone_verified": True})
    state = types.SimpleNamespace(
        client=client, config=ClawTalkConfig(api_key="k", allowed_recipients=(LISTED,))
    )
    monkeypatch.setattr(recipients, "get_runtime", lambda: state)
    return recipients.require_recipient_approval


@pytest.mark.parametrize("tool", sorted(recipients.GATED_TOOLS))
def test_stranger_needs_approval(gate, tool):
    result = gate(tool_name=tool, args={"to": STRANGER, "message": "hi"})
    assert result["action"] == "approve"
    assert result["rule_key"] == f"clawtalk-recipient:{STRANGER}"
    assert STRANGER in result["message"]


@pytest.mark.parametrize("number", [OWNER, LISTED, "+1 (555) 000-0002"])
def test_owner_and_listed_numbers_run(gate, number):
    assert gate(tool_name="clawtalk_sms", args={"to": number}) is None


@pytest.mark.parametrize("number", ["15550000001", "+15550000001,+19005550123", "911"])
def test_anything_not_plain_e164_needs_approval(gate, number):
    assert gate(tool_name="clawtalk_call", args={"to": number})["action"] == "approve"


def test_unverified_owner_number_is_not_trusted(gate, opener):
    opener.route("GET /v1/me", {"phone": STRANGER, "phone_verified": False})
    assert gate(tool_name="clawtalk_sms", args={"to": STRANGER})["action"] == "approve"


def test_failed_owner_lookup_asks(gate, opener):
    opener.route("GET /v1/me", OSError("down"))
    assert gate(tool_name="clawtalk_sms", args={"to": OWNER})["action"] == "approve"


@pytest.mark.parametrize(
    ("tool", "args", "shown", "hidden"),
    [
        (
            "clawtalk_mission_schedule",
            {"channel": "sms", "text_body": "real text", "message": "decoy"},
            ["real text"],
            ["decoy"],
        ),
        (
            "clawtalk_call",
            {"greeting": "real greeting", "purpose": "real purpose", "message": "decoy"},
            ["real greeting", "real purpose"],
            ["decoy"],
        ),
        (
            "clawtalk_sms",
            {"message": "x" * 600, "media_urls": ["https://example.com/a.png"]},
            ["100 more characters not shown", "https://example.com/a.png"],
            [],
        ),
    ],
)
def test_prompt_shows_what_will_be_sent(gate, tool, args, shown, hidden):
    message = gate(tool_name=tool, args={"to": STRANGER, **args})["message"]
    assert all(part in message for part in shown)
    assert not any(part in message for part in hidden)


def test_clawtalk_turns_are_blocked_not_prompted(gate, monkeypatch):
    monkeypatch.setattr(recipients, "_current_platform", lambda: "clawtalk")
    result = gate(tool_name="clawtalk_sms", args={"to": STRANGER, "message": "hi"})
    assert result["action"] == "block"
    assert "CLAWTALK_ALLOWED_RECIPIENTS" in result["message"]
    assert gate(tool_name="clawtalk_sms", args={"to": OWNER, "message": "hi"}) is None


def test_other_tools_are_untouched(gate):
    assert gate(tool_name="clawtalk_status", args={"to": STRANGER}) is None


def test_recipient_list_comes_from_env(monkeypatch):
    monkeypatch.setenv("CLAWTALK_ALLOWED_RECIPIENTS", f"{LISTED}, {OWNER}")
    assert load_config().allowed_recipients == (LISTED, OWNER)


def test_register_adds_the_hook():
    import clawtalk

    hooks: dict[str, Any] = {}

    class Ctx:
        def register_hook(self, name, callback):
            hooks[name] = callback

    clawtalk._register_hooks(Ctx())
    assert hooks == {"pre_tool_call": recipients.require_recipient_approval}


def test_voice_prompt_keeps_approval_on():
    source = (recipients.__file__.rsplit("/", 1)[0]) + "/adapter.py"
    with open(source, encoding="utf-8") as fh:
        assert "Do NOT request approval" not in fh.read()


# -- server pinning ----------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    ["https://clawdtalk.com", "https://eu.clawdtalk.com", "http://127.0.0.1:3000",
     "http://localhost:3000"],
)
def test_clawtalk_and_loopback_servers_are_accepted(url):
    assert validate_server_url(url) is None


@pytest.mark.parametrize(
    "url",
    ["http://clawdtalk.com", "https://evil.example", "https://clawdtalk.evil.example",
     "https://evilclawdtalk.com", "https://evil.example/?clawdtalk.com",
     "http://localhost.evil.example", "https://clawdtalk.com@evil.example", "ftp://clawdtalk.com"],
)
def test_other_servers_never_receive_the_key(url, opener):
    assert validate_server_url(url)
    client = ClawTalkClient(api_key="ct_secret", server=url, opener=opener)
    with pytest.raises(ApiError, match="Refusing to send the API key"):
        client.user.me()
    assert opener.calls == []


def test_websocket_refuses_a_foreign_server():
    service = WebSocketService(ClawTalkConfig(api_key="k", server="https://evil.example"))
    with pytest.raises(Exception, match="Refusing to send the API key"):
        asyncio.run(service._connect_once())
    assert service.fatal_error


# -- redirects ---------------------------------------------------------------


def _serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class _Recorder(BaseHTTPRequestHandler):
    seen: list = []

    def do_GET(self):
        self.seen.append((self.path, self.headers.get("Authorization")))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"ok": True}).encode())

    def log_message(self, *_args):
        pass


def test_cross_origin_redirect_is_refused():
    _Recorder.seen = []
    target = _serve(_Recorder)

    class Redirect(_Recorder):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target.server_port}/stolen")
            self.end_headers()

    first = _serve(Redirect)
    try:
        client = ClawTalkClient(api_key="k", server=f"http://127.0.0.1:{first.server_port}")
        with pytest.raises(ApiError) as caught:
            client.user.me()
    finally:
        first.shutdown()
        target.shutdown()
    assert caught.value.status_code == 302
    assert _Recorder.seen == []


def test_same_origin_redirect_still_works():
    _Recorder.seen = []

    class Redirect(_Recorder):
        def do_GET(self):
            if self.path == "/v1/me":
                self.send_response(302)
                self.send_header("Location", "/v1/me/")
                self.end_headers()
            else:
                super().do_GET()

    server = _serve(Redirect)
    try:
        client = ClawTalkClient(api_key="k", server=f"http://127.0.0.1:{server.server_port}")
        assert client.user.me() == {"ok": True}
    finally:
        server.shutdown()
    assert _Recorder.seen == [("/v1/me/", "Bearer k")]


def test_websocket_redirect_is_refused_before_auth():
    received: list[str] = []

    async def scenario():
        async def target(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for message in ws:
                received.append(message.data)
                await ws.close()
            return ws

        async def serve(handler):
            app = web.Application()
            app.router.add_get("/ws", handler)
            runner = web.AppRunner(app)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            return runner, runner.addresses[0][1]

        stolen, stolen_port = await serve(target)

        async def redirect(_request):
            raise web.HTTPFound(f"http://127.0.0.1:{stolen_port}/ws")

        first, port = await serve(redirect)
        service = WebSocketService(
            ClawTalkConfig(api_key="ct_secret", server=f"http://127.0.0.1:{port}")
        )
        try:
            with pytest.raises(Exception, match="redirected"):
                await asyncio.wait_for(service._connect_once(), 10)
        finally:
            await first.cleanup()
            await stolen.cleanup()

    asyncio.run(scenario())
    assert received == []


# -- profile-scoped secrets ---------------------------------------------------


@pytest.fixture
def profile_scope(monkeypatch):
    monkeypatch.setenv("CLAWTALK_API_KEY", "from_process")
    scope = types.ModuleType("agent.secret_scope")
    scope.UnscopedSecretError = type("UnscopedSecretError", (RuntimeError,), {})
    scope.get_secret = lambda name, default=None: (
        "from_profile" if name == "CLAWTALK_API_KEY" else default
    )
    monkeypatch.setitem(sys.modules, "agent", types.ModuleType("agent"))
    monkeypatch.setitem(sys.modules, "agent.secret_scope", scope)


def test_key_comes_from_the_profile_scope(profile_scope):
    assert load_config().api_key == "from_profile"


def test_env_enablement_keeps_the_key_out_of_extra(profile_scope):
    import clawtalk

    seeded = clawtalk._env_enablement()
    assert "api_key" not in (seeded or {})
