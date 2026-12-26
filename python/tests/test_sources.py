"""What an answer may cite. The model is given the number of a page with the
page, the chip under the answer has the same one, and what was only in search results is
marked as that in both. The search, the page and the model are fakes.

    .venv/bin/python -m pytest python/tests/test_sources.py -q
"""
import json
import re
from types import SimpleNamespace

import pytest
from streamlit.testing.v1 import AppTest
from test_theme import html_of
from test_tool_loop import answer_round, gw, run, tool_round              # noqa: F401
from test_user_picker import gateway_env, mock, user_page                 # noqa: F401

import mcp_tools
import tool_loop
import web_tools

SEARCH = "safe-web__web_search"
OUTLETS = ["abcnews.example", "cnn.example", "bbc.example", "lemonde.example"]
RESULTS = [{"title": f"Story {i}", "url": f"https://{h}/story/{i}?q=SECRET", "snippet": "SECRET words",
            "engine": "x"} for i, h in enumerate(OUTLETS)]


@pytest.fixture
def toolset(monkeypatch):
    """The real one, over a search that gives four results, and pages that open or not."""
    pages = {OUTLETS[0]: "The page says 42.", "other.example": "The other page."}

    def fetch(url):
        host = url.split("/")[2]
        if host not in pages:
            raise web_tools.FetchRefused(f"{host} answered HTTP 403")
        return pages[host]
    monkeypatch.setattr(mcp_tools, "list_tools", lambda *a: [
        {"name": "web_search", "description": "", "inputSchema": {}}])
    # one text block for each result, as FastMCP sends a list
    monkeypatch.setattr(mcp_tools, "call_tool", lambda *a: SimpleNamespace(
        isError=False, content=[SimpleNamespace(text=json.dumps(r)) for r in RESULTS]))
    monkeypatch.setattr(web_tools, "fetch_url", fetch)
    return mcp_tools.Toolset(url="http://fake.invalid", spec="safe-web:web_search")


def fetch(n, host):
    return tool_round(f"f{n}", "fetch_url", json.dumps({"url": f"https://{host}/story"}))


def told(gw):                                                               # noqa: F811
    """The tool results the model had when it answered."""
    return [m["content"] for m in gw.requests[-1]["messages"] if m["role"] == "tool"]


def test_four_snippets_and_one_page_read(gw, toolset):                      # noqa: F811
    gw.script = [tool_round("s", SEARCH, '{"query": "news"}'), fetch(1, OUTLETS[0]),
                 answer_round("It is 42 [1].")]
    _, _, _, steps = run(gw, gw.client(), toolset=toolset)
    search, page = told(gw)
    assert search.startswith(tool_loop.FOUND_NOTE) and page.startswith(f"[1] {OUTLETS[0]}\nThe page says 42.\n")
    # the only number given is that of the page that was read
    assert re.findall(r"\[\d+\] \S+", search + page) == [f"[1] {OUTLETS[0]}"]
    assert mcp_tools.sources(steps) == ([OUTLETS[0]], OUTLETS[1:])
    # the hosts, and nothing else of the results, are what is stored
    assert "SECRET" not in repr(steps) and "story" not in repr(steps)


def test_no_page_read_leaves_nothing_to_cite(gw, toolset):                  # noqa: F811
    gw.script = [tool_round("s", SEARCH, '{"query": "news"}'), fetch(1, OUTLETS[1]),
                 fetch(2, OUTLETS[2]), answer_round("From search results, not opened: …")]
    _, _, _, steps = run(gw, gw.client(), toolset=toolset)
    assert not re.search(r"\[\d+\]", "".join(told(gw)))
    assert mcp_tools.sources(steps) == ([], OUTLETS)


def test_a_page_read_twice_keeps_its_number(gw, toolset):                   # noqa: F811
    hosts = ["other.example", "down.example", OUTLETS[0], "other.example"]
    gw.script = [*(fetch(n, h) for n, h in enumerate(hosts)), answer_round("ok")]
    _, _, _, steps = run(gw, gw.client(), toolset=toolset)
    assert [t.split("\n")[0] for t in told(gw)] == [
        "[1] other.example", "down.example answered HTTP 403", f"[2] {OUTLETS[0]}",
        "[1] other.example"]
    assert mcp_tools.sources(steps)[0] == ["other.example", OUTLETS[0]]


def test_the_rules_are_in_the_system_message():
    said = tool_loop.system_prompt("You are helpful.", True)
    for rule in ("Cite only those pages, by that number", "did not open for this answer",
                 "comes from search results and was not opened",
                 "If you opened no page, say that the answer rests on search results only"):
        assert rule in said, rule


def chips(at):
    return [c for h in html_of(at.main) for c in re.findall(r'<span class="(aiui-chip[^"]*)">(.*?)</span>', h)
            if "read" in c[1] or "snippet" in c[1]]


def test_the_chips_tell_read_from_snippet(gateway_env, mock):               # noqa: F811
    at = user_page(mock, gateway_env)
    at.session_state["chat_messages"] = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "It is 42 [1].", "steps": [
            {"kind": "search", "label": "Searched: news", "ok": True, "found": OUTLETS},
            {"kind": "fetch", "label": f"Read: {OUTLETS[0]}", "ok": True}]}]
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert chips(at) == [("aiui-chip", f"[1] {OUTLETS[0]} <b>read</b>")] + [
        ("aiui-chip aiui-found", f"{h} · snippet") for h in OUTLETS[1:]]


def test_many_snippets_are_counted_and_a_name_from_outside_is_escaped():
    at = AppTest.from_string("""
import theme
theme.source_chips([], ["<b>x</b>"] + [f"h{i}.example" for i in range(11)])
""").run()
    drawn, = html_of(at)
    assert drawn.count("aiui-found") == 9 and "+4 · snippet" in drawn
    assert "&lt;b&gt;x" in drawn and "[1]" not in drawn


def test_what_is_not_a_url_is_not_a_host():
    text = '{"url": "http://[bad"} {"url": "javascript:x"} {"url": ""} {"title": "https://t.example"}'
    assert mcp_tools.found_hosts(text) == [] == mcp_tools.found_hosts("")
