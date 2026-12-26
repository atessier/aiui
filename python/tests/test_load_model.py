"""The Load model door: an explicit start for a stopped pick (C4).

A mock gateway on a free loopback port lists one running and one stopped
model; the stopped one carries the catalogue's own `start_timeout` and
`context_length`. Made-up keys only — no real gateway, no rig-switch, no
~/.config.

    .venv/bin/python -m pytest python/tests/test_load_model.py -q
"""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import rig_gateway
import ui_mode
from streamlit.testing.v1 import AppTest

PAGES = Path(__file__).resolve().parent.parent
CHAT_APP = str(PAGES / "chat" / "app_chat.py")

KEY = "gw-key-not-real"
OWNER = "gw-key-owner-not-real"
RUNNING = "main/strata"
STOPPED = "main/vlm"

CATALOG = {"machines": [{
    "name": "main", "has_rig_switch": True,
    "models": [
        {"id": RUNNING, "engine": "llama.cpp", "label": "Strata (mock)",
         "state": "active", "vision": False},
        {"id": STOPPED, "engine": "llama.cpp", "label": "Vision (mock)",
         "state": "inactive", "vision": True,
         "start_timeout": 300, "context_length": 8192},
    ],
    "families": [], "family_vision": {}},
]}


def _entry(model_id):
    for machine in CATALOG["machines"]:
        for e in machine["models"]:
            if e["id"] == model_id:
                return e
    return None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen: list = []

    def log_message(self, *a):
        pass

    def _json(self, code, body):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        Handler.seen.append(("GET", self.path,
                             self.headers.get("Authorization"), None))
        if self.path == "/catalog":
            return self._json(200, CATALOG)
        self._json(404, {"error": {"message": "no such route"}})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = {}
        Handler.seen.append(("POST", self.path, body,
                             self.headers.get("Authorization")))
        if self.path != "/switch":
            return self._json(404, {"error": {"message": "no such route"}})
        entry = _entry(str(body.get("model") or ""))
        if entry and entry.get("state") == "inactive":
            return self._json(202, {"job": {"state": "started",
                                             "target": body.get("model")}})
        self._json(409, {"error": {"message": "nothing to switch",
                                   "code": "switch_unneeded"}})


@pytest.fixture
def gw(monkeypatch):
    """The mock gateway on a loopback port, gateway mode on, made-up keys."""
    Handler.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("AIUI_GATEWAY_URL",
                       f"http://127.0.0.1:{server.server_address[1]}")
    monkeypatch.setenv("AIUI_GATEWAY_KEY", KEY)
    monkeypatch.setenv("AIUI_DEV_LOCAL", "1")
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", "127.0.0.1")
    monkeypatch.delenv("AIUI_DEV_EMAIL", raising=False)
    for var in ("K_SERVICE", "K_REVISION", "LLM_BACKENDS", "RIG_SWITCH_URL",
                "RIG_SWITCH_TOKEN", "RIG_SWITCHES", "AIUI_OWNERS",
                "AIUI_GATEWAY_OWNER_KEY"):
        monkeypatch.delenv(var, raising=False)
    rig_gateway.invalidate(force=True)
    yield server
    rig_gateway.invalidate(force=True)
    server.server_close()


def as_owner(monkeypatch):
    """This session is the owner identity: its address is listed and the
    deployment mounts the owner key."""
    monkeypatch.setenv("AIUI_DEV_EMAIL", "owner@example.com")
    monkeypatch.setenv("AIUI_OWNERS", "owner@example.com")
    monkeypatch.setenv("AIUI_GATEWAY_OWNER_KEY", OWNER)


def run_page(path):
    at = AppTest.from_file(path, default_timeout=60)
    at.session_state[ui_mode.MODE_KEY] = True   # admin mode: the machine picker
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def model_box(at):
    return next(b for b in at.sidebar.selectbox if b.label == "Model")


def pick_stopped(at):
    """Select the catalogue's stopped model and redraw the page."""
    box = model_box(at)
    stopped = next(o for o in box.options if "Vision (mock)" in o)
    box.set_value(stopped)
    at.run()
    assert not at.exception, [e.value for e in at.exception]


def button(at, label):
    for b in at.button:
        if b.label == label:
            return b
    return None


# --- the client -----------------------------------------------------------------

def test_load_model_posts_the_switch_and_returns_the_job(gw):
    body, err = rig_gateway.load_model(STOPPED)
    assert err is None and isinstance(body, dict)
    posts = [s for s in Handler.seen if s[0] == "POST"]
    assert len(posts) == 1
    assert posts[0][1] == "/switch"
    assert posts[0][2] == {"model": STOPPED}
    assert posts[0][3] == f"Bearer {KEY}"        # the session's key went out


def test_load_model_refusal_is_the_gateway_s_own_words(gw):
    body, err = rig_gateway.load_model(RUNNING)  # already running: 409
    assert body is None
    assert "nothing to switch" in err


def test_load_model_unreachable_gateway_is_an_error_string(gw, monkeypatch):
    monkeypatch.setenv("AIUI_GATEWAY_URL", "http://127.0.0.1:1")
    rig_gateway.invalidate(force=True)
    body, err = rig_gateway.load_model(STOPPED)
    assert body is None and err


# --- the panel ------------------------------------------------------------------

def test_owner_sees_the_load_button_with_note_and_context(gw, monkeypatch):
    as_owner(monkeypatch)
    at = run_page(CHAT_APP)
    pick_stopped(at)
    assert button(at, "Load model") is not None
    caps = [c.value for c in at.caption]
    assert any("start a new session after changing models" in c for c in caps), caps
    assert any("Context window: 8,192 tokens." in c for c in caps), caps


def test_clicking_load_starts_the_model_and_says_so(gw, monkeypatch):
    as_owner(monkeypatch)
    at = run_page(CHAT_APP)
    pick_stopped(at)
    button(at, "Load model").click()
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    posts = [s for s in Handler.seen if s[0] == "POST" and s[1] == "/switch"]
    assert posts and posts[0][2] == {"model": STOPPED}, posts
    shown = [c.value for c in at.caption] + [s.value for s in at.success]
    assert any("usually ready in about 5 minutes" in t for t in shown), shown


def test_a_key_without_switch_gets_no_load_door(gw):
    at = run_page(CHAT_APP)
    pick_stopped(at)
    # the picker will not keep the stopped model for a key without --switch …
    assert at.session_state[rig_gateway.MODEL_KEY] != STOPPED
    # … and no load door is drawn for it
    assert button(at, "Load model") is None
    assert not [s for s in Handler.seen if s[0] == "POST"], Handler.seen


def test_a_conversation_outgrowing_the_window_warns(gw, monkeypatch):
    as_owner(monkeypatch)
    at = AppTest.from_file(CHAT_APP, default_timeout=60)
    at.session_state[ui_mode.MODE_KEY] = True
    at.session_state["chat_messages"] = [{"role": "user", "content": "x" * 40000}]
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    pick_stopped(at)
    warns = [w.value for w in at.warning]
    assert any("8,192" in t and "tokens" in t for t in warns), warns
