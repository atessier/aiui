"""The AI notice: on the two chat pages, once, under the input, and nowhere else.

The page runs go through streamlit's AppTest in dev mode against a keyless
mock backend on a loopback port — no real server, no real credentials, no
~/.config.
"""
import json
import sys

import pytest
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import footer
import llm_backend
import session_store
import ui_mode
from conftest import name_backend
from streamlit.testing.v1 import AppTest

PAGES = Path(__file__).resolve().parent.parent
CHAT_APP = PAGES / "chat" / "app_chat.py"
HUB_APP = PAGES / "hub.py"
ACCOUNT_APP = PAGES / "account" / "app_account.py"


def _no_firestore(monkeypatch):
    """session_store builds no client: the sessions sections say
    "Sessions disabled" and nothing reaches Google."""
    class Boom:
        @staticmethod
        def Client(**kwargs):
            raise RuntimeError("The Application Default Credentials are not available.")

    monkeypatch.setattr(session_store, "firestore", Boom)


@pytest.fixture
def dev_env(monkeypatch):
    """Dev mode is on and legitimate; no gateway, no project, no stray keys."""
    monkeypatch.setenv("AIUI_DEV_LOCAL", "1")
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", "127.0.0.1")
    monkeypatch.delenv("AIUI_DEV_EMAIL", raising=False)
    for var in ("K_SERVICE", "K_REVISION", "AIUI_GATEWAY_URL", "AIUI_GATEWAY_KEY",
                "AIUI_GATEWAY_OWNER_KEY", "AIUI_PUBLIC_URL", "AIUI_GCP_PROJECT",
                "GCP_PROJECT", "SERPER_KEY", "LLM_BACKENDS", "RIG_SWITCH_URL",
                "RIG_SWITCH_TOKEN", "RIG_SWITCH_OWNERS"):
        monkeypatch.delenv(var, raising=False)


class Backend(BaseHTTPRequestHandler):
    """A keyless mock backend: every GET answers with one model."""

    def log_message(self, *args):
        pass

    def do_GET(self):
        body = json.dumps({"object": "list",
                           "data": [{"id": "mock-model", "object": "model"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def mock_backend(no_live_rigs, monkeypatch):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Backend)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/v1"
    name_backend(monkeypatch, url)
    llm_backend.invalidate_all()
    import streamlit as st
    st.cache_resource.clear()
    yield srv.server_address[1]
    st.cache_resource.clear()
    llm_backend.invalidate_all()
    srv.server_close()


def captions(at):
    return [c.value for c in at.caption]


def bottom_captions(at):
    return [c.value for c in at.bottom.caption]


def test_the_notice_is_right_under_the_input():
    at = AppTest.from_string("import footer\nfooter.input_slots()[0].chat_input('Ask')\n")
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    kinds = [b.type for b in at.bottom if b.type in ("chat_input", "caption")]
    assert kinds == ["chat_input", "caption"]
    assert bottom_captions(at) == [footer.FOOTER_TEXT]


def test_the_chat_page_shows_the_notice_once_under_its_input(dev_env, mock_backend, monkeypatch):
    _no_firestore(monkeypatch)
    at = AppTest.from_file(str(CHAT_APP), default_timeout=90)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert len(at.bottom.chat_input) == 1
    assert captions(at).count(footer.FOOTER_TEXT) == 1, captions(at)
    assert bottom_captions(at) == [footer.FOOTER_TEXT]


@pytest.mark.parametrize("app", [HUB_APP, ACCOUNT_APP], ids=["home", "account"])
@pytest.mark.parametrize("admin", [False, True])
def test_other_pages_do_not_show_it(dev_env, monkeypatch, app, admin):
    _no_firestore(monkeypatch)
    at = AppTest.from_file(str(app), default_timeout=90)
    at.session_state[ui_mode.MODE_KEY] = admin
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert at.markdown or at.caption        # the page was drawn
    assert footer.FOOTER_TEXT not in captions(at)


def test_no_other_file_has_the_notice():
    """Key screens, the request form, the admin sections and the paused page
    can only show it by calling footer or by spelling it out."""
    users = {p.relative_to(PAGES).as_posix() for p in PAGES.rglob("*")
             if p.suffix in (".py", ".html", ".js") and "tests" not in p.parts
             and p.name != "footer.py"
             and ("import footer" in p.read_text() or footer.FOOTER_TEXT[:30] in p.read_text())}
    assert users == {"chat/app_chat.py"}


@pytest.mark.parametrize("page", ["home", "chat/app_chat.py", "account/app_account.py"])
def test_the_dev_banner_is_drawn_once(dev_env, mock_backend, monkeypatch, page):
    _no_firestore(monkeypatch)
    at = AppTest.from_file(str(HUB_APP), default_timeout=90)
    at.run()
    if page != "home":
        at.switch_page(page)
        at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert bool(at.bottom.chat_input) == ("chat" in page)       # it is that page
    assert len([m for m in at.markdown if "DEV MODE" in m.value]) == 1
