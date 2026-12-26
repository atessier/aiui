"""The user-mode picker: one Model list naming each model's machine, and the
machine that answered — against a mock gateway on a free loopback port
(nothing real is reached; the key is a made-up value).

The mock lists two machines with display names and locations (CA-1 · Montréal,
CA-2 · Halifax — the location is the map's, not the menu's), a family whose
members live on both (which the gateway also offers as any/qwen4-unc-v6 — the
menu does not show it), and a SSE endpoint that names the answering machine in
X-Rig-Machine, as the real gateway does.
"""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from streamlit.testing.v1 import AppTest

HERE = os.path.dirname(os.path.abspath(__file__))
PY = os.path.dirname(HERE)
sys.path.insert(0, PY)

import rig_gateway          # noqa: E402
import ui_mode              # noqa: E402

CHAT_APP = os.path.join(PY, "chat", "app_chat.py")
pytestmark = pytest.mark.usefixtures("no_live_rigs")
KEY = "user-picker-test-key-not-real"
REPLY = "the mock's answer"

CATALOG = {
    "machines": [
        {"name": "CA-1", "display_name": "CA-1", "location_label": "Montréal",
         "lat": 45.5, "lon": -73.6, "has_rig_switch": True, "auto_switch": True,
         "reachable": True, "hold_until": None,
         "families": ["qwen4-unc-v6", "qwen4-vl"],
         "family_vision": {"qwen4-unc-v6": False, "qwen4-vl": True},
         "models": [
             {"id": "CA-1/strata", "engine": "strata", "label": "Strata (mock)",
              "state": "active", "uncensored": False, "family": None, "vision": False},
             {"id": "CA-1/vlm", "engine": "llama.cpp", "label": "Vision model (mock)",
              "state": "inactive", "uncensored": False, "family": None, "vision": True},
             {"id": "CA-1/unc", "engine": "llama.cpp", "label": "Uncensored (mock)",
              "state": "inactive", "uncensored": True, "family": "qwen4-unc-v6",
              "vision": False},
             {"id": "CA-1/vla", "engine": "llama.cpp", "label": "Sees A (mock)",
              "state": "active", "uncensored": False, "family": "qwen4-vl",
              "vision": True},
         ]},
        {"name": "CA-2", "display_name": "CA-2", "location_label": "Halifax",
         "lat": 44.6, "lon": -63.6, "has_rig_switch": True,
         "auto_switch": False, "reachable": True, "hold_until": None,
         "families": ["qwen4-unc-v6", "qwen4-vl"],
         "family_vision": {"qwen4-unc-v6": False, "qwen4-vl": True},
         "models": [
             {"id": "CA-2/llama-uncensored", "engine": "llama.cpp",
              "label": "Uncensored v6 (mock)", "state": "active", "uncensored": True,
              "family": "qwen4-unc-v6", "vision": False},
             {"id": "CA-2/vlb", "engine": "llama.cpp", "label": "Sees B (mock)",
              "state": "inactive", "uncensored": False, "family": "qwen4-vl",
              "vision": True},
         ]},
    ],
    "families": [
        {"id": "any/qwen4-unc-v6", "object": "model", "created": 1,
         "owned_by": "rig-gateway", "machine": "any", "family": "qwen4-unc-v6",
         "state": "active", "vision": False,
         "members": [{"id": "CA-1/unc", "machine": "CA-1", "state": "inactive",
                      "label": "Uncensored (mock)"},
                     {"id": "CA-2/llama-uncensored", "machine": "CA-2", "state": "active",
                      "label": "Uncensored v6 (mock)"}],
         "machines": ["CA-1", "CA-2"]},
        {"id": "any/qwen4-vl", "object": "model", "created": 1,
         "owned_by": "rig-gateway", "machine": "any", "family": "qwen4-vl",
         "state": "active", "vision": True,
         "members": [{"id": "CA-1/vla", "machine": "CA-1", "state": "active",
                      "label": "Sees A (mock)"},
                     {"id": "CA-2/vlb", "machine": "CA-2", "state": "inactive",
                      "label": "Sees B (mock)"}],
         "machines": ["CA-1", "CA-2"]},
    ],
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen = []
    catalog = CATALOG        # a test may swap in a catalog of its own
    stream_usage = None      # the usage tail to send with a streamed reply
    stream_split = 1         # how many content chunks the streamed reply arrives in

    def log_message(self, *a):
        pass

    def _json(self, code, obj, extra=None):
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        Handler.seen.append(("GET", self.path))
        if (self.headers.get("Authorization") or "") != f"Bearer {KEY}":
            return self._json(401, {"error": {"message": "bad key", "code": "invalid_api_key"}})
        if self.path == "/catalog":
            return self._json(200, Handler.catalog)
        self._json(404, {"error": {"message": "no route", "code": "not_found"}})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        Handler.seen.append(("POST", self.path, body))
        if (self.headers.get("Authorization") or "") != f"Bearer {KEY}":
            return self._json(401, {"error": {"message": "bad key", "code": "invalid_api_key"}})
        if self.path != "/v1/chat/completions":
            return self._json(404, {"error": {"message": "no route", "code": "not_found"}})
        if body.get("stream"):
            # SSE, as the real gateway streams: one content chunk, the usage
            # tail when a test asks for one (Handler.stream_usage), then [DONE].
            # Handler.stream_split pieces of the reply: more than one, so a
            # rate has a span to measure over.
            parts = [REPLY[i::Handler.stream_split]
                     for i in range(Handler.stream_split)]
            chunks = [
                {"id": "c1", "object": "chat.completion.chunk",
                 "model": body.get("model"),
                 "choices": [{"index": 0,
                              "delta": {"role": "assistant", "content": part},
                              "finish_reason": None}]}
                for part in parts if part]
            if Handler.stream_usage is not None:
                chunks.append({"id": "c1", "object": "chat.completion.chunk",
                               "model": body.get("model"),
                               "choices": [], "usage": Handler.stream_usage})
            sse = b"".join(b"data: %s\r\n\r\n" % json.dumps(c).encode()
                           for c in chunks) + b"data: [DONE]\r\n\r\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("X-Rig-Machine", "CA-1")
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            self.wfile.write(sse)
            return
        # The gateway names the answering machine in a header, streaming and not.
        self._json(200, {"id": "c1", "object": "chat.completion", "model": body.get("model"),
                         "choices": [{"index": 0, "message": {"role": "assistant",
                                                              "content": REPLY},
                                      "finish_reason": "stop"}],
                         "usage": {"prompt_tokens": 2, "completion_tokens": 3}},
                  extra={"X-Rig-Machine": "CA-1"})


@pytest.fixture
def mock(gateway_env):
    Handler.seen = []
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def gateway_env(monkeypatch):
    """Gateway mode on, dev mode on — and a user-mode session (no toggle)."""
    monkeypatch.setenv("AIUI_DEV_LOCAL", "1")
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", "127.0.0.1")
    for var in ("K_SERVICE", "K_REVISION", "AIUI_DEV_EMAIL", "AIUI_OWNERS",
                "AIUI_GATEWAY_OWNER_KEY", "LLM_BACKENDS", "RIG_SWITCHES",
                "RIG_SWITCH_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    yield monkeypatch
    rig_gateway.invalidate(force=True)


def user_page(url, monkeypatch):
    """The Chat page as a user sees it: gateway mode on, mode untouched."""
    monkeypatch.setenv("AIUI_GATEWAY_URL", url)
    monkeypatch.setenv("AIUI_GATEWAY_KEY", KEY)
    rig_gateway.invalidate(force=True)
    at = AppTest.from_file(CHAT_APP, default_timeout=60)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def boxes(at):
    return {b.label: b for b in at.sidebar.selectbox}


# --- the list ------------------------------------------------------------------

def test_every_models_machine_is_one_entry_and_a_family_never_is(gateway_env, mock):
    """P3: the menu lists each machine's chat models, in the catalogue's order,
    each entry on the machine that runs it. The gateway also offers the family
    any/qwen4-unc-v6 — its members are still listed, on their own machines, and
    the family is not an entry of its own."""
    gateway_env.setenv("AIUI_GATEWAY_URL", mock)
    gateway_env.setenv("AIUI_GATEWAY_KEY", KEY)
    rig_gateway.invalidate(force=True)
    rig_gateway.catalog(force=True)
    entries = rig_gateway.model_entries()
    assert [e["id"] for e in entries] == ["CA-1/strata", "CA-1/vlm", "CA-1/unc",
                                          "CA-1/vla", "CA-2/llama-uncensored",
                                          "CA-2/vlb"]
    assert all(e["kind"] == "model" for e in entries)
    assert not any(str(e["id"]).startswith("any/") for e in entries)
    # each entry names the machine it would go to, and the machine's menu name
    by_id = {e["id"]: e for e in entries}
    assert by_id["CA-1/unc"]["machine"] == "CA-1"
    assert by_id["CA-1/unc"]["group"] == "CA-1"
    assert by_id["CA-2/vlb"]["group"] == "CA-2"
    # the same model on two machines stays two entries: CA-1's uncensored member
    # is listed even though its family is offered by the gateway
    assert by_id["CA-1/unc"]["state"] == "inactive"
    assert by_id["CA-2/llama-uncensored"]["state"] == "active"


def test_the_model_box_shows_the_label_then_the_machine_then_the_status(gateway_env, mock):
    at = user_page(mock, gateway_env)
    options = list(boxes(at)["Model"].options)
    # This session's key may not switch anything: the stopped models read
    # "not available right now" — the gateway would refuse a request for them.
    # The machine is the catalogue's display name and nothing more: no
    # location on a menu line, that is the map's.
    assert options == ["Strata (mock) · CA-1 — running",
                       "Vision model (mock) · CA-1 — not available right now",
                       "Uncensored (mock) · CA-1 — not available right now",
                       "Sees A (mock) · CA-1 — running",
                       "Uncensored v6 (mock) · CA-2 — running",
                       "Sees B (mock) · CA-2 — not available right now"]
    # and there is no second box: one pick says the machine and the model
    assert [b.label for b in at.sidebar.selectbox] == ["Model"]


def test_a_stopped_model_is_warned_about_and_never_requested(gateway_env, mock):
    """Picking a stopped model anyway: a warning saying why, the choice falls
    back to a running model, and no request for the stopped one goes out."""
    at = user_page(mock, gateway_env)
    boxes(at)["Model"].set_value("Vision model (mock) · CA-1 — "
                                 "not available right now")
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    warnings = [w.value for w in at.warning]
    assert any("CA-1/vlm" in w and "not available right now" in w
               and "cannot start a stopped model" in w for w in warnings), warnings
    assert at.session_state[rig_gateway.MODEL_KEY] == "CA-1/strata"
    posts = [s for s in Handler.seen if s[0] == "POST"]
    assert not posts, posts
    # the next run puts the box back on the fallback, no warning repeated
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert boxes(at)["Model"].value == "Strata (mock) · CA-1 — running"
    assert not [w for w in at.warning if "cannot start a stopped model" in w.value]


# --- the same model on two machines (P3) ----------------------------------------

def test_a_model_two_machines_run_is_two_entries_and_two_lines():
    """CA-1/unc and CA-2/llama-uncensored are both family qwen4-unc-v6. Each
    stays an entry, under its own machine — which is what tells the two lines
    apart now that the family is not one."""
    entries = rig_gateway.model_entries(CATALOG)
    unc = [e for e in entries if str(e["entry"].get("family") or "") == "qwen4-unc-v6"]
    assert [e["id"] for e in unc] == ["CA-1/unc", "CA-2/llama-uncensored"]
    assert [e["group"] for e in unc] == ["CA-1", "CA-2"]
    lines = [l for l in rig_gateway.model_options(entries) if "ncensored" in l]
    assert len(lines) == 2 and lines[0] != lines[1]
    # and no duplicate-suffix "(<id>)": the machine tells the two lines apart
    assert all(not line.endswith(")") for line in lines)


def test_the_two_machines_share_one_label_and_it_is_the_machine_that_tells(gateway_env, mock):
    """The same label on two machines: the line names the machine, so both read
    distinctly and neither gets a duplicate suffix."""
    labeled = json.loads(json.dumps(CATALOG))
    labeled["machines"][0]["models"][2]["label"] = "Uncensored (mock)"
    labeled["machines"][1]["models"][0]["label"] = "Uncensored (mock)"
    gateway_env.setattr(Handler, "catalog", labeled)
    at = user_page(mock, gateway_env)
    options = [o for o in boxes(at)["Model"].options if "Uncensored (mock)" in o]
    assert options == ["Uncensored (mock) · CA-1 — not available right now",
                       "Uncensored (mock) · CA-2 — running"]


def test_a_line_sends_the_machine_it_names(gateway_env, mock):
    """P3's point: the pick says where the request goes. Asking CA-2's
    uncensored model reaches CA-2, not the family's other member."""
    at = user_page(mock, gateway_env)
    boxes(at)["Model"].set_value("Uncensored v6 (mock) · CA-2 — running")
    at.run()
    assert at.session_state[rig_gateway.MODEL_KEY] == "CA-2/llama-uncensored"
    at.chat_input[0].set_value("hi")
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert sent_models() == ["CA-2/llama-uncensored"]


# --- vision in one place ---------------------------------------------------------

def test_the_upload_appears_only_for_a_model_that_sees(gateway_env, mock):
    # "Vision model (mock)" is stopped, so only an owner session may pick it —
    # and it sees, so the upload box appears for it.
    gateway_env.setenv("AIUI_DEV_EMAIL", "owner@example.com")
    gateway_env.setenv("AIUI_OWNERS", "owner@example.com")
    gateway_env.setenv("AIUI_GATEWAY_OWNER_KEY", KEY)
    at = user_page(mock, gateway_env)
    # the default entry (strata) cannot see: no upload, and no label about it
    assert not at.chat_input[0].proto.accept_file
    caps = [str(c.value) for c in at.sidebar.caption]
    assert not any("Attach images" in c for c in caps)
    assert not any("cannot read images" in c for c in caps)
    assert not any("vision" in c for c in caps)
    boxes(at)["Model"].set_value("Vision model (mock) · CA-1 — "
                                 "available · starts in ~2 min")
    at.run()
    assert not at.exception
    assert at.chat_input[0].proto.accept_file
    assert any("Attach images" in str(c.value) for c in at.sidebar.caption)


def test_the_upload_follows_the_model_picked_on_its_own_machine(gateway_env, mock):
    """One entry, one machine, one answer: CA-2's uncensored model cannot see
    and CA-1's Sees A can, and the upload follows the line picked."""
    at = user_page(mock, gateway_env)
    boxes(at)["Model"].set_value("Sees A (mock) · CA-1 — running")
    at.run()
    assert at.chat_input[0].proto.accept_file
    boxes(at)["Model"].set_value("Uncensored v6 (mock) · CA-2 — running")
    at.run()
    assert not at.chat_input[0].proto.accept_file
    assert not any("Attach images" in str(c.value) for c in at.sidebar.caption)


def test_the_word_family_never_appears_in_user_mode(gateway_env, mock):
    at = user_page(mock, gateway_env)
    texts = [str(b.label) for b in at.sidebar.selectbox]
    texts += [str(c.value) for c in at.sidebar.caption]
    texts += [str(t.value) for t in at.sidebar.text]
    assert not any("family" in t.lower() for t in texts), texts


# --- the machine a pick names (P3) ------------------------------------------------

def test_there_is_no_server_box_and_no_family_line(gateway_env, mock):
    """The gateway offers any/qwen4-unc-v6; the menu does not show it, and with
    one entry per machine there is nothing left to route between."""
    at = user_page(mock, gateway_env)
    assert "Server" not in boxes(at)
    options = list(boxes(at)["Model"].options)
    assert not any("any/" in o or "qwen4-unc-v6" in o for o in options)
    # every line says which machine it would go to, between the label and the
    # state — and no line carries a location
    assert all((" · CA-1 — " in o) or (" · CA-2 — " in o) for o in options)
    assert not any("Montréal" in o or "Halifax" in o for o in options)


def test_a_reply_is_attributed_to_the_machine_that_answered(gateway_env, mock):
    """The caption follows X-Rig-Machine — here CA-1, the door the mock answers
    on — not the machine the line named."""
    at = user_page(mock, gateway_env)
    boxes(at)["Model"].set_value("Uncensored v6 (mock) · CA-2 — running")
    at.run()
    at.chat_input[0].set_value("hi")
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert sent_models() == ["CA-2/llama-uncensored"]
    assert any(str(c.value).startswith("CA-1 · ") for c in at.main.caption)
    assert any(REPLY in str(m.value) for m in at.markdown)


def sent_models():
    """The model id of every chat completion the mock saw, in order."""
    return [s[2].get("model") for s in Handler.seen
            if s[0] == "POST" and s[1] == "/v1/chat/completions"]




def test_the_line_under_the_answer_carries_the_rate(gateway_env, mock):
    """End to end, on the page: a streamed reply whose tail carries usage is
    captioned "CA-1 · <model> · <n> t/s · ttft <n> s" — no ≈,
    because the count came from the engine — and the whole turn's time rides
    in the caption's tooltip. The same page without a usage tail counts deltas
    and marks the rate as an estimate."""
    import re
    Handler.stream_usage = {"prompt_tokens": 2, "completion_tokens": 40,
                            "total_tokens": 42}
    Handler.stream_split = 4          # a rate needs more than one delta
    try:
        at = user_page(mock, gateway_env)
        at.chat_input[0].set_value("hi")
        at.run()
        assert not at.exception, [e.value for e in at.exception]
        caps = [str(c.value) for c in at.caption]
        # C5: the line names the model that answered, by its catalogue label,
        # between the machine and the rate
        model_name = rig_gateway.label_of_model(sent_models()[0])
        assert model_name, "the catalogue should name the sent model"
        line = next(c for c in caps if c.startswith("CA-1 · "))
        assert re.match(r"^CA-1 · " + re.escape(model_name)
                        + r" · [\d.]+K? ctx · \d+ t/s · ttft [\d.]+ s$", line), line
        # and the request asked for the very tail it was measured from
        req = [row[-1] for row in Handler.seen
               if row[0] == "POST" and row[1] == "/v1/chat/completions"][0]
        assert req.get("stream_options") == {"include_usage": True}
    finally:
        Handler.stream_usage = None   # the split stays: a rate needs a span
    # without the tail: the deltas are counted, and the caption says ≈
    at = user_page(mock, gateway_env)
    at.chat_input[0].set_value("hi")
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    try:
        model_name = rig_gateway.label_of_model(sent_models()[0])
        line = next(str(c.value) for c in at.caption
                    if str(c.value).startswith("CA-1 · "))
        assert re.match(r"^CA-1 · " + re.escape(model_name)
                        + r" · ≈\d+ t/s · ttft [\d.]+ s$", line), line
    finally:
        Handler.stream_split = 1


# --- C5: the model that answered rides with the machine -------------------------

def test_answered_caption_names_the_model_after_the_machine():
    assert rig_gateway.answered_caption("CA-1", model="Strata (mock)") \
        == "CA-1 · Strata (mock)"
    # a turn saved before C5 carries no model: the machine alone, as before
    assert rig_gateway.answered_caption("CA-1") == "CA-1"
    # no machine (a non-gateway turn): the model alone, or nothing at all
    assert rig_gateway.answered_caption("", model="Strata (mock)") == "Strata (mock)"
    assert rig_gateway.answered_caption("") == ""


def test_label_of_model_reads_the_catalogues_label_not_the_id():
    rig_gateway._cache["cat"] = CATALOG
    try:
        assert rig_gateway.label_of_model("CA-1/strata") == "Strata (mock)"
        # a family id is still named — for a turn saved when the menu offered
        # one: the family's label when the catalogue carries it, its name else
        assert rig_gateway.label_of_model("any/qwen4-unc-v6") == "qwen4-unc-v6"
        labelled = json.loads(json.dumps(CATALOG))
        labelled["families"][0]["label"] = "Qwen4 uncensored"
        rig_gateway._cache["cat"] = labelled
        assert rig_gateway.label_of_model("any/qwen4-unc-v6") == "Qwen4 uncensored"
        rig_gateway._cache["cat"] = CATALOG
        # an id the catalogue does not list, or none at all: nothing, never
        # the internal id
        assert rig_gateway.label_of_model("CA-9/nowhere") == ""
        assert rig_gateway.label_of_model("") == ""
    finally:
        rig_gateway._cache["cat"] = None


def test_the_stored_turn_keeps_the_model_that_answered(gateway_env, mock):
    """End to end: the turn stored with the session carries the catalogue's
    name of the model that answered, beside the machine — so a reloaded
    session shows what answered it, not what is picked today."""
    at = user_page(mock, gateway_env)
    boxes(at)["Model"].set_value("Strata (mock) · CA-1 — running")
    at.run()
    at.chat_input[0].set_value("hi")
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    turn = at.session_state["chat_messages"][-1]
    assert turn["answered_by"] == "CA-1"
    assert turn["answered_model"] == "Strata (mock)"
    assert any("CA-1 · Strata (mock)" in str(c.value)
               for c in at.caption)


def test_duplicate_labels_are_reported_and_disambiguated():
    entries = [{"id": "a/x", "label": "Same", "state": "active"},
               {"id": "b/x", "label": "Same", "state": "active"},
               {"id": "c/y", "label": "Other", "state": "active"}]
    assert rig_gateway.duplicate_labels(entries) == ["Same"]
    # the box keeps them apart with the id — an invented name is never the fix
    assert rig_gateway.model_options(entries) == ["Same — running (a/x)",
                                                  "Same — running (b/x)",
                                                  "Other — running"]


# --- the machine that answered ----------------------------------------------------

def test_the_reply_names_the_answering_machine(gateway_env, mock):
    gateway_env.setenv("AIUI_GATEWAY_URL", mock)
    gateway_env.setenv("AIUI_GATEWAY_KEY", KEY)
    rig_gateway.invalidate(force=True)
    client, err = rig_gateway.client({})
    assert err is None
    stream, machine = rig_gateway.gateway_stream(
        client, model="CA-1/strata",
        messages=[{"role": "user", "content": "hi"}], stream=False)
    assert machine == "CA-1"
    assert stream.choices[0].message.content == REPLY
    # and the line under it: the header value, exactly as the gateway sent it
    assert rig_gateway.answered_caption(machine) == "CA-1"
    assert rig_gateway.answered_caption("") == ""


def test_the_caption_needs_no_lookup(gateway_env, mock):
    # X-Rig-Machine is already the display name — the caption uses it as it
    # stands, with or without a catalog in hand
    gateway_env.setenv("AIUI_GATEWAY_URL", mock)
    gateway_env.setenv("AIUI_GATEWAY_KEY", KEY)
    assert rig_gateway.answered_caption("CA-2") == "CA-2"
    assert rig_gateway.answered_caption("Some rig") == "Some rig"


def test_what_the_map_highlights(gateway_env, mock):
    # every menu entry names its machine, and that is what the pin follows;
    # a listing with no machine falls back to the machine that answered last
    listing = {"entry": {"kind": "model", "machine": "CA-1"}}
    assert rig_gateway.answered_machine(listing, "CA-2") == "CA-1"
    assert rig_gateway.answered_machine({"entry": {}}, "CA-2") == "CA-2"
    assert rig_gateway.answered_machine({}, "") == ""


def test_the_answering_machine_is_remembered_for_the_map(gateway_env, mock):
    at = user_page(mock, gateway_env)
    boxes(at)["Model"].set_value("Uncensored v6 (mock) · CA-2 — running")
    at.run()
    at.chat_input[0].set_value("hi")
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert sent_models() == ["CA-2/llama-uncensored"]
    # the session keeps the header value — CA-1, the door the mock answers on
    assert at.session_state[rig_gateway.ANSWERED_KEY] == "CA-1"