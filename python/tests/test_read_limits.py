"""How many pages one answer may read, and how many may fail. The
model is the scripted gateway of test_tool_loop.py and the pages are fakes.

    .venv/bin/python -m pytest python/tests/test_read_limits.py -q
"""
import json
import re

import pytest
from test_tool_loop import StubToolset, answer_round, gw, run, tool_round   # noqa: F401
from test_user_picker import gateway_env, mock, user_page                   # noqa: F401

import tool_loop


class Pages(StubToolset):
    """fetch_url over fakes: a host with "bad" in it cannot be read."""

    def __init__(self):
        super().__init__(["fetch_url", "safe-web__web_search"], {"safe-web__web_search": "[]"})
        self.asked = []

    def run(self, name, arguments):
        if name != "fetch_url":
            return super().run(name, arguments)
        host = json.loads(arguments)["url"].split("/")[2].lower()
        self.asked.append(host)
        ok = "bad" not in host
        return ("text" if ok else "answered HTTP 403"), {
            "kind": "fetch", "label": f"Read: {host}", "ok": ok, **({} if ok else {"reason": "403"})}


def answer(gw, hosts, **kw):                                                # noqa: F811
    """One answer that reads these pages, one a round: (the toolset, the text each
    result ended with, steps, done)."""
    pages = Pages()
    gw.script = [tool_round(f"c{n}", "fetch_url", json.dumps({"url": f"https://{h}/{n}"}))
                 for n, h in enumerate(hosts)] + [answer_round("done")]
    _, done, content, steps = run(gw, gw.client(), toolset=pages, **kw)
    assert content == "done"
    told = [m["content"] for m in gw.requests[-1]["messages"] if m["role"] == "tool"]
    return pages, told, steps, done


def left(told):
    return [tuple(map(int, re.search(r"\n\nreads left: (\d+) \(failures left: (\d+)\)$", t).groups()))
            for t in told]


@pytest.mark.parametrize("context, limit", [
    (None, 6), (0, 6), (131072, 6), (255_999, 6), (256_000, 12), (262_144, 12), (1_048_576, 12)])
def test_the_limit_goes_by_the_window(gw, context, limit):                  # noqa: F811
    # one page a round, so more rounds than the eight that other tools get
    pages, told, steps, done = answer(gw, [f"h{n}.example" for n in range(limit + 1)],
                                      context=context)
    assert len(pages.asked) == limit                    # the one after was not requested
    assert left(told) == [(n, 4) for n in range(limit - 1, -1, -1)] + [(0, 4)]
    assert told[-1].startswith(f"Not read: {limit} pages is the most")
    assert steps[-1] == {"kind": "fetch", "label": f"Read: h{limit}.example", "ok": False,
                         "reason": "read limit reached"}
    assert f"up to {limit} pages" in tool_loop.system_prompt("x", True, context=context)


def test_a_failure_is_not_a_read(gw):                                       # noqa: F811
    hosts = ["bad1.example", *(f"h{n}.example" for n in range(3)), "bad2.example",
             *(f"h{n}.example" for n in range(3, 6))]
    pages, told, _, _ = answer(gw, hosts)
    assert len(pages.asked) == 8
    assert left(told) == [(6, 3), (5, 3), (4, 3), (3, 3), (3, 2), (2, 2), (1, 2), (0, 2)]


def test_four_failures_end_it(gw):                                          # noqa: F811
    pages, told, steps, _ = answer(gw, [f"bad{n}.example" for n in range(4)] + ["good.example"])
    assert "good.example" not in pages.asked and left(told)[-1] == (6, 0)
    assert "4 pages could not be read" in told[-1] and steps[-1]["reason"] == "failure limit reached"


def test_a_host_gets_two_tries_and_others_go_on(gw):                        # noqa: F811
    pages, told, steps, _ = answer(
        gw, ["bad.example", "BAD.example", "bad.example", "bad.example.", "good.example"])
    assert pages.asked == ["bad.example", "bad.example", "good.example"]
    # what was not tried costs nothing
    assert left(told) == [(6, 3), (6, 2), (6, 2), (6, 2), (5, 2)]
    assert "Use another site" in told[2] and steps[2]["reason"] == "2 failures on this host"


def test_several_in_one_round_are_counted_one_by_one(gw):                   # noqa: F811
    pages = Pages()
    calls = [({"tool_calls": [{"index": n, "id": f"c{n}", "type": "function", "function": {
        "name": "fetch_url", "arguments": json.dumps({"url": f"https://h{n}.example/"})}}]}, None)
        for n in range(8)]
    gw.script = [calls + [({}, "tool_calls")], answer_round("done")]
    run(gw, gw.client(), toolset=pages)
    assert len(pages.asked) == 6


def test_a_model_that_will_not_stop_reading_is_stopped(gw):                 # noqa: F811
    """What is refused is not a page read, so those rounds count as any other."""
    pages, _, _, done = answer(gw, ["h.example"] * 14, context=None)
    assert len(pages.asked) == 6 and done["rounds"] == 14 == 6 + tool_loop.MAX_TOOL_ROUNDS
    assert gw.requests[-1]["tool_choice"] == "none"


def test_the_next_answer_starts_afresh(gw):                                 # noqa: F811
    answer(gw, ["h.example"] * 6)
    gw.requests.clear()
    pages, told, _, _ = answer(gw, ["h.example"])
    assert pages.asked == ["h.example"] and left(told) == [(5, 4)]


def test_only_page_reads_have_the_line(gw):                                 # noqa: F811
    gw.script = [tool_round("s", "safe-web__web_search", '{"query": "q"}'), answer_round("ok")]
    run(gw, gw.client(), toolset=Pages())
    assert "reads left" not in gw.requests[-1]["messages"][-1]["content"]


@pytest.mark.parametrize("context, limit", [(1_000_000, 12), (131_072, 6)])
def test_the_page_passes_the_window_on(gateway_env, mock, monkeypatch, context, limit):    # noqa: F811
    import rig_gateway
    seen = {}

    def fake(client, model, messages, **kw):
        seen.update(kw, system=messages[0]["content"])
        yield {"type": "content", "text": "hi"}
        yield {"type": "done", "machine": "", "steps": [], "content": "hi", "usage": None,
               "no_tool_support": False, "rounds": 0, "speed": None, "tool_choice_ignored": False}
    monkeypatch.setattr(tool_loop, "run_answer", fake)
    monkeypatch.setenv("AIUI_MCP_TOOLS", "aiui:shopping_search")    # nothing of the proxy's
    monkeypatch.setattr(rig_gateway, "context_window", lambda *a, **k: context)
    at = user_page(mock, gateway_env)
    at.chat_input[0].set_value("q").run()
    assert not at.exception, [e.value for e in at.exception]
    assert seen["context"] == context and f"up to {limit} pages" in seen["system"]
