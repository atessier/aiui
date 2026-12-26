"""Tests for tool_loop.py — the Chat's tool rounds over a real OpenAI client.

The gateway is a mock on an ephemeral 127.0.0.1 port that speaks SSE exactly
like rig-gateway does (chunk-per-line, `data: [DONE]`, X-Rig-Machine header),
scripted one response per request. What is offered and what runs comes from a
stub toolset — or, for fetch_url, the real one, whose address guard needs no
server — so no search runs, no proxy is reached and no URL is read.

Run:  .venv/bin/python -m pytest python/tests/test_tool_loop.py -q
"""

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import mcp_tools
import tool_loop
import web_tools

MSGS = [{"role": "user", "content": "weather in Montreal?"}]


# --- the mock gateway -----------------------------------------------------------

class MockGateway:
    """Scripted /v1/chat/completions. `script` is one entry per request: a
    list of (delta, finish_reason) SSE chunks. Every request body is recorded."""

    def __init__(self):
        self.requests = []
        self.script = []
        self.machine = "CA-1"
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(n) or b"{}")
                outer.requests.append(body)
                idx = min(len(outer.requests) - 1, len(outer.script) - 1)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("X-Rig-Machine", outer.machine)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
                for delta, finish in outer.script[idx]:
                    if delta is None:
                        # the include_usage tail: no choices, only the numbers
                        chunk = {"id": "c1", "object": "chat.completion.chunk",
                                 "created": 1, "model": body.get("model", "m"),
                                 "choices": [], "usage": finish}
                    else:
                        chunk = {"id": "c1", "object": "chat.completion.chunk",
                                 "created": 1, "model": body.get("model", "m"),
                                 "choices": [{"index": 0, "delta": delta,
                                              "finish_reason": finish}]}
                    self.wfile.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def client(self):
        import openai
        return openai.OpenAI(base_url=f"http://127.0.0.1:{self.port}/v1",
                             api_key="test-key", max_retries=0, timeout=15)

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def gw():
    g = MockGateway()
    yield g
    g.stop()


# --- script helpers --------------------------------------------------------------

def tool_round(call_id, name, arguments, split=1):
    """One SSE response that streams a single tool call: the id and name in
    the first delta, the arguments in `split` pieces, finish_reason after."""
    chunks = []
    head = {"tool_calls": [{"index": 0, "id": call_id, "type": "function",
                            "function": {"name": name, "arguments": arguments[:0]}}]}
    chunks.append((head, None))
    step = max(len(arguments) // split, 1)
    for i in range(0, len(arguments), step):
        chunks.append(({"tool_calls": [{"index": 0,
                                        "function": {"arguments": arguments[i:i + step]}}]},
                       None))
    chunks.append(({}, "tool_calls"))
    return chunks


def answer_round(*texts, reasoning=None):
    chunks = []
    if reasoning:
        chunks.append(({"reasoning_content": reasoning}, None))
    for t in texts:
        chunks.append(({"content": t}, None))
    chunks.append(({}, "stop"))
    return chunks


class StubToolset:
    """What the loop asks for tools and runs: a fixed list, and one canned
    (result, step) per tool name."""

    def __init__(self, names, results):
        self._schemas = [{"type": "function", "function": {"name": n,
                        "description": n, "parameters": {"type": "object"}}}
                        for n in names]
        self._results = results
        self.ran = []

    def schemas(self, force=False):
        return self._schemas

    def run(self, name, arguments):
        self.ran.append((name, arguments))
        out = self._results[name]
        return out if isinstance(out, tuple) else (out, {"kind": "tool",
                                                         "label": name, "ok": True})


def usage_tail(completion_tokens, prompt_tokens=8):
    """The chunk `stream_options: include_usage` adds to the end of a stream:
    no choices, the token counts. `finish` carries the usage here (the mock
    writes it as `"usage"` when the delta is None)."""
    return (None, {"prompt_tokens": prompt_tokens,
                   "completion_tokens": completion_tokens,
                   "total_tokens": prompt_tokens + completion_tokens})


class FakeClock:
    """A monotonic clock that steps by a fixed amount per call, so a rate is
    an exact number in the test instead of a wall-clock accident. The first
    call — the one that starts the turn — returns `start`."""

    def __init__(self, start=1000.0, step=0.5):
        self.start = start
        self.step = step
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self.start + (self.calls - 1) * self.step


def run(gw, client, tools_enabled=True, max_rounds=tool_loop.MAX_TOOL_ROUNDS,
        toolset=None, **kw):
    """run_answer() collected into (events, done, content, steps)."""
    events = list(tool_loop.run_answer(client, "main/m", MSGS,
                                       tools_enabled=tools_enabled,
                                       max_rounds=max_rounds,
                                       toolset=toolset or StubToolset([], {}),
                                       **kw))
    done = next(e for e in events if e["type"] == "done")
    content = "".join(e["text"] for e in events if e["type"] == "content")
    steps = [e["step"] for e in events if e["type"] == "step"]
    return events, done, content, steps


# --- the loops the task names -----------------------------------------------------

SEARCH_RESULT = json.dumps([{"title": "M3.ca", "url": "https://m3.ca",
                             "content": "-4C snow"}])
SEARCH_STEP = {"kind": "search", "label": "Searched: Montreal weather", "ok": True}


def test_search_then_answer(gw):
    toolset = StubToolset(["safe-web__web_search", "fetch_url"],
                          {"safe-web__web_search": (SEARCH_RESULT, SEARCH_STEP)})
    gw.script = [tool_round("call_1", "safe-web__web_search",
                            '{"query": "Montreal weather"}'),
                 answer_round("Snowing in Montreal, -4C.")]
    events, done, content, steps = run(gw, gw.client(), toolset=toolset)
    assert content == "Snowing in Montreal, -4C."
    assert done["machine"] == "CA-1"          # X-Rig-Machine carried through
    assert done["rounds"] == 1
    assert done["no_tool_support"] is False
    assert steps == [SEARCH_STEP]
    # two requests: the tool call, then the follow-up with the tool answer
    assert len(gw.requests) == 2
    first, second = gw.requests
    # what is offered is the toolset's list, and nothing else
    assert [t["function"]["name"] for t in first["tools"]] == \
        ["safe-web__web_search", "fetch_url"]
    assert first["tool_choice"] == "auto"
    assert second["messages"][:1] == MSGS
    assistant = second["messages"][1]
    assert assistant["role"] == "assistant"
    assert assistant["tool_calls"][0]["id"] == "call_1"
    assert json.loads(assistant["tool_calls"][0]["function"]["arguments"]) == \
        {"query": "Montreal weather"}
    tool_msg = second["messages"][2]
    assert tool_msg["role"] == "tool"
    assert tool_msg["tool_call_id"] == "call_1"
    assert json.loads(tool_msg["content"])[0]["title"] == "M3.ca"


def test_fetch_then_answer(gw):
    """fetch_url runs for real: a public address that cannot be resolved here
    is refused by the guard, so this checks the wiring, not the network — the
    step and the tool message the model gets."""
    toolset = StubToolset(["fetch_url"],
                          {"fetch_url": ("The page says 42.",
                                         {"kind": "fetch", "label": "Read: example.com",
                                          "ok": True})})
    gw.script = [tool_round("call_2", "fetch_url",
                            '{"url": "http://example.com/answer"}'),
                 answer_round("According to the page, 42.")]
    _, done, content, steps = run(gw, gw.client(), toolset=toolset)
    assert content == "According to the page, 42."
    assert steps == [{"kind": "fetch", "label": "Read: example.com", "ok": True}]
    tool_msg = gw.requests[1]["messages"][2]
    assert tool_msg["content"] == ("[1] example.com\nThe page says 42.\n\n"
                                   "reads left: 5 (failures left: 4)")


def test_blocked_fetch_is_a_failed_step_not_a_crash(gw):
    """The real toolset, the real guard: a local address is refused before
    anything connects, and the turn carries on with the refusal as text."""
    toolset = mcp_tools.Toolset(url="http://127.0.0.1:1", spec="")
    gw.script = [tool_round("call_3", "fetch_url", '{"url": "http://127.0.0.1/x"}'),
                 answer_round("I could not read that page.")]
    _, done, content, steps = run(gw, gw.client(), toolset=toolset)
    assert content == "I could not read that page."
    assert steps[0]["ok"] is False and steps[0]["kind"] == "fetch"
    assert "not a public address" in gw.requests[1]["messages"][2]["content"]


def test_the_cap_is_eight_rounds_then_the_model_must_answer(gw):
    """The mock keeps calling tools until the cap — eight rounds run — and
    the ninth request still carries the tool list, but asks for tool_choice
    "none" and says so in the conversation itself."""
    assert tool_loop.MAX_TOOL_ROUNDS == 8
    toolset = StubToolset(["safe-web__web_search"], {"safe-web__web_search": "[] result"})
    gw.script = [tool_round(f"c{i}", "safe-web__web_search", f'{{"query": "q{i}"}}')
                 for i in range(8)]
    gw.script.append(answer_round("The answer after the cap."))
    _, done, content, steps = run(gw, gw.client(), toolset=toolset)
    assert content == "The answer after the cap."
    assert done["rounds"] == 8
    assert len(steps) == 8
    assert len(gw.requests) == 9
    last = gw.requests[8]
    # every earlier request carried the tools with "auto" …
    assert all(r["tool_choice"] == "auto" for r in gw.requests[:8])
    # … and the one after the cap keeps the list but forbids the calls
    assert [t["function"]["name"] for t in last["tools"]] == ["safe-web__web_search"]
    assert last["tool_choice"] == "none"
    assert last["messages"][-1] == {"role": "user",
                                    "content": tool_loop.FINAL_INSTRUCTION}
    assert done["tool_choice_ignored"] is False


def test_max_rounds_is_a_parameter(gw):
    toolset = StubToolset(["safe-web__web_search"], {"safe-web__web_search": "x"})
    gw.script = ([tool_round("c0", "safe-web__web_search", '{"query": "q"}'),
                  tool_round("c1", "safe-web__web_search", '{"query": "q2"}'),
                  answer_round("done early")])
    _, done, content, _ = run(gw, gw.client(), max_rounds=2, toolset=toolset)
    assert content == "done early"
    assert done["rounds"] == 2                 # exactly two tool rounds ran
    assert len(gw.requests) == 3
    third = gw.requests[2]                     # the request after the cap
    assert "tools" in third                    # the list is kept …
    assert third["tool_choice"] == "none"      # … but nothing may be called
    assert third["messages"][-1]["content"] == tool_loop.FINAL_INSTRUCTION


def test_an_engine_that_answers_none_with_a_call_is_reported(gw):
    """tool_choice "none" ignored: the call comes back anyway. It is dropped
    (never run, never appended), the turn ends with the text that came with
    it, and `done` says the engine ignored the request — the page reports
    that to an admin."""
    toolset = StubToolset(["safe-web__web_search"], {"safe-web__web_search": "x"})
    gw.script = [tool_round("c0", "safe-web__web_search", '{"query": "q"}'),
                 tool_round("c1", "safe-web__web_search", '{"query": "q2"}'),
                 # the third round: a call despite "none", with some text
                 [({"content": "One moment. "}, None)]
                 + tool_round("c2", "safe-web__web_search", '{"query": "q3"}')]
    _, done, content, steps = run(gw, gw.client(), max_rounds=2, toolset=toolset)
    assert done["tool_choice_ignored"] is True
    assert len(steps) == 2                     # the third call never ran
    assert len(toolset.ran) == 2               # … and was never executed
    assert content == "One moment. "
    assert len(gw.requests) == 3               # the turn ended there


def test_switch_off_sends_no_tools(gw):
    """With the switch off nothing is offered — and the toolset is not even
    read, so no proxy is contacted for a turn that has no tools."""
    toolset = StubToolset(["safe-web__web_search"], {})
    gw.script = [answer_round("Answered from memory.")]
    events, done, content, steps = run(gw, gw.client(), tools_enabled=False,
                                       toolset=toolset)
    assert content == "Answered from memory."
    assert steps == []
    assert "tools" not in gw.requests[0]
    assert "tool_choice" not in gw.requests[0]
    # and the switch-off is not reported as "can't use tools" — nothing was offered
    assert done["no_tool_support"] is False


def test_model_that_never_calls_a_tool(gw):
    toolset = StubToolset(["safe-web__web_search"], {})
    gw.script = [answer_round("Straight answer.", reasoning="hmm")]
    events, done, content, steps = run(gw, gw.client(), tools_enabled=True,
                                       toolset=toolset)
    assert content == "Straight answer."
    assert steps == []
    assert done["no_tool_support"] is True     # the page shows the note once
    assert [e["text"] for e in events if e["type"] == "reasoning"] == ["hmm"]
    assert "tools" in gw.requests[0]           # tools were offered, just unused


def test_tool_call_id_generated_when_the_stream_omits_it(gw):
    toolset = StubToolset(["safe-web__web_search"],
                          {"safe-web__web_search": "r"})
    # a delta with no id at all
    gw.script = [
        [({"tool_calls": [{"index": 0, "type": "function",
                           "function": {"name": "safe-web__web_search",
                                        "arguments": '{"query": "q"}'}}]}, None),
         ({}, "tool_calls")],
        answer_round("ok"),
    ]
    _, done, content, _ = run(gw, gw.client(), toolset=toolset)
    assert content == "ok"
    second = gw.requests[1]["messages"]
    assert second[1]["tool_calls"][0]["id"].startswith("call_")
    assert second[2]["tool_call_id"] == second[1]["tool_calls"][0]["id"]


# --- how fast the answer came (polish: the line under it) -----------------------------

def test_every_round_asks_for_the_usage_tail(gw):
    """The token counts ride the stream (stream_options.include_usage), so the
    rate needs no second request and no count of the prompt."""
    toolset = StubToolset(["safe-web__web_search"],
                          {"safe-web__web_search": "[]"})
    gw.script = [tool_round("c0", "safe-web__web_search", '{"query": "q"}'),
                 answer_round("Answered.")]
    run(gw, gw.client(), toolset=toolset)
    assert len(gw.requests) == 2
    assert all(r.get("stream_options") == {"include_usage": True}
               for r in gw.requests)


def test_the_rate_comes_from_the_streams_usage(gw):
    """One round: reasoning, three content deltas, the stop chunk, the usage
    tail. The clock steps 0.5s per call, in this order — t0 (1000.0),
    reasoning (1000.5), a, b, c (1002.0), stop chunk (1002.5), done (1003.0) —
    so the round's tokens span 1.5s and 120 of them are exactly 80 t/s."""
    gw.script = [answer_round("a", "b", "c", reasoning="think") + [usage_tail(120)]]
    _, done, content, _ = run(gw, gw.client(), toolset=StubToolset([], {}),
                              clock=FakeClock())
    assert content == "abc"
    speed = done["speed"]
    assert speed["tokens"] == 120                # the engine's number, not ours
    assert speed["approx"] is False
    assert speed["tps"] == 120 / 1.5             # 80.0, exact on the fake clock
    assert speed["first_word_s"] == 0.5          # t0 → the first token seen
    assert speed["total_s"] == 3.0               # t0 → the done event
    assert speed["requests"] == 1


def test_the_done_event_carries_the_usage_counts(gw):
    """The page's context meter reads the engine's own counts off the done
    event: prompt + completion of the round that sent the tail."""
    gw.script = [answer_round("a", "b", "c") + [usage_tail(120)]]
    _, done, content, _ = run(gw, gw.client(), toolset=StubToolset([], {}))
    assert content == "abc"
    assert done["usage"] == {"prompt_tokens": 8, "completion_tokens": 120}


def test_the_usage_counts_come_from_the_last_round_that_reported(gw):
    """A tool round with a tail, then an answer round with a bigger one: the
    done event carries the answer round's — the last request is what filled
    the window."""
    toolset = StubToolset(["safe-web__web_search"],
                          {"safe-web__web_search": "[]"})
    gw.script = [tool_round("c0", "safe-web__web_search", '{"query": "q"}')
                 + [usage_tail(30)],
                 answer_round("x") + [usage_tail(120)]]
    _, done, content, steps = run(gw, gw.client(), toolset=toolset)
    assert content == "x" and len(steps) == 1
    assert done["usage"] == {"prompt_tokens": 8, "completion_tokens": 120}


def test_without_a_usage_tail_the_done_event_says_none(gw):
    """An engine that ignores stream_options sends no tail: the meter stays
    quiet rather than guessing."""
    gw.script = [answer_round("a")]
    _, done, _content, _ = run(gw, gw.client(), toolset=StubToolset([], {}))
    assert done["usage"] is None


def test_without_usage_the_deltas_are_counted_and_marked(gw):
    """No usage tail (an engine that ignores stream_options): the count is the
    number of deltas the loop consumed — reasoning included — and it says it is
    an estimate."""
    gw.script = [answer_round("a", "b", "c", reasoning="think")]
    _, done, _content, _ = run(gw, gw.client(), toolset=StubToolset([], {}),
                              clock=FakeClock())
    speed = done["speed"]
    assert speed["tokens"] == 4                  # 1 reasoning + 3 content deltas
    assert speed["approx"] is True
    assert speed["tps"] == 4 / 1.5


def test_with_tools_the_rate_is_the_final_rounds_only(gw):
    """A search round, then the answer: the tool round is out of the rate — it
    is the model asking, not the model answering — but the whole turn's time,
    tool round included, is what the caption's tooltip carries."""
    toolset = StubToolset(["safe-web__web_search"],
                          {"safe-web__web_search": "[]"})
    gw.script = [tool_round("c0", "safe-web__web_search", '{"query": "q"}', split=4),
                 answer_round("x", "y") + [usage_tail(60)]]
    _, done, content, steps = run(gw, gw.client(), toolset=toolset,
                                  clock=FakeClock())
    assert content == "xy" and len(steps) == 1
    speed = done["speed"]
    assert speed["tokens"] == 60 and speed["approx"] is False
    assert speed["requests"] == 2                # both rounds went out
    # the whole answer took longer than the final round's own 1.5s span
    assert speed["total_s"] > 1.5
    # and the rate is the tokens over that round's span, not over the turn
    assert speed["tps"] * speed["total_s"] > 60


def test_a_stream_with_nothing_in_it_reports_no_rate(gw):
    gw.script = [[({}, "stop"), usage_tail(0)]]
    _, done, content, _ = run(gw, gw.client(), toolset=StubToolset([], {}),
                              clock=FakeClock())
    assert content == ""
    assert not done["speed"]


# --- the line under the answer ---------------------------------------------------------

def test_the_caption_names_the_machine_and_the_rate():
    import rig_gateway
    speed = {"tokens": 120, "approx": False, "tps": 80.0,
             "first_word_s": 1.4, "total_s": 3.0, "requests": 1}
    line = rig_gateway.answered_caption("CA-1", speed=speed)
    assert line == "CA-1 · 80 t/s · ttft 1.4 s"
    # an estimated count says so, right on the number
    est = rig_gateway.answered_caption("CA-1",
                                       speed=dict(speed, approx=True, tps=7.34))
    assert est == "CA-1 · ≈7.3 t/s · ttft 1.4 s"
    # no machine, no name — the rate still stands on its own
    assert rig_gateway.answered_caption("", speed=speed) == "80 t/s · ttft 1.4 s"
    # and the whole answer, in the tooltip
    tip = rig_gateway.answered_tooltip(speed)
    assert "3.0 s for the whole answer" in tip and "1 request" in tip
    assert "120 tokens" in tip
    assert rig_gateway.answered_tooltip(None) == ""


def test_the_old_caption_is_unchanged_without_a_speed():
    import rig_gateway
    assert rig_gateway.answered_caption("CA-1") == "CA-1"
    assert rig_gateway.answered_caption("") == ""
    assert rig_gateway.answered_caption("CA-1", speed={"tps": 0}) == "CA-1"


# --- the system message that goes with the tools -----------------------------------

def test_with_the_tools_on_the_model_is_told_the_date():
    from datetime import date
    text = tool_loop.system_prompt("You are helpful.", True)
    assert date.today().isoformat() in text
    assert "live data" in text and "training" in text      # results beat memory
    # … and Strata's brake: engines that read every tool as an errand
    # wander past the point of answering without it.
    assert "up to 6 pages per answer" in text
    assert "Stop searching once you can answer" in text


def test_with_the_tools_off_the_system_message_is_unchanged():
    assert tool_loop.system_prompt("You are helpful.", False) == "You are helpful."


def test_a_picture_the_tool_made_is_carried_in_its_step(gw):
    """generate_image returns a markdown line; the loop keeps it on the step so
    the page can render it under the answer."""
    line = "![tiger](http://127.0.0.1:8092/generated/tiger.png)"
    toolset = StubToolset(["sd-image-async__generate_image"],
                          {"sd-image-async__generate_image":
                               (f"Here:\n\n{line}",
                                {"kind": "image", "label": "Image: tiger", "ok": True,
                                 "image": line})})
    gw.script = [tool_round("c1", "sd-image-async__generate_image",
                            '{"prompt": "tiger"}'),
                 answer_round("Here is the tiger.")]
    _, done, content, steps = run(gw, gw.client(), toolset=toolset)
    assert steps[0]["image"] == line
    assert mcp_tools.render_images(steps) == [line]


# --- assemble_tool_calls, on its own ----------------------------------------------

def ns(**kw):
    return SimpleNamespace(**kw)


def test_assemble_merges_split_arguments():
    deltas = [
        ns(index=0, id="call_1", type="function",
           function=ns(name="web_search", arguments="")),
        ns(index=0, function=ns(arguments='{"query": "Mon')),
        ns(index=0, function=ns(arguments='treal"}')),
        ns(index=1, id="call_2", type="function",
           function=ns(name="fetch_url", arguments='{"url": "h')),
        ns(index=1, function=ns(arguments='ttp://x"}')),
    ]
    calls = tool_loop.assemble_tool_calls(deltas)
    assert [c["id"] for c in calls] == ["call_1", "call_2"]
    assert [c["name"] for c in calls] == ["web_search", "fetch_url"]
    assert json.loads(calls[0]["arguments"]) == {"query": "Montreal"}
    assert json.loads(calls[1]["arguments"]) == {"url": "http://x"}


def test_assemble_handles_missing_index():
    deltas = [ns(id="a", function=ns(name="web_search", arguments="{}")),
              ns(function=ns(arguments='{"x": 1}'))]
    calls = tool_loop.assemble_tool_calls(deltas)
    assert len(calls) == 2
    assert calls[1]["arguments"] == '{"x": 1}'


def test_assemble_empty():
    assert tool_loop.assemble_tool_calls([]) == []
    assert tool_loop.assemble_tool_calls(None) == []


# --- tool-call markup, never shown ------------------------------------------------
#
# Some engines print the call as text instead of a tool_calls delta. The tags
# are built here from chr(60) so no editor, shell or renderer between this
# file and the test run can eat or complete them.

LT = chr(60)
TOOL_CALL_OPEN = LT + "tool_call>"
TOOL_CALL_CLOSE = LT + "/tool_call>"
FUNCTION_OPEN = LT + "function=fetch_url>"
FUNCTION_CLOSE = LT + "/function>"


def _strata_call(url="http://example.com"):
    """One Strata-style call, as the engine prints it: a tool_call tag pair
    wrapping a function tag."""
    return (TOOL_CALL_OPEN + FUNCTION_OPEN
            + '{"url": "' + url + '"}' + FUNCTION_CLOSE + TOOL_CALL_CLOSE)


def test_markup_in_the_answer_is_stripped_and_the_words_around_it_stay(gw):
    toolset = StubToolset(["safe-web__web_search"], {"safe-web__web_search": "r"})
    answer = ("The page says " + _strata_call() + " — that is the answer.")
    gw.script = [tool_round("c0", "safe-web__web_search", '{"query": "q"}'),
                 answer_round(answer)]
    events, done, content, steps = run(gw, gw.client(), toolset=toolset)
    assert content == "The page says  — that is the answer."
    assert "<" not in content and "tool_call" not in content
    assert done["content"] == content
    assert not done["tool_choice_ignored"]


def test_an_answer_of_pure_markup_becomes_the_fallback_line(gw):
    """The bug seen live on Dec 21: after the rounds, the engine prints the
    call and nothing else. The screen gets the plain line; the steps under
    it say what was tried."""
    toolset = StubToolset(["safe-web__web_search"], {"safe-web__web_search": "r"})
    gw.script = [tool_round("c0", "safe-web__web_search", '{"query": "q"}'),
                 answer_round(_strata_call())]
    events, done, content, steps = run(gw, gw.client(), toolset=toolset)
    assert content == tool_loop.LIMIT_MESSAGE
    assert content == "I couldn't finish within the lookup limit"
    assert len(steps) == 1 and steps[0]["ok"] is True
    assert done["content"] == content


def test_json_format_markup_is_stripped_too(gw):
    toolset = StubToolset(["safe-web__web_search"], {"safe-web__web_search": "r"})
    answer = ("Done. " + TOOL_CALL_OPEN + '{"name": "fetch_url", '
              + '"arguments": {"url": "http://x"}}' + TOOL_CALL_CLOSE)
    gw.script = [tool_round("c0", "safe-web__web_search", '{"query": "q"}'),
                 answer_round(answer)]
    _, done, content, _steps = run(gw, gw.client(), toolset=toolset)
    assert content == "Done. "                 # the words around it stay as sent
    assert "<" not in content


def test_markup_split_across_chunks_is_never_shown(gw):
    """The opening tag arrives one delta at a time — the streamer holds the
    tail back, so no partial tag ever reaches the screen."""
    toolset = StubToolset(["safe-web__web_search"], {"safe-web__web_search": "r"})
    call = _strata_call()
    pieces = [call[i:i + 3] for i in range(0, len(call), 3)]
    chunks = [({"content": p}, None) for p in pieces] + [({}, "stop")]
    gw.script = [tool_round("c0", "safe-web__web_search", '{"query": "q"}'), chunks]
    events, done, content, _steps = run(gw, gw.client(), toolset=toolset)
    assert content == tool_loop.LIMIT_MESSAGE
    for ev in events:
        if ev["type"] == "content":
            assert "<" not in ev["text"] and "tool" not in ev["text"]


def test_a_call_that_never_closes_is_markup_to_the_end(gw):
    """Truncated mid-call (the engine hit its limit): everything from the
    opening tag on is the call, not the answer."""
    truncated = TOOL_CALL_OPEN + FUNCTION_OPEN + '{"url": "http://x"'
    assert tool_loop.strip_tool_markup("Answer: " + truncated) == "Answer:"


def test_strip_tool_markup_leaves_plain_text_alone():
    assert tool_loop.strip_tool_markup("No markup here, just < and >.") == \
        "No markup here, just < and >."
    assert tool_loop.strip_tool_markup("") == ""


def test_the_stripper_releases_a_held_tail_that_never_grew():
    s = tool_loop.MarkupStripper()
    assert s.feed("a " + LT) == "a "          # "<" held: could grow
    assert s.feed("b") == LT + "b"            # it did not: both out
    assert s.flush() == ""
    assert not s.saw_markup

# --- a slow tool announces itself (polish, Dec 25) -------------------------------------

def test_a_slow_tool_says_so_while_it_runs_and_only_then(gw):
    import turn_view
    toolset = StubToolset(["hq", "quick"], {"hq": "a picture", "quick": "a result"})
    toolset.busy_label = lambda name: "Generating…" if name == "hq" else None
    said, during = [], []
    real = toolset.run

    def run_tool(name, arguments):
        during.append((name, list(said)))
        return real(name, arguments)
    toolset.run = run_tool
    gw.script = [tool_round("c1", "hq", "{}"), tool_round("c2", "quick", "{}"),
                 answer_round("Here it is.")]
    slot = type("Slot", (), {"markdown": lambda self, text: None})()
    _, content, steps, _ = turn_view.render_events(
        tool_loop.run_answer(gw.client(), "main/m", MSGS, toolset=toolset),
        slot, slot, on_busy=said.append)
    assert content == "Here it is." and len(steps) == 2
    assert during == [("hq", ["Generating…"]), ("quick", ["Generating…", None])]
    assert said == ["Generating…", None, None]
