"""The Chat page end to end with the MCP tools: what is offered, what the
model is told, and what the user sees — against a mock gateway and the mock
proxy, both on 127.0.0.1 with ephemeral ports. Nothing real is reached and the
gateway key is a made-up value.

The gateway mock scripts two rounds: the first answers with two tool calls (one
listed picture tool, one name that is not on the list at all), the second with
the answer. Every request body is kept, so the tests read what the model was
actually sent — the tool list and the system message — instead of trusting the
page.

Run:  .venv/bin/python -m pytest python/tests/test_mcp_page.py -q
"""
from __future__ import annotations

import json
import os
import sys
import threading
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from streamlit.testing.v1 import AppTest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mcp_tools                                     # noqa: E402
import rig_gateway                                   # noqa: E402
import ui_mode                                       # noqa: E402
from mcp_mock import CALLS, served, start_proxy      # noqa: E402

CHAT_APP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "chat", "app_chat.py")
KEY = "mcp-page-test-key-not-real"
REPLY = "Here is the fox."
PICTURE = "http://127.0.0.1:8092/generated/test-picture.png"

CATALOG = {
    "machines": [
        {"name": "CA-1", "display_name": "CA-1", "location_label": "Québec, Canada",
         "lat": 54.0, "lon": -70.0, "has_rig_switch": False, "auto_switch": False,
         "reachable": True, "hold_until": None, "families": [],
         "family_vision": {},
         "models": [
             {"id": "CA-1/strata", "engine": "strata", "label": "Strata (mock)",
              "state": "active", "restricted": False, "family": None, "vision": False},
         ]},
    ],
    "families": [],
}


def _chunk(delta, finish=None):
    return {"id": "c1", "object": "chat.completion.chunk", "model": "CA-1/strata",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    requests = []

    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/catalog":
            return self._json(200, CATALOG)
        self._json(404, {"error": {"message": "no route"}})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(n) or b"{}")
        Handler.requests.append(body)
        if self.path != "/v1/chat/completions":
            return self._json(404, {"error": {"message": "no route"}})
        round_no = sum(1 for r in Handler.requests if r.get("stream"))
        chunks = ([_chunk({"tool_calls": [
                       {"index": 0, "id": "call_1", "type": "function",
                        "function": {"name": "sd-image-async__generate_image",
                                     "arguments": ""}},
                       {"index": 1, "id": "call_2", "type": "function",
                        "function": {"name": "ddg-search__search",
                                     "arguments": ""}}]}, None),
                   _chunk({"tool_calls": [
                       {"index": 0, "function": {"arguments":
                           '{"prompt": "a red fox in snow"}'}}]}, None),
                   _chunk({"tool_calls": [
                       {"index": 1, "function": {"arguments":
                           '{"query": "red fox"}'}}]}, None),
                   _chunk({}, "tool_calls")]
                  if round_no == 1 else
                  [_chunk({"content": REPLY}, None), _chunk({}, "stop")])
        sse = "".join("data: " + json.dumps(c) + "\r\n\r\n" for c in chunks) + "data: [DONE]\r\n\r\n"
        raw = sse.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("X-Rig-Machine", "CA-1")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture(scope="module")
def proxy():
    p = start_proxy()
    yield p.url
    p.stop()


@pytest.fixture
def gateway_env(monkeypatch):
    """Gateway mode on, dev mode on (so the owner may toggle), a made-up key."""
    monkeypatch.setenv("AIUI_DEV_LOCAL", "1")
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", "127.0.0.1")
    for var in ("K_SERVICE", "K_REVISION", "AIUI_DEV_EMAIL", "AIUI_OWNERS",
                "LLM_BACKENDS", "RIG_SWITCHES", "RIG_SWITCH_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    yield monkeypatch
    rig_gateway.invalidate(force=True)


@pytest.fixture
def both(gateway_env, proxy, monkeypatch):
    """The mock proxy as the tool source, the mock gateway as the model."""
    Handler.requests = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("AIUI_MCP_URL", proxy)
    monkeypatch.setenv("AIUI_GATEWAY_URL", f"http://127.0.0.1:{srv.server_address[1]}")
    monkeypatch.setenv("AIUI_GATEWAY_KEY", KEY)
    CALLS.clear()
    rig_gateway.invalidate(force=True)
    try:
        yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


def send(url, admin=False):
    """One turn on the Chat page: ask, get the tool calls answered, read back."""
    at = AppTest.from_file(CHAT_APP, default_timeout=90)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    if admin:
        at.session_state[ui_mode.MODE_KEY] = True
        at.run()
    at.chat_input[0].set_value("Draw me a red fox in the snow.")
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert not at.error, [e.value for e in at.error]
    return at


def captions(at):
    return [str(c.value) for c in at.caption]


# --- what the model is sent ------------------------------------------------------------

def test_only_the_allowed_tools_reach_the_model(both):
    send(both)
    first = Handler.requests[0]
    assert [t["function"]["name"] for t in first["tools"]] == \
        ["safe-web__web_search", "universal_fetch__fetch_search",
         "sd-image-async__generate_image", "sd-image-hq__generate_image",
         "shopping_search", "fetch_url"]
    assert first["tool_choice"] == "auto"
    # the round ran through the proxy: the picture tool served, the refused one never did
    assert served() == [("sd-image-async", "generate_image")]


def test_the_model_is_told_the_date_and_that_tools_beat_its_memory(both):
    send(both)
    system = Handler.requests[0]["messages"][0]
    assert system["role"] == "system"
    assert date.today().isoformat() in system["content"]
    assert "live data" in system["content"] and "training" in system["content"]


def test_without_the_web_switch_no_tools_are_offered(both):
    at = send(both)
    web = next(t for t in at.sidebar.toggle if "Web access" in str(t.label))
    web.set_value(False)                       # 🌐 Web access off
    at.run()
    assert not at.exception
    at.chat_input[0].set_value("Hello.")
    at.run()
    assert not at.exception
    last = Handler.requests[-1]
    assert "tools" not in last
    assert date.today().isoformat() not in last["messages"][0]["content"]


# --- what the user sees --------------------------------------------------------------------

def test_the_picture_is_rendered_under_the_answer(both):
    at = send(both)
    assert any(PICTURE in str(m.value) for m in at.markdown), [m.value for m in at.markdown]
    turn = at.session_state["chat_messages"][-1]
    assert turn["steps"][0]["kind"] == "image"
    assert turn["steps"][0]["image"].endswith(".png)")
    assert mcp_tools.render_images(turn["steps"]) == [turn["steps"][0]["image"]]


def test_a_tool_that_is_not_on_the_list_is_shown_as_unavailable(both):
    at = send(both)
    steps = at.session_state["chat_messages"][-1]["steps"]
    refused = next(s for s in steps if s["kind"] == "refused")
    assert refused["ok"] is False
    lines = captions(at)
    # in user mode: that it failed, and no more
    assert any("Not allowed: ddg-search__search" in c and "unavailable" in c for c in lines)
    assert not any("not on the list" in c for c in lines)


def test_an_admin_sees_why_a_tool_failed(both):
    at = send(both, admin=True)
    lines = captions(at)
    assert any("Not allowed: ddg-search__search" in c and "not on the list" in c
               for c in lines), lines


def test_the_tool_list_is_read_once_per_session(both, monkeypatch):
    """Two turns in one session: the proxy is asked what tools it has on the
    first, and the second turn reuses that list."""
    asked = []
    real = mcp_tools.list_tools

    def counting(url, server, timeout=30.0):
        asked.append(server)
        return real(url, server, timeout)

    monkeypatch.setattr(mcp_tools, "list_tools", counting)
    at = AppTest.from_file(CHAT_APP, default_timeout=90)
    at.run()
    at.chat_input[0].set_value("Draw me a red fox in the snow.")
    at.run()
    assert not at.exception
    assert asked == ["safe-web", "universal_fetch", "sd-image-async", "sd-image-hq", "grocery"]  # the first turn asked

    at.chat_input[0].set_value("And a second fox.")
    at.run()
    assert not at.exception
    assert asked == ["safe-web", "universal_fetch", "sd-image-async", "sd-image-hq", "grocery"]  # and not again