"""Gateway mode: the shared picker and both pages, against a mock gateway.

Everything here stays on 127.0.0.1 (an ephemeral port, never a fixed one, so a
running gateway or rig-switch is untouched) and the key is a made-up value.
No real machine, no engine URL, no rig-switch token is read: the tests that
must prove that patch `llm_backend` and `rig_switch` to raise.

    .venv/bin/python -m pytest python/tests/test_gateway_mode.py -q

`st.chat_input` cannot be driven from AppTest, so the send path is exercised
through the same calls the page makes (`rig_gateway.client()` for the Chat
page, `rig_gateway.chat_openai_kwargs()` for the command-line apps) plus the page's own
refusal rendering, which is a plain function call.
"""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
PY = os.path.dirname(HERE)
sys.path.insert(0, PY)

import llm_backend          # noqa: E402
import rig_gateway          # noqa: E402
import rig_switch           # noqa: E402

CHAT_APP = os.path.join(PY, "chat", "app_chat.py")
HUB = os.path.join(PY, "hub.py")

KEY = "gateway-mode-test-key-not-real"
# A second, different made-up value: the owner identity's key. The mock serves
# both, and records which one each request carried, so a test can tell an
# owner session's requests from everyone else's.
OWNER = "gateway-owner-key-not-real"
REPLY = "mock reply from the gateway"

# Two machines, as the gateway would list them for one key: a running text
# model, a model that sees images and is not running, a family whose members
# all see, and a second machine with one running vision model.
CATALOG = {"machines": [
    {"name": "main", "has_rig_switch": True, "auto_switch": True, "models": [
        {"id": "main/strata", "engine": "strata", "label": "Strata (mock)",
         "state": "active", "restricted": False, "family": None, "vision": False},
        {"id": "main/vlm", "engine": "llama.cpp", "label": "Vision model (mock)",
         "state": "inactive", "restricted": False, "family": None, "vision": True},
        {"id": "main/qwen4-vl", "engine": "llama.cpp", "label": "Family member (mock)",
         "state": "inactive", "restricted": False, "family": "qwen4-vl", "vision": True},
        {"id": "main/qwen4-blind", "engine": "llama.cpp", "label": "Blind member (mock)",
         "state": "active", "restricted": False, "family": "qwen4-blind", "vision": False},
     ],
        "families": ["qwen4-vl", "qwen4-blind"],
        "family_vision": {"qwen4-vl": True, "qwen4-blind": False}},
    {"name": "rig2", "has_rig_switch": True, "auto_switch": True, "models": [
        {"id": "rig2/llama-qwen4", "engine": "llama.cpp", "label": "Qwen4-35B (mock)",
         "state": "active", "restricted": False, "family": None, "vision": True},
     ],
        "families": [], "family_vision": {}},
]}


def running_model(model_id: str) -> bool:
    for m in CATALOG["machines"]:
        for entry in m["models"]:
            if entry["id"] == model_id:
                return entry["state"] == "active"
    return False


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

    def _auth(self):
        token = self.headers.get("Authorization") or ""
        return token[7:] if token.startswith("Bearer ") else ""

    def do_GET(self):
        # last slot: the X-Rig-End-User header, if the request carried one
        Handler.seen.append(("GET", self.path, self._auth(), None,
                             self.headers.get("X-Rig-End-User")))
        if self._auth() not in (KEY, OWNER):
            return self._json(401, {"error": {"message": "bad key", "code": "invalid_api_key"}})
        if self.path == "/catalog":
            return self._json(200, CATALOG)
        self._json(404, {"error": {"message": "no such path", "code": "not_found"}})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = {}
        Handler.seen.append(("POST", self.path, self._auth(), body,
                             self.headers.get("X-Rig-End-User")))
        if self._auth() not in (KEY, OWNER):
            return self._json(401, {"error": {"message": "bad key", "code": "invalid_api_key"}})
        if self.path != "/v1/chat/completions":
            return self._json(404, {"error": {"message": "no such path", "code": "not_found"}})
        model = str(body.get("model") or "")
        if running_model(model):
            return self._json(200, {"id": "chatcmpl-mock", "object": "chat.completion",
                                    "model": model,
                                    "choices": [{"index": 0, "message": {"role": "assistant",
                                                                         "content": REPLY}}],
                                    "usage": {"prompt_tokens": 3, "completion_tokens": 4}})
        # A model this key may not start: the gateway's own 409, as it came.
        return self._json(409, {"error": {
            "message": f"{model} is not running and this key may not switch it",
            "code": "model_not_running", "running": ["main/strata"], "hold_until": 12345}})


@pytest.fixture
def gateway(monkeypatch):
    """A mock gateway on a free loopback port, and gateway mode switched on."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    Handler.seen = []
    monkeypatch.setenv("AIUI_GATEWAY_URL", f"http://127.0.0.1:{server.server_address[1]}")
    monkeypatch.setenv("AIUI_GATEWAY_KEY", KEY)
    # dev mode is the only way past require_login without Google
    monkeypatch.setenv("AIUI_DEV_LOCAL", "1")
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", "127.0.0.1")
    for var in ("K_SERVICE", "K_REVISION", "LLM_BACKENDS", "RIG_SWITCH_TOKEN",
                "RIG_SWITCHES", "STRATA_API_KEY", "QWEN_API_KEY", "RIG2_API_KEY",
                "AIUI_DEV_EMAIL", "AIUI_OWNERS", "AIUI_GATEWAY_OWNER_KEY"):
        monkeypatch.delenv(var, raising=False)
    rig_gateway.invalidate(force=True)
    yield f"http://127.0.0.1:{server.server_address[1]}"
    rig_gateway.invalidate(force=True)
    server.shutdown()
    server.server_close()


def run_app(path, **kwargs):
    """Run a page as an admin-mode session: the Chat page's detailed picker
    is the admin one (user mode gets the
    model-first picker — test_ui_mode.py and the B tests cover that)."""
    from streamlit.testing.v1 import AppTest
    import ui_mode
    at = AppTest.from_file(path, default_timeout=60)
    at.session_state[ui_mode.MODE_KEY] = True
    at.run(**kwargs)
    assert not at.exception, [e.value for e in at.exception]
    return at


def boxes(at):
    return {b.label: b for b in at.sidebar.selectbox}


def captions(at):
    return [c.value for c in at.caption]


# --- the shared picker --------------------------------------------------------

def test_both_machines_and_their_models_are_listed(gateway):
    at = run_app(CHAT_APP)
    backend, model = boxes(at)["Server"], boxes(at)["Model"]
    assert list(backend.options) == ["Main rig", "rig2"]   # the gateway's order
    assert backend.value == "Main rig"
    # What the key may use, and what state each model is in. This session's
    # key may not switch anything, so the stopped models read "not available
    # right now" — the gateway would refuse a request for them.
    assert list(model.options) == ["Strata (mock) — running",
                                   "Vision model (mock) — not available right now",
                                   "Family member (mock) — not available right now",
                                   "Blind member (mock) — running"]


def test_an_owner_session_sees_the_switchable_labels(gateway, monkeypatch):
    """The same catalogue for an owner session (address in AIUI_OWNERS, owner
    key mounted): the stopped models read "available · starts in ~2 min" and are
    selectable — and the catalog request went out with the owner key."""
    monkeypatch.setenv("AIUI_DEV_EMAIL", "owner@example.com")
    monkeypatch.setenv("AIUI_OWNERS", "owner@example.com")
    monkeypatch.setenv("AIUI_GATEWAY_OWNER_KEY", OWNER)
    at = run_app(CHAT_APP)
    model = boxes(at)["Model"]
    assert list(model.options) == ["Strata (mock) — running",
                                   "Vision model (mock) — available · starts in ~2 min",
                                   "Family member (mock) — available · starts in ~2 min",
                                   "Blind member (mock) — running"]
    cats = [row for row in Handler.seen if row[0] == "GET" and row[1] == "/catalog"]
    assert cats and all(row[2] == OWNER for row in cats), cats


def test_a_fresh_session_opens_on_the_running_model(gateway):
    """No choice in the session yet: the picker opens on the first machine's
    running model, and picking another *running* model is what the request
    will use."""
    chat = run_app(CHAT_APP)
    assert chat.session_state[rig_gateway.BACKEND_KEY] == "main"
    assert chat.session_state[rig_gateway.MODEL_KEY] == "main/strata"
    boxes(chat)["Model"].set_value("Blind member (mock) — running")
    chat.run()
    assert chat.session_state[rig_gateway.MODEL_KEY] == "main/qwen4-blind"


def test_a_stopped_model_is_warned_about_and_never_requested(gateway):
    """A session whose key may not switch: picking a stopped model is refused
    in the picker — a warning saying why, the choice falls back to a running
    model, and no request for the stopped one goes out."""
    chat = run_app(CHAT_APP)
    boxes(chat)["Model"].set_value("Vision model (mock) — not available right now")
    chat.run()
    assert not chat.exception, [e.value for e in chat.exception]
    warnings = [w.value for w in chat.warning]
    assert any("main/vlm" in w and "not available right now" in w
               and "cannot start a stopped model" in w for w in warnings), warnings
    assert chat.session_state[rig_gateway.MODEL_KEY] == "main/strata"
    posts = [row for row in Handler.seen if row[0] == "POST"]
    assert not posts, posts
    # the next run puts the box back on the fallback, no warning repeated
    chat.run()
    assert not chat.exception, [e.value for e in chat.exception]
    assert boxes(chat)["Model"].value == "Strata (mock) — running"
    assert not [w for w in chat.warning if "cannot start a stopped model" in w.value]


def test_an_owner_session_may_pick_a_stopped_model(gateway, monkeypatch):
    """The owner identity's key can start a stopped model, so the owner
    session's pick stands — and the request carries the owner key."""
    monkeypatch.setenv("AIUI_DEV_EMAIL", "owner@example.com")
    monkeypatch.setenv("AIUI_OWNERS", "owner@example.com")
    monkeypatch.setenv("AIUI_GATEWAY_OWNER_KEY", OWNER)
    chat = run_app(CHAT_APP)
    boxes(chat)["Model"].set_value("Vision model (mock) — available · starts in ~2 min")
    chat.run()
    assert not chat.exception, [e.value for e in chat.exception]
    assert chat.session_state[rig_gateway.MODEL_KEY] == "main/vlm"
    assert not [w for w in chat.warning if "cannot start a stopped model" in w.value]


def test_the_choice_is_kept_when_another_page_was_open(gateway):
    """The hub keeps one session across pages."""
    from streamlit.testing.v1 import AppTest
    import ui_mode
    at = AppTest.from_file(HUB, default_timeout=60)
    at.session_state[ui_mode.MODE_KEY] = True
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    at.switch_page("chat/app_chat.py").run()
    assert not at.exception, [e.value for e in at.exception]
    boxes(at)["Server"].set_value("rig2")
    at.run()
    assert at.session_state[rig_gateway.BACKEND_KEY] == "rig2"
    at.switch_page("account/app_account.py").run()
    at.switch_page("chat/app_chat.py").run()
    assert not at.exception, [e.value for e in at.exception]
    assert boxes(at)["Server"].value == "rig2"
    assert boxes(at)["Model"].value == "Qwen4-35B (mock) — running"


def test_a_vision_model_is_offered_an_upload_and_a_text_model_is_not(gateway, monkeypatch):
    # An owner session: "Vision model (mock)" is stopped, so only the owner's
    # key may pick it — and it sees, so the upload box appears for it.
    monkeypatch.setenv("AIUI_DEV_EMAIL", "owner@example.com")
    monkeypatch.setenv("AIUI_OWNERS", "owner@example.com")
    monkeypatch.setenv("AIUI_GATEWAY_OWNER_KEY", OWNER)
    at = run_app(CHAT_APP)
    # "Vision model (mock)" sees: no "cannot read images" note, and the badge
    boxes(at)["Model"].set_value("Vision model (mock) — available · starts in ~2 min")
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert any(c.split(" · ")[0] == "vision" for c in captions(at))
    assert not any("cannot read images" in c for c in captions(at))

    boxes(at)["Model"].set_value("Strata (mock) — running")
    at.run()
    assert any("cannot read images" in c for c in captions(at))
    assert not any(c.split(" · ")[0] == "vision" for c in captions(at))


def test_a_family_is_listed_separately_and_carries_its_own_vision(gateway):
    at = run_app(CHAT_APP)
    family = boxes(at)["Family"]
    assert list(family.options) == ["— a model above —",
                                    "qwen4-vl — every member sees images",
                                    "qwen4-blind — text only"]
    family.set_value("qwen4-vl — every member sees images")
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    # the family, not the model box, is what a request will use
    assert at.session_state[rig_gateway.FAMILY_KEY] == "qwen4-vl"
    assert any("main/qwen4-vl" in c for c in captions(at))
    assert any(c.split(" · ")[0] == "vision" for c in captions(at))

    boxes(at)["Family"].set_value("qwen4-blind — text only")
    at.run()
    assert at.session_state[rig_gateway.FAMILY_KEY] == "qwen4-blind"
    assert any("cannot read images" in c for c in captions(at))

    # back to a model: the family stops deciding
    boxes(at)["Family"].set_value("— a model above —")
    at.run()
    assert at.session_state[rig_gateway.FAMILY_KEY] == ""
    assert any("main/strata" in c for c in captions(at))


def test_gateway_mode_reads_no_backend_list_and_no_rig_switch(gateway, monkeypatch):
    """Rule: while gateway mode is on, nothing looks at llm_backends, the
    rig-switch tokens or an engine URL."""
    def refuse(*a, **k):
        raise AssertionError("gateway mode reached a direct backend path")

    for name in ("backend_status", "pick", "list_models", "chat_client", "chat_openai_kwargs"):
        monkeypatch.setattr(llm_backend, name, refuse)
    for name in ("instances", "catalog_for", "can_auto_switch", "current", "is_owner"):
        monkeypatch.setattr(rig_switch, name, refuse)
    monkeypatch.setenv("LLM_BACKENDS", json.dumps([{"label": "not this", "url": "http://127.0.0.1:9/v1"}]))

    assert list(boxes(run_app(CHAT_APP))["Server"].options) == ["Main rig", "rig2"]


def test_without_the_gateway_url_the_pages_keep_the_old_picker(gateway, monkeypatch):
    """Gateway mode is a mode: with AIUI_GATEWAY_URL unset the pages go back to
    the backend list and the rig-switch picker, untouched."""
    monkeypatch.delenv("AIUI_GATEWAY_URL")
    monkeypatch.delenv("AIUI_GATEWAY_KEY")

    def never(*a, **k):
        raise AssertionError("gateway mode ran with no gateway configured")

    monkeypatch.delenv("LLM_BACKENDS", raising=False)
    monkeypatch.setattr(rig_gateway, "sidebar", never)
    monkeypatch.setattr(rig_gateway, "enabled", lambda cfg=None: False)
    monkeypatch.setattr(llm_backend, "backend_status", lambda cfg, force=False: [])
    monkeypatch.setattr(llm_backend, "pick", lambda cfg, force=False: (None, "no backend answered"))

    at = run_app(CHAT_APP)
    assert [i.value for i in at.info] == [llm_backend.SETUP] and not at.error



# --- the send path ------------------------------------------------------------

def test_a_refusal_is_shown_as_it_came_with_the_running_model_offered(gateway):
    """The Chat page's except-branch, with a real 409 from the mock: the
    gateway's words verbatim, the running model one click away."""
    from streamlit.testing.v1 import AppTest

    def page():
        import streamlit as st
        import rig_gateway
        client, err = rig_gateway.client({})
        assert client is not None, err
        try:
            client.chat.completions.create(model="main/vlm",
                                           messages=[{"role": "user", "content": "hi"}])
            st.write("no refusal")
        except Exception as e:
            ref = rig_gateway.refusal_from(e)
            assert ref is not None, f"the 409 was not recognised: {e}"
            rig_gateway.offer_running(ref)

    at = AppTest.from_function(page, default_timeout=60)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    shown = " ".join(e.value for e in at.error)
    # the gateway's own words, what runs, and until when it is held
    assert "main/vlm is not running and this key may not switch it" in shown, shown
    assert "Currently running: main/strata" in shown, shown
    assert "Held until 12345" in shown, shown
    assert any(b.label == "Use main/strata" for b in at.button)
    # the key went with the request, and only to the gateway
    post = [s for s in Handler.seen if s[0] == "POST"]
    assert post and post[-1][2] == KEY and post[-1][1] == "/v1/chat/completions"


def test_a_running_model_is_answered_through_the_gateway(gateway):
    client, err = rig_gateway.client({})
    assert client is None or err is None
    reply = client.chat.completions.create(model="main/strata",
                                           messages=[{"role": "user", "content": "hi"}])
    assert reply.choices[0].message.content == REPLY
    assert Handler.seen[-1][3]["model"] == "main/strata"


def test_search_bot_builds_its_llm_from_the_gateway(gateway):
    kwargs, err = rig_gateway.chat_openai_kwargs({})
    assert err is None
    assert kwargs["base_url"] == f"{gateway}/v1"
    assert kwargs["api_key"] == KEY


# --- B1: X-Rig-End-User on every gateway call ---------------------------------

def test_the_end_user_header_carries_only_a_signed_in_email():
    """The unit: an address that is an email becomes the header, anything
    else (or nothing) becomes nothing — never a mangled value."""
    assert rig_gateway.end_user_header("user@example.com") == \
        {"X-Rig-End-User": "user@example.com"}
    for bad in ("", "   ", "not-an-email", "user@example", "a@b", "a b@c.de",
                "x" * 201 + "@y.de"):
        assert rig_gateway.end_user_header(bad) == {}, bad


def test_a_signed_in_session_puts_the_header_on_every_call(gateway):
    """headers() and the ChatOpenAI kwargs both carry it — and a session
    with no signed-in email sends no header at all."""
    ss = _run_probe("""
import streamlit as st
import rig_gateway

st.session_state["none"] = [rig_gateway.headers(),
                            rig_gateway.chat_openai_kwargs()[0]]
st.session_state[rig_gateway.SESSION_EMAIL_KEY] = "user@example.com"
st.session_state["with"] = [rig_gateway.headers(),
                            rig_gateway.chat_openai_kwargs()[0]]
""")
    none, with_email = ss["none"], ss["with"]
    assert "X-Rig-End-User" not in none[0]
    assert "default_headers" not in none[1]
    assert with_email[0]["X-Rig-End-User"] == "user@example.com"
    assert with_email[1]["default_headers"] == {"X-Rig-End-User": "user@example.com"}


def test_the_header_travels_on_the_wire_and_the_key_still_goes(gateway):
    """End to end against the mock: the catalog GET and the chat POST both
    carry X-Rig-End-User, and the session's key goes exactly as before."""
    ss = _run_probe("""
import streamlit as st
import rig_gateway

st.session_state[rig_gateway.SESSION_EMAIL_KEY] = "user@example.com"
cat, err = rig_gateway.catalog(force=True)
assert err is None, err
client, err = rig_gateway.client({})
assert client is not None, err
client.chat.completions.create(model="main/strata",
                               messages=[{"role": "user", "content": "hi"}])
st.session_state["ok"] = True
""")
    assert ss["ok"] is True
    gets = [row for row in Handler.seen if row[0] == "GET"]
    posts = [row for row in Handler.seen if row[0] == "POST"]
    assert gets and all(row[4] == "user@example.com" for row in gets), gets
    assert posts and all(row[4] == "user@example.com" for row in posts), posts
    assert all(row[2] == KEY for row in gets + posts)


def test_the_admin_api_calls_carry_the_header_too(gateway, monkeypatch):
    """gateway_admin rides the same signed-in session: its _headers() puts
    X-Rig-End-User next to the admin bearer token."""
    import gateway_admin
    monkeypatch.setenv("AIUI_GATEWAY_ADMIN_TOKEN", "admin-token-not-real")
    ss = _run_probe("""
import streamlit as st
import gateway_admin
import rig_gateway

st.session_state[rig_gateway.SESSION_EMAIL_KEY] = "user@example.com"
st.session_state["h"] = gateway_admin._headers()
""")
    assert ss["h"] == {"Authorization": "Bearer admin-token-not-real",
                       "X-Rig-End-User": "user@example.com"}


# --- the module itself ---------------------------------------------------------

def test_capabilities_come_from_the_catalogue_and_only_then_from_names():
    cfg = {"model_capabilities": {"*vl*": ["vision"], "strata": ["thinking"]}}
    # the catalogue says false: a name pattern cannot overrule it
    assert rig_gateway.caps_of({"id": "main/vlm", "vision": False}, cfg) == []
    assert rig_gateway.caps_of({"id": "main/vlm", "vision": True}, cfg) == ["vision"]
    # the catalogue is silent: the patterns decide
    assert rig_gateway.caps_of({"id": "main/strata"}, cfg) == ["thinking"]
    assert rig_gateway.caps_of({"id": "main/qwen4"}, {}) == []


def test_default_choice_prefers_a_running_model_and_never_invents_one(gateway):
    assert rig_gateway.default_choice()[0] == "main/strata"     # main's running one
    rig_gateway.invalidate(force=True)
    # a preferred model that is listed wins, even when another machine runs
    assert rig_gateway.default_choice({}, "main/vlm")[0] == "main/vlm"
    assert rig_gateway.default_choice({}, "no/such-model")[0] == "main/strata"


def test_the_key_is_read_from_the_environment_only(gateway, monkeypatch):
    assert rig_gateway.api_key() == KEY
    monkeypatch.delenv("AIUI_GATEWAY_KEY")
    rig_gateway.invalidate(force=True)
    assert rig_gateway.api_key() == ""
    assert rig_gateway.headers() == {}            # no header at all, never a stale one
    # and gateway mode is the URL, nothing else
    monkeypatch.delenv("AIUI_GATEWAY_URL")
    assert rig_gateway.enabled() is False
    assert rig_gateway.enabled({"llm_url": "http://127.0.0.1:9/v1"}) is False


def _run_probe(script):
    """Run a probe script inside a Streamlit session (so st.session_state
    exists) and return the session state it reported through. The script must
    be self-contained: AppTest runs it on its own, imports included."""
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_string(script, default_timeout=30)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    return at.session_state


def test_the_owner_key_is_carried_only_by_owner_sessions(gateway, monkeypatch):
    """Unit level: the stashed address decides. An owner session (address in
    AIUI_OWNERS, owner key mounted) carries the owner key; a stranger's — even
    one crafted into the session state — carries the shared key."""
    monkeypatch.setenv("AIUI_OWNERS", "owner@example.com")
    monkeypatch.setenv("AIUI_GATEWAY_OWNER_KEY", OWNER)
    ss = _run_probe("""
import streamlit as st
import rig_gateway

st.session_state[rig_gateway.SESSION_EMAIL_KEY] = "owner@example.com"
st.session_state["owner"] = [rig_gateway.using_owner_key(),
                             rig_gateway.can_switch(),
                             rig_gateway.api_key()]
# a stranger's address, however it got there: no owner key, no switch
st.session_state[rig_gateway.SESSION_EMAIL_KEY] = "stranger@example.com"
st.session_state["stranger"] = [rig_gateway.using_owner_key(),
                                rig_gateway.can_switch(),
                                rig_gateway.api_key()]
st.session_state["explicit"] = rig_gateway.using_owner_key("owner@example.com")
""")
    assert ss["owner"] == [True, True, OWNER]
    assert ss["stranger"] == [False, False, KEY]
    assert ss["explicit"] is True


def test_without_the_owner_key_mounted_everyone_falls_back(gateway, monkeypatch):
    """The address is in AIUI_OWNERS but the deployment mounted no owner key:
    every session carries the shared key, and nothing may be switched."""
    monkeypatch.setenv("AIUI_OWNERS", "owner@example.com")
    monkeypatch.delenv("AIUI_GATEWAY_OWNER_KEY", raising=False)
    ss = _run_probe("""
import streamlit as st
import rig_gateway

st.session_state[rig_gateway.SESSION_EMAIL_KEY] = "owner@example.com"
st.session_state["res"] = [rig_gateway.using_owner_key(), rig_gateway.api_key()]
""")
    assert ss["res"] == [False, KEY]


def test_sessions_without_a_stashed_address_never_carry_the_owner_key(gateway,
                                                                      monkeypatch):
    """The CLI pages and any run without a login: no address in the session
    state, so the shared key — the owner key is never the default."""
    monkeypatch.setenv("AIUI_OWNERS", "owner@example.com")
    monkeypatch.setenv("AIUI_GATEWAY_OWNER_KEY", OWNER)
    assert rig_gateway.signed_in_email() == ""
    assert rig_gateway.using_owner_key() is False
    assert rig_gateway.api_key() == KEY


def test_send_block_refuses_what_the_gateway_would_refuse(gateway, monkeypatch):
    """The chat pages' last line of defence: a request for a stopped model in
    a non-owner session is blocked before it goes out, naming the model and
    why. An owner session (or a running model) passes."""
    monkeypatch.setenv("AIUI_OWNERS", "owner@example.com")
    monkeypatch.setenv("AIUI_GATEWAY_OWNER_KEY", OWNER)
    ss = _run_probe("""
import streamlit as st
import rig_gateway

st.session_state["blocked"] = rig_gateway.send_block("main/vlm", "inactive")
st.session_state[rig_gateway.SESSION_EMAIL_KEY] = "owner@example.com"
st.session_state["owner_allowed"] = rig_gateway.send_block("main/vlm", "inactive")
st.session_state["running_allowed"] = rig_gateway.send_block("main/strata", "active")
""")
    assert ss["blocked"] and "main/vlm" in ss["blocked"]
    assert "not available right now" in ss["blocked"]
    assert ss["owner_allowed"] is None
    assert ss["running_allowed"] is None


def test_the_catalogue_is_cached_per_key(gateway):
    rig_gateway.invalidate(force=True)
    assert rig_gateway.catalog()[0] == CATALOG
    before = len([s for s in Handler.seen if s[1] == "/catalog"])
    assert rig_gateway.catalog()[0] == CATALOG
    assert len([s for s in Handler.seen if s[1] == "/catalog"]) == before   # no second call
    assert rig_gateway.catalog(force=True)[0] == CATALOG                    # unless asked


# --- a gateway that is not there ------------------------------------------------

def test_a_dead_gateway_says_rigs_unreachable_and_stops_the_page(gateway, monkeypatch):
    """The no-tunnel case (sidecar down, bad TS_AUTHKEY, gateway offline):
    the chat page renders one clear error and stops — no exception, no
    retry loop. Pointed at a port nothing listens on, so the connection is
    refused at once instead of waiting out the catalog timeout."""
    from streamlit.testing.v1 import AppTest
    import ui_mode

    dead = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = dead.server_address[1]
    dead.server_close()          # never served: shutdown() would block forever
    monkeypatch.setenv("AIUI_GATEWAY_URL", f"http://127.0.0.1:{port}")
    rig_gateway.invalidate(force=True)
    try:
        at = AppTest.from_file(CHAT_APP, default_timeout=60)
        at.session_state[ui_mode.MODE_KEY] = True
        at.run()
        assert not at.exception, [str(e.value) for e in at.exception]
        errors = [e.value for e in at.error]
        assert any("Cannot reach the gateway" in e for e in errors), errors
        assert any(f"127.0.0.1:{port}" in e for e in errors), errors
    finally:
        rig_gateway.invalidate(force=True)


def _proxy_of(httpx_client):
    """The proxy an httpx client was built with, or None. httpx routes proxied
    requests through a proxy pool whose `_proxy_url` carries the address."""
    for t in [httpx_client._transport, *httpx_client._mounts.values()]:
        pool = getattr(t, "_pool", None)
        if getattr(pool, "_proxy_url", None) is not None:
            return pool._proxy_url
    return None


def test_the_sidecar_proxy_reaches_every_gateway_call(gateway, monkeypatch):
    """AIUI_RIG_PROXY is applied to the catalog request and to both client
    builders — the seam the sidecar depends on in production."""
    monkeypatch.setenv("AIUI_RIG_PROXY", "http://127.0.0.1:9")   # nothing listens
    rig_gateway.invalidate(force=True)
    try:
        cat, err = rig_gateway.catalog()
        assert cat is None and err, "a dead proxy must fail the catalog, not hang"
        client, cerr = rig_gateway.client()
        assert client is not None and cerr is None
        assert _proxy_of(client._client) is not None
        kwargs, kerr = rig_gateway.chat_openai_kwargs()
        assert kerr is None
        assert _proxy_of(kwargs["http_client"]) is not None
        assert _proxy_of(kwargs["http_async_client"]) is not None
    finally:
        monkeypatch.delenv("AIUI_RIG_PROXY", raising=False)
        rig_gateway.invalidate(force=True)


# --- live, read-only ----------------------------------------------------------

@pytest.mark.skipif(not os.environ.get("AIUI_GATEWAY_KEY"),
                    reason="needs AIUI_GATEWAY_KEY in the environment (live gateway on :8110)")
def test_live_gateway_lists_models():
    """Read-only against a real gateway: nothing is sent but GET /catalog."""
    url = os.environ.get("AIUI_GATEWAY_LIVE_URL", "http://127.0.0.1:8110")
    os.environ["AIUI_GATEWAY_URL"] = url
    try:
        rig_gateway.invalidate(force=True)
        cat, err = rig_gateway.catalog()
        assert err is None, err
        assert cat.get("machines"), cat
    finally:
        rig_gateway.invalidate(force=True)