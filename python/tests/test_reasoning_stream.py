"""Reasoning streams live into its box — turn_view's two renderers, against a
mock SSE stream that carries reasoning_content, tool_calls and content.

The page used to render the reasoning deltas only behind a "Stream reasoning"
toggle (gone since P8), and the toggle was off by default and disabled for any model the gateway
catalogue does not declare "thinking" for — so in gateway mode the reasoning
never showed while it streamed (it appeared only once the answer settled). The
renderers here have no toggle: every delta goes into the Reasoning slot as it
arrives, and the order is observable because a slot is just a recorder.

    .venv/bin/python -m pytest python/tests/test_reasoning_stream.py -q
"""
from __future__ import annotations

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import tool_loop          # noqa: E402
from test_user_picker import gateway_env, mock, user_page      # noqa: E402,F401
import turn_view          # noqa: E402


class Slot:
    """A recording stand-in for a Streamlit slot: every markdown() call."""

    def __init__(self, name):
        self.name = name
        self.written = []

    def markdown(self, text):
        self.written.append(str(text))


# --- render_events: the gateway branch (tool loop) -----------------------------

def events(*rounds):
    """A scripted tool_loop.run_answer(): one list of events per round."""
    for ev in rounds:
        yield ev


def test_reasoning_renders_as_it_arrives_before_any_answer():
    think, answer = Slot("think"), Slot("answer")
    seen = {"first_reasoning": [], "first_content": []}
    out = turn_view.render_events(
        events({"type": "reasoning", "text": "hmm"},
               {"type": "reasoning", "text": " a fox"},
               {"type": "step", "step": {"kind": "search", "label": "Searched: fox"}},
               {"type": "reasoning", "text": " and now"},
               {"type": "content", "text": "The answer"},
               {"type": "content", "text": " is red"},
               {"type": "done", "machine": "CA-1", "steps": [], "no_tool_support": False,
                "rounds": 1, "content": "The answer is red"}),
        think, answer,
        on_first_reasoning=lambda t: seen["first_reasoning"].append(t),
        on_first_content=lambda r: seen["first_content"].append(r))
    reasoning, content, steps, done = out

    # every reasoning delta rendered, accumulated, in arrival order — with no
    # toggle anywhere: this is the fix
    assert think.written == ["hmm", "hmm a fox", "hmm a fox and now"]
    assert reasoning == "hmm a fox and now"
    # the answer rendered below it, cursor and all, after the reasoning was done
    assert answer.written == ["The answer▌", "The answer is red▌"]
    assert content == "The answer is red"
    # the first-reasoning callback fires once, with what had arrived by then;
    # the first-content callback once, with the reasoning as it stood
    assert seen["first_reasoning"] == ["hmm"]
    assert seen["first_content"] == ["hmm a fox and now"]
    assert steps == [{"kind": "search", "label": "Searched: fox"}]
    assert done["machine"] == "CA-1"


def test_a_model_that_does_not_reason_leaves_the_box_empty():
    think, answer = Slot("think"), Slot("answer")
    fired = []
    reasoning, content, _steps, _done = turn_view.render_events(
        events({"type": "content", "text": "hello"},
               {"type": "done", "machine": "", "steps": [], "no_tool_support": True,
                "rounds": 0, "content": "hello"}),
        think, answer, on_first_reasoning=lambda t: fired.append(t))
    assert think.written == [] and fired == []
    assert reasoning == "" and content == "hello"
    assert answer.written == ["hello▌"]


def test_a_missing_done_event_yields_an_empty_one():
    _r, _c, _s, done = turn_view.render_events(
        events({"type": "content", "text": "x"}), Slot("t"), Slot("a"))
    assert done == {}


def _content(*texts):
    return [{"type": "content", "text": t} for t in texts]


STEP = {"type": "step", "step": {"kind": "search", "label": "Searched: gpu"}}


@pytest.mark.parametrize("before, after", [
    (["for just ", "the GPU."], ["Here's what", " I found"]),
    (["for just the GPU.\n"], ["\n", "\n\nHere's what", " I found"]),    # its own breaks: not doubled
])
def test_the_text_of_two_rounds_is_two_paragraphs(before, after):
    answer = Slot("answer")
    _r, content, _s, _d = turn_view.render_events(
        events(*_content(*before), STEP, STEP, *_content(*after)), Slot("think"), answer)
    assert content == "for just the GPU.\n\nHere's what I found"
    # while it streams too: from the first piece of the second round on
    assert answer.written[-2:] == ["for just the GPU.\n\nHere's what▌",
                                   "for just the GPU.\n\nHere's what I found▌"]


def test_no_break_where_there_is_nothing_to_separate():
    def content_of(*evs):
        return turn_view.render_events(events(*evs), Slot("t"), Slot("a"))[1]
    assert content_of(STEP, *_content("The answer")) == "The answer"
    assert content_of(*_content("Let me look."), STEP) == "Let me look."
    assert content_of(*_content("one", " two\n", "- three")) == "one two\n- three"


# --- render_stream: the direct branch -------------------------------------------

def chunk(reasoning=None, content=None):
    delta = SimpleNamespace(reasoning_content=reasoning, content=content)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta)])


def test_render_stream_same_guarantees():
    think, answer = Slot("think"), Slot("answer")
    fired = []
    reasoning, content, usage = turn_view.render_stream(
        [SimpleNamespace(choices=[]),            # no choices: skipped
         chunk(reasoning="hmm"), chunk(reasoning=" a fox"),
         chunk(content="The "), chunk(content="answer"),
         chunk()],
        think, answer, on_first_reasoning=lambda t: fired.append(t))
    assert think.written == ["hmm", "hmm a fox"]
    assert answer.written == ["The ▌", "The answer▌"]
    assert fired == ["hmm"]
    assert reasoning == "hmm a fox" and content == "The answer"
    assert usage is None                         # this stream carried no tail


def test_render_stream_captures_the_usage_tail():
    """The chunk `stream_options={"include_usage": True}` adds at the end —
    no choices, only the counts — is what the page's context meter reads."""
    tail = SimpleNamespace(choices=[], usage={"prompt_tokens": 700,
                                               "completion_tokens": 50,
                                               "total_tokens": 750})
    _r, _c, usage = turn_view.render_stream(
        [chunk(content="hi"), tail], Slot("think"), Slot("answer"))
    assert usage == {"prompt_tokens": 700, "completion_tokens": 50}


# --- the whole path: a mock SSE server, the real tool loop, the real renderer ---

def _sse(chunks):
    return b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks) \
        + b"data: [DONE]\n\n"


def _delta(reasoning=None, content=None, tool_calls=None, finish=None):
    d = {}
    if reasoning is not None:
        d["reasoning_content"] = reasoning
    if content is not None:
        d["content"] = content
    if tool_calls is not None:
        d["tool_calls"] = tool_calls
    return {"id": "c1", "object": "chat.completion.chunk", "created": 1,
            "model": "m", "choices": [{"index": 0, "delta": d, "finish_reason": finish}]}


class StubToolset:
    def schemas(self, force=False):
        return [{"type": "function",
                 "function": {"name": "fetch_url", "description": "read",
                              "parameters": {"type": "object"}}}]

    def run(self, name, arguments):
        return ("page text", {"kind": "fetch", "label": f"Read: {name}", "ok": True})


def test_reasoning_and_tool_calls_and_content_together():
    """Round one streams reasoning deltas and a tool call; round two streams
    more reasoning and the answer. The renderer must show the reasoning of
    both rounds live, in order, and hand the loop's steps and done event back."""
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            requests.append(body)
            if len(requests) == 1:
                chunks = [_delta(reasoning="let me "),
                          _delta(reasoning="check the page"),
                          _delta(tool_calls=[{"index": 0, "id": "call_1",
                                              "type": "function",
                                              "function": {"name": "fetch_url",
                                                           "arguments": ""}}]),
                          _delta(tool_calls=[{"index": 0,
                                              "function": {"arguments": '{"url": "http://x"}'}}]),
                          _delta(finish="tool_calls")]
            else:
                chunks = [_delta(reasoning="the page says "),
                          _delta(reasoning="red"),
                          _delta(content="The fox is "),
                          _delta(content="red"),
                          _delta(finish="stop")]
            raw = _sse(chunks)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("X-Rig-Machine", "CA-1")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        import openai
        client = openai.OpenAI(base_url=f"http://127.0.0.1:{srv.server_address[1]}/v1",
                               api_key="test-key-not-real", max_retries=0)
        think, answer = Slot("think"), Slot("answer")
        reasoning, content, steps, done = turn_view.render_events(
            tool_loop.run_answer(client, "m", [{"role": "user", "content": "fox?"}],
                                 tools_enabled=True, toolset=StubToolset()),
            think, answer)
    finally:
        srv.shutdown()
        srv.server_close()

    # both rounds' reasoning rendered live, accumulated, before the answer
    assert think.written == ["let me ", "let me check the page",
                             "let me check the pagethe page says ",
                             "let me check the pagethe page says red"]
    assert answer.written == ["The fox is ▌", "The fox is red▌"]
    assert reasoning == "let me check the pagethe page says red"
    assert content == "The fox is red"
    # the tool ran, its step is back, and the loop names the machine
    assert steps == [{"kind": "fetch", "label": "Read: fetch_url", "ok": True}]
    assert done["machine"] == "CA-1" and done["rounds"] == 1
    # the second request carried the tool answer back
    assert requests[1]["messages"][-1]["role"] == "tool"


# --- the page is wired to it -----------------------------------------------------

CATALOG = {"machines": [{"name": "CA-1", "display_name": "CA-1", "has_rig_switch": False,
                         "reachable": True, "auto_switch": False, "hold_until": None,
                         "models": [{"id": "CA-1/strata", "engine": "strata",
                                     "label": "Strata", "state": "active",
                                     "restricted": False, "family": None, "vision": False}],
                         "families": [], "family_vision": {}}],
           "families": []}


@pytest.mark.usefixtures("no_live_rigs")
def test_chat_page_renders_reasoning_without_the_toggle():
    """End to end through AppTest: gateway mode, the mock streams reasoning
    and the answer in one round, the toggle is never touched — and the
    reasoning is on the page when the turn settles."""
    import os
    from streamlit.testing.v1 import AppTest

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            raw = json.dumps(CATALOG).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            chunks = [_delta(reasoning="thinking about the fox"),
                      _delta(content="It is red."), _delta(finish="stop")]
            raw = _sse(chunks)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("X-Rig-Machine", "CA-1")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    here = Path(__file__).resolve().parent
    env = {"AIUI_DEV_LOCAL": "1", "STREAMLIT_SERVER_ADDRESS": "127.0.0.1",
           "AIUI_GATEWAY_URL": f"http://127.0.0.1:{srv.server_address[1]}/v1",
           "AIUI_GATEWAY_KEY": "page-test-key-not-real"}
    old = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    for k in ("AIUI_DEV_EMAIL", "AIUI_OWNERS", "LLM_BACKENDS", "RIG_SWITCHES"):
        os.environ.pop(k, None)
    try:
        import rig_gateway
        rig_gateway.invalidate(force=True)
        at = AppTest.from_file(str(here.parent / "chat" / "app_chat.py"),
                               default_timeout=90)
        at.run()
        assert not at.exception, [e.value for e in at.exception]
        at.chat_input[0].set_value("what colour?")
        at.run()
        assert not at.exception, [e.value for e in at.exception]
        assert not at.error, [e.value for e in at.error]
        texts = [str(m.value) for m in at.markdown]
        assert any("thinking about the fox" in t for t in texts), texts
        assert any("It is red." in t for t in texts), texts
        turn = at.session_state["chat_messages"][-1]
        assert turn["content"] == "It is red."
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        import rig_gateway
        rig_gateway.invalidate(force=True)
        srv.shutdown()
        srv.server_close()


@pytest.mark.usefixtures("no_live_rigs")
def test_a_two_round_answer_is_saved_and_shown_as_two_paragraphs(monkeypatch):
    """The page itself: text, a tool call, more text. The stored turn has the break, and
    the page shows the stored text on the run that streamed it and on the next one."""
    from streamlit.testing.v1 import AppTest

    import rig_gateway

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, kind, raw):
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            self._send("application/json", json.dumps(CATALOG).encode())

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if body["messages"][-1]["role"] == "tool":
                chunks = [_delta(content="Here's what I found"), _delta(finish="stop")]
            else:       # a tool nobody offers: refused, which is a round like any other
                chunks = [_delta(content="for just the GPU."),
                          _delta(tool_calls=[{"index": 0, "id": "c1", "type": "function",
                                              "function": {"name": "no_such_tool",
                                                           "arguments": "{}"}}]),
                          _delta(finish="tool_calls")]
            self._send("text/event-stream", _sse(chunks))

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    for k in ("AIUI_DEV_EMAIL", "AIUI_OWNERS", "LLM_BACKENDS", "RIG_SWITCHES", "AIUI_MCP_URL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AIUI_DEV_LOCAL", "1")
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", "127.0.0.1")
    try:
        at = user_page(f"http://127.0.0.1:{srv.server_address[1]}/v1", monkeypatch)
        at.chat_input[0].set_value("how much?").run()
        wanted = "for just the GPU.\n\nHere's what I found"
        assert at.session_state["chat_messages"][-1]["content"] == wanted
        assert wanted in [m.value for m in at.markdown]
        at.run()
        assert wanted in [m.value for m in at.markdown]
        assert not at.exception, [e.value for e in at.exception]
    finally:
        rig_gateway.invalidate(force=True)
        srv.shutdown()
        srv.server_close()


_USAGE_TAIL = {"id": "u1", "object": "chat.completion.chunk", "created": 1,
               "model": "m", "choices": [],
               "usage": {"prompt_tokens": 700, "completion_tokens": 50,
                         "total_tokens": 750}}


@pytest.mark.parametrize("setting, opened", [(None, False), (False, False), (True, True)])
def test_the_reasoning_is_folded_and_no_toggle_says_otherwise(
        gateway_env, mock, monkeypatch, setting, opened):                   # noqa: F811
    """P8: "stream_reasoning" in config.json opens it while it arrives; the page has no
    switch for it. Afterwards it is folded either way."""
    from streamlit.delta_generator import DeltaGenerator

    import rig_gateway
    import session_store
    load, begun = session_store.load_config, []
    monkeypatch.setattr(session_store, "load_config", lambda *a, **k: {
        **load(*a, **k), **({} if setting is None else {"stream_reasoning": setting})})
    status = DeltaGenerator.status
    monkeypatch.setattr(DeltaGenerator, "status", lambda self, label, *, expanded=False, **k: (
        begun.append(expanded), status(self, label, expanded=expanded, **k))[1])
    pick = rig_gateway.sidebar_user
    monkeypatch.setattr(rig_gateway, "sidebar_user", lambda *a: (
        lambda p: (setattr(p, "caps", {*p.caps, "thinking"}), p)[1])(pick(*a)))

    def answer(*a, **k):
        yield {"type": "reasoning", "text": "about the fox"}
        yield {"type": "content", "text": "It is red."}
        yield {"type": "done", "machine": "", "steps": [], "content": "It is red.", "usage": None,
               "no_tool_support": False, "rounds": 0, "speed": None, "tool_choice_ignored": False}
    monkeypatch.setattr(tool_loop, "run_answer", answer)
    monkeypatch.setenv("AIUI_MCP_TOOLS", "aiui:shopping_search")        # no tool list to ask for
    at = user_page(mock, gateway_env)
    assert "Stream reasoning" not in [t.label for t in at.toggle]
    at.chat_input[0].set_value("what colour?").run()
    assert not at.exception, [e.value for e in at.exception]
    assert begun == [opened]
    box = at.status[0]
    assert not box.proto.expanded and [m.value for m in box.markdown] == ["about the fox"]


@pytest.mark.usefixtures("no_live_rigs")
def test_the_context_meter_shows_used_over_max(monkeypatch):
    """Page level: the stream carries a usage tail and the page knows the
    window — the meter under the last answer reads "used / max tokens",
    amber at 75%, and the numbers ride with the stored turn."""
    import os
    from streamlit.testing.v1 import AppTest

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            raw = json.dumps(CATALOG).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            chunks = [_delta(content="It is red."), _delta(finish="stop"),
                      _USAGE_TAIL]
            raw = _sse(chunks)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("X-Rig-Machine", "CA-1")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    here = Path(__file__).resolve().parent
    env = {"AIUI_DEV_LOCAL": "1", "STREAMLIT_SERVER_ADDRESS": "127.0.0.1",
           "AIUI_GATEWAY_URL": f"http://127.0.0.1:{srv.server_address[1]}/v1",
           "AIUI_GATEWAY_KEY": "page-test-key-not-real"}
    old = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    for k in ("AIUI_DEV_EMAIL", "AIUI_OWNERS", "LLM_BACKENDS", "RIG_SWITCHES"):
        os.environ.pop(k, None)
    try:
        import rig_gateway
        rig_gateway.invalidate(force=True)
        # the page asks rig_gateway for the window; stand in for a config
        # that knows it (the mock catalog declares none)
        monkeypatch = pytest.MonkeyPatch()
        monkeypatch.setattr(rig_gateway, "context_window",
                            lambda model_id, entry=None, cfg=None: 1000)
        try:
            at = AppTest.from_file(str(here.parent / "chat" / "app_chat.py"),
                                   default_timeout=90)
            at.run()
            assert not at.error, [e.value for e in at.error]
            at.chat_input[0].set_value("what colour?")
            at.run()
            assert not at.error, [e.value for e in at.error]
            # about the reply on screen at once, without another run
            texts = [str(m.value) for m in at.bottom.markdown]
            meter = next(t for t in texts if "aiui-meter" in t)
            assert "750 / 1K<div>" in meter, texts
            assert "width:75.0%" in meter and "#F5A524" in meter            # amber from 75% up
            turn = at.session_state["chat_messages"][-1]
            assert turn["context_max"] == 1000      # stored with the answer
            assert any("· 750 / 1K ctx" in str(c.value) for c in at.main.caption)
            assert turn["usage"] == {"prompt_tokens": 700,
                                     "completion_tokens": 50}
        finally:
            monkeypatch.undo()
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        import rig_gateway
        rig_gateway.invalidate(force=True)
        srv.shutdown()
        srv.server_close()