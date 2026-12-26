"""A machine out of service, as aiui shows it.

Admin mode: the "SERVICE" fold — one In service switch per machine and a
note field — calls the gateway's admin API (GET /admin/machines,
POST /admin/machines/<display_name>). User mode: that machine's models are
greyed out in the Model menu as "<label> · CA-1 — out of service: <note>",
cannot be picked, and a 503 machine_out_of_service shows the gateway's
sentence alone instead of a generic error.

Fakes only: the admin API is a ThreadingHTTPServer on an ephemeral 127.0.0.1
port; no live gateway, no fixed port.

    .venv/bin/python -m pytest python/tests/test_machines.py -q
"""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

PY = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PY)

import gateway_admin                                  # noqa: E402
import rig_gateway                                    # noqa: E402

ADMIN_TOKEN = "admin-token-not-real-m3"
NOTE = "testing"

# /catalog as rig-gateway answers it with CA-1 out of service (M2).
CATALOG = {"machines": [
    {"name": "CA-1", "display_name": "CA-1", "in_service": False, "note": NOTE,
     "models": [
         {"id": "CA-1/strata", "label": "Strata", "state": "out_of_service", "note": NOTE},
         {"id": "CA-1/qwen", "label": "Qwen4", "state": "out_of_service", "note": NOTE},
     ]},
    {"name": "CA-2", "display_name": "CA-2", "in_service": True,
     "models": [
         {"id": "CA-2/qwen2", "label": "Qwen4", "state": "active"},
         {"id": "CA-2/neon", "label": "Neon", "state": "inactive"},
     ]},
]}


# --- user mode: the menu -----------------------------------------------------

def test_out_of_service_line_names_the_machine_and_the_note():
    entries = rig_gateway.model_entries(CATALOG)
    lines = rig_gateway.model_options(entries, switch=True)
    assert lines[0] == "Strata · CA-1 — out of service: testing"
    assert lines[1] == "Qwen4 · CA-1 — out of service: testing"
    assert lines[2] == "Qwen4 · CA-2 — running"
    # without a note the line still says so, with no dangling colon
    bare = [{**entries[0], "note": None}]
    assert rig_gateway.model_options(bare) == ["Strata · CA-1 — out of service"]


def test_the_note_comes_from_the_machine_when_the_model_has_none():
    cat = {"machines": [{"name": "CA-1", "in_service": False, "note": "disk swap",
                         "models": [{"id": "CA-1/a", "label": "A", "state": "out_of_service"}]}]}
    assert rig_gateway.model_options(rig_gateway.model_entries(cat)) == \
        ["A · CA-1 — out of service: disk swap"]


def test_out_of_service_models_cannot_be_picked():
    entries = rig_gateway.model_entries(CATALOG)
    by_id = {e["id"]: e for e in entries}
    for switch in (True, False, None):
        assert not rig_gateway._selectable(by_id["CA-1/strata"], switch)
        assert rig_gateway._selectable(by_id["CA-2/qwen2"], switch)
    # a configured default on the machine that is out is passed over
    assert rig_gateway.default_entry(entries, "CA-1/strata", switch=True) == "CA-2/qwen2"
    # nothing runs anywhere: never open on a machine that is out
    idle = [{**e, "state": "inactive"} if e["machine"] == "CA-2" else e for e in entries]
    assert rig_gateway.default_entry(idle, switch=True) == "CA-2/qwen2"


def test_out_of_service_message_for_a_pick():
    entry = rig_gateway.model_entries(CATALOG)[0]
    assert rig_gateway.out_of_service_message(entry) == "CA-1 is out of service: testing"
    assert rig_gateway.out_of_service_message(rig_gateway.model_entries(CATALOG)[2]) is None


def test_state_label_says_out_of_service():
    assert rig_gateway.state_label({"state": "out_of_service"}) == "out of service"


# --- the 503: the gateway's sentence, alone ------------------------------------

def _oos_refusal():
    return rig_gateway.Refused(503, {"message": "CA-1 is out of service: testing",
                                     "type": "server_error",
                                     "code": "machine_out_of_service"})


def test_oos_refusal_is_the_gateways_sentence():
    assert rig_gateway.oos_message(_oos_refusal()) == "CA-1 is out of service: testing"
    other = rig_gateway.Refused(503, {"message": "x is starting", "code": "starting_timeout"})
    assert rig_gateway.oos_message(other) is None
    # the code without a message still says something true
    bare = rig_gateway.Refused(503, {"code": "machine_out_of_service"})
    assert rig_gateway.oos_message(bare) == "This machine is out of service."


def test_show_refusal_prints_only_the_sentence():
    from streamlit.testing.v1 import AppTest

    def page():
        import rig_gateway as rg
        rg.show_refusal(rg.Refused(503, {"message": "CA-1 is out of service: testing",
                                         "code": "machine_out_of_service"}))

    at = AppTest.from_function(page, default_timeout=30)
    at.run()
    assert not at.exception
    assert [e.value for e in at.error] == ["CA-1 is out of service: testing"]


def test_a_real_503_over_http_reaches_the_sentence():
    """The whole path: the OpenAI client gets the gateway's 503 body, and
    refusal_from -> oos_message gives the sentence."""
    import openai

    class Gw(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            body = json.dumps({"error": {"message": "CA-1 is out of service: testing",
                                         "type": "server_error",
                                         "code": "machine_out_of_service"}}).encode()
            self.send_response(503)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Gw)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        client = openai.OpenAI(base_url=f"http://127.0.0.1:{srv.server_address[1]}/v1",
                               api_key="not-a-real-key", max_retries=0)
        with pytest.raises(Exception) as info:
            client.chat.completions.create(model="CA-1/strata",
                                           messages=[{"role": "user", "content": "hi"}])
        ref = rig_gateway.refusal_from(info.value)
        assert ref is not None and ref.status == 503
        assert rig_gateway.oos_message(ref) == "CA-1 is out of service: testing"
    finally:
        srv.shutdown()
        srv.server_close()


# --- admin mode: the Machines section and its calls ------------------------------

@pytest.fixture
def admin_api(monkeypatch):
    """A fake admin listener that keeps the machines' state and records calls."""
    state = {"CA-1": {"in_service": True, "note": None, "since": None},
             "CA-2": {"in_service": True, "note": None, "since": None}}
    calls = []

    class Admin(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authed(self):
            if self.headers.get("Authorization") != f"Bearer {ADMIN_TOKEN}":
                self._send(401, {"error": {"message": "missing or invalid admin token",
                                           "code": "invalid_admin_token"}})
                return False
            return True

        def do_GET(self):
            calls.append(("GET", self.path, None))
            if not self._authed():
                return
            self._send(200, {"machines": [{"name": n, **r} for n, r in state.items()]})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
            calls.append(("POST", self.path, body))
            if not self._authed():
                return
            name = self.path.rsplit("/", 1)[-1]
            if name not in state:
                return self._send(404, {"error": {"message": f"no such machine: {name}",
                                                  "code": "no_such_machine"}})
            if body.get("in_service") is False and not (body.get("note") or "").strip():
                return self._send(400, {"error": {"message": "a machine taken out of service needs a note",
                                                  "code": "bad_request"}})
            rec = {"in_service": body["in_service"],
                   "note": None if body["in_service"] else body["note"].strip(),
                   "since": "2026-12-24T10:00:00-0500"}
            state[name] = rec
            self._send(200, {"name": name, **rec})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Admin)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("AIUI_GATEWAY_ADMIN_URL", f"http://127.0.0.1:{srv.server_address[1]}")
    monkeypatch.setenv("AIUI_GATEWAY_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.setenv("AIUI_GATEWAY_URL", "http://127.0.0.1:9/v1")
    yield state, calls
    srv.shutdown()
    srv.server_close()


def test_list_and_set_machines(admin_api):
    state, calls = admin_api
    rows, err = gateway_admin.list_machines()
    assert err is None
    assert [r["name"] for r in rows] == ["CA-1", "CA-2"]

    rec, err = gateway_admin.set_machine("CA-1", False, "testing")
    assert err is None and rec["in_service"] is False and rec["note"] == "testing"
    assert calls[-1] == ("POST", "/admin/machines/CA-1", {"in_service": False, "note": "testing"})

    rec, err = gateway_admin.set_machine("CA-1", True)
    assert err is None and rec["in_service"] is True
    assert calls[-1] == ("POST", "/admin/machines/CA-1", {"in_service": True})

    rec, err = gateway_admin.set_machine("CA-1", False, "")
    assert rec is None and err is not None and err.status == 400
    assert "needs a note" in str(err)

    rec, err = gateway_admin.set_machine("NOPE", False, "x")
    assert rec is None and err.code == "no_such_machine"


def test_list_machines_without_the_right_token(admin_api, monkeypatch):
    monkeypatch.setenv("AIUI_GATEWAY_ADMIN_TOKEN", "wrong-token")
    rows, err = gateway_admin.list_machines()
    assert rows == [] and err is not None and err.status == 401
    assert "wrong-token" not in str(err)


def _section():
    import gateway_admin as ga
    ga.render_machines()


def test_machines_section_switches_a_machine_out_and_back(admin_api):
    from streamlit.testing.v1 import AppTest
    state, calls = admin_api
    at = AppTest.from_function(_section, default_timeout=30)
    at.run()
    assert not at.exception
    fold = next(e for e in at.expander if e.label == "SERVICE")
    assert not fold.proto.expanded and len(fold.toggle) == 2
    assert not at.text_input                # no note for a machine in service
    toggles = {t.key: t for t in at.toggle}
    assert set(toggles) == {"machine_in_CA-1", "machine_in_CA-2"}
    assert all(t.value is True for t in toggles.values())

    # switched off, it asks for the note; then one POST carrying both
    at.toggle(key="machine_in_CA-1").set_value(False).run()
    assert [t.key for t in at.text_input] == ["machine_note_CA-1"]
    at.text_input(key="machine_note_CA-1").set_value("testing").run()
    assert not at.exception
    assert state["CA-1"] == {"in_service": False, "note": "testing",
                             "since": "2026-12-24T10:00:00-0500"}
    assert ("POST", "/admin/machines/CA-1", {"in_service": False, "note": "testing"}) in calls
    assert at.toggle(key="machine_in_CA-1").value is False
    assert any("out of service" in c.value and "testing" in c.value for c in at.caption)

    assert [t.value for t in at.text_input] == ["testing"]

    # another note, while it is out
    at.text_input(key="machine_note_CA-1").set_value("until noon").run()
    assert state["CA-1"]["note"] == "until noon"

    # back in service: the note is dropped, and its field with it
    at.toggle(key="machine_in_CA-1").set_value(True).run()
    assert not at.exception
    assert state["CA-1"]["in_service"] is True and state["CA-1"]["note"] is None
    assert calls[-2] == ("POST", "/admin/machines/CA-1", {"in_service": True})
    assert not at.text_input
    at.toggle(key="machine_in_CA-1").set_value(False).run()
    assert at.text_input[0].value == ""     # not the note of the last time


def test_machines_section_refuses_out_without_a_note(admin_api):
    from streamlit.testing.v1 import AppTest
    state, calls = admin_api
    at = AppTest.from_function(_section, default_timeout=30)
    at.run()
    at.toggle(key="machine_in_CA-2").set_value(False).run()
    assert not at.exception
    at.text_input(key="machine_note_CA-2").set_value("   ").run()
    # nothing was sent, the machine is still in service, and the page says so
    assert not any(c[0] == "POST" for c in calls)
    assert state["CA-2"]["in_service"] is True
    assert any("still in service" in c.value and "note" in c.value for c in at.caption)
    # on again: nothing to undo at the gateway
    at.toggle(key="machine_in_CA-2").set_value(True).run()
    assert at.toggle(key="machine_in_CA-2").value is True and not at.text_input
    assert not any(c[0] == "POST" for c in calls)


def test_what_the_gateway_refuses_is_said_outside_the_fold(admin_api, monkeypatch):
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_function(_section, default_timeout=30)
    at.run()
    at.toggle(key="machine_in_CA-2").set_value(False).run()
    monkeypatch.setattr(gateway_admin, "set_machine",
                        lambda *a: (None, gateway_admin.AdminError("no", status=500)))
    at.text_input(key="machine_note_CA-2").set_value("x").run()
    assert not at.exception
    assert len(at.error) == 1 and "CA-2" in at.error[0].value
    assert not at.expander[0].error


def test_machines_section_says_when_the_admin_api_is_not_configured(monkeypatch):
    from streamlit.testing.v1 import AppTest
    monkeypatch.delenv("AIUI_GATEWAY_ADMIN_URL", raising=False)
    monkeypatch.delenv("AIUI_GATEWAY_ADMIN_TOKEN", raising=False)
    at = AppTest.from_function(_section, default_timeout=30)
    at.run()
    assert not at.exception
    assert not at.toggle


# --- the Chat page itself -------------------------------------------------------

CHAT_APP = os.path.join(PY, "chat", "app_chat.py")


@pytest.fixture
def chat_page(admin_api, monkeypatch):
    """A fake gateway serving the out-of-service /catalog above (and a 503 for
    any chat), plus the fake admin API; dev mode for sign-in."""
    posts = []

    class Gw(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/catalog":
                return self._send(200, CATALOG)
            self._send(404, {"error": {"message": "no such path", "code": "not_found"}})

        def do_POST(self):
            posts.append(self.path)
            self._send(404, {"error": {"message": "no such path", "code": "not_found"}})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Gw)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("AIUI_GATEWAY_URL", f"http://127.0.0.1:{srv.server_address[1]}")
    monkeypatch.setenv("AIUI_GATEWAY_KEY", "machines-test-key-not-real")
    monkeypatch.setenv("AIUI_DEV_LOCAL", "1")
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", "127.0.0.1")
    for var in ("K_SERVICE", "K_REVISION", "LLM_BACKENDS", "RIG_SWITCH_TOKEN", "RIG_SWITCHES",
                "AIUI_DEV_EMAIL", "AIUI_OWNERS", "AIUI_GATEWAY_OWNER_KEY"):
        monkeypatch.delenv(var, raising=False)
    rig_gateway.invalidate(force=True)
    yield posts
    rig_gateway.invalidate(force=True)
    srv.shutdown()
    srv.server_close()


def _chat(admin: bool):
    from streamlit.testing.v1 import AppTest
    import ui_mode
    at = AppTest.from_file(CHAT_APP, default_timeout=60)
    if admin:
        at.session_state[ui_mode.MODE_KEY] = True
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def test_admin_mode_shows_the_machines_section(chat_page):
    at = _chat(admin=True)
    assert [e.label for e in at.sidebar.expander].count("SERVICE") == 1
    assert {t.key for t in at.sidebar.toggle} >= {"machine_in_CA-1", "machine_in_CA-2"}


def test_user_mode_greys_out_the_machine_and_has_no_machines_section(chat_page):
    at = _chat(admin=False)
    assert "SERVICE" not in [e.label for e in at.sidebar.expander]
    assert not any(str(t.key).startswith("machine_in_") for t in at.sidebar.toggle)
    box = next(b for b in at.sidebar.selectbox if b.label == "Model")
    assert "Strata · CA-1 — out of service: testing" in box.options
    # it opens on a model that answers, never on the machine that is out
    assert box.value == "Qwen4 · CA-2 — running"
    # picking the greyed-out line says why and puts the box back
    box.set_value("Strata · CA-1 — out of service: testing").run()
    assert not at.exception
    assert "CA-1 is out of service: testing" in [w.value for w in at.sidebar.warning]
    assert rig_gateway.MODEL_KEY in at.session_state
    assert at.session_state[rig_gateway.MODEL_KEY] == "CA-2/qwen2"
    assert chat_page == []          # nothing was ever sent
