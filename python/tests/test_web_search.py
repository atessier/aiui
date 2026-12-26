"""web_search_serper: Chat's web search when the MCP proxy has none. serper.dev, the gateway
and the proxy are fakes; live_guard.py fails a test that would reach the real ones.

    .venv/bin/python -m pytest python/tests/test_web_search.py -q
"""
import json
from types import SimpleNamespace

import pytest
import requests
from test_search_off import CFG, UNREADABLE, key                         # noqa: F401
from test_owner import secrets                                           # noqa: F401
from test_tool_loop import answer_round, gw, run, tool_round             # noqa: F401
from test_user_picker import Handler, gateway_env, mock, user_page       # noqa: F401

import mcp_tools
import tool_loop
import web_search

KEY = "made-up-serper-key"
SPEC = "safe-web:web_search,aiui:web_search_serper"
FOUND = {"organic": [
    {"title": "A fox", "snippet": "red", "link": "https://a.example/fox", "position": 1},
    {"title": "Odd", "snippet": "x", "link": "javascript:alert(1)"},
    {"title": "B", "link": "https://b.example"}, {"snippet": "no title"}, "not a result"]}
OURS, THEIRS = "web_search_serper", "safe-web__web_search"


@pytest.fixture
def serper(monkeypatch):
    fake = SimpleNamespace(asked=[], reply=(200, FOUND))

    def post(key, body):                                                 # noqa: F811
        fake.asked.append((key, body))
        if isinstance(fake.reply, Exception):
            raise fake.reply
        return SimpleNamespace(status_code=fake.reply[0], json=lambda: fake.reply[1])
    monkeypatch.setattr(web_search, "_post", post)
    return fake


@pytest.fixture
def proxy(monkeypatch):
    """The MCP proxy: `.up`, or down for the list and for the calls."""
    fake = SimpleNamespace(up=True, asked=0)

    def listed(url, server, timeout):
        fake.asked += 1
        if not fake.up:
            raise ConnectionError
        return [{"name": "web_search", "description": "", "inputSchema": {}}]

    def called(*a):
        if not fake.up:
            raise ConnectionError
        return SimpleNamespace(content=[SimpleNamespace(text="theirs")], isError=False)
    monkeypatch.setattr(mcp_tools, "list_tools", listed)
    monkeypatch.setattr(mcp_tools, "call_tool", called)
    return fake


def toolset(spec=SPEC, url="http://fake.invalid", count=lambda: True):
    return mcp_tools.Toolset(url=url, spec=spec, serper_key=lambda: (KEY, None), count=count)


def test_the_results(serper, capsys):
    text, step = toolset("aiui:web_search_serper").run(OURS, '{"query": "SECRET fox"}')
    assert json.loads(text) == [
        {"title": "A fox", "snippet": "red", "link": "https://a.example/fox"},
        {"title": "Odd", "snippet": "x", "link": ""},
        {"title": "B", "snippet": "", "link": "https://b.example"}]
    assert serper.asked == [(KEY, {"q": "SECRET fox", "num": 8})]
    assert step == {"kind": "search", "label": "Searched: SECRET fox", "ok": True,
                    "found": ["a.example", "b.example"]}
    assert capsys.readouterr().err == "[aiui-mcp] web_search_serper ok\n"


def test_a_quick_answer_comes_first_and_nothing_found_is_said(serper):
    serper.reply = (200, {"answerBox": {"title": "Fox", "answer": "red",
                                        "link": "https://q.example"}, **FOUND})
    found = web_search.search(KEY, "x")
    assert found[0] == {"title": "Fox", "snippet": "red", "link": "https://q.example"}
    serper.reply = (200, {"organic": None, "answerBox": []})
    assert web_search.as_text(web_search.search(KEY, "x")) == "No results were found."


def test_the_request(monkeypatch):
    seen = {}
    monkeypatch.setattr(requests, "post", lambda url, **kw: seen.update(kw, url=url))
    web_search._post(KEY, {"q": "x"})
    assert seen == {"url": "https://google.serper.dev/search", "headers": {"X-API-KEY": KEY},
                    "json": {"q": "x"}, "timeout": 15, "allow_redirects": False}


@pytest.mark.parametrize("reply, why", [
    ((403, {"message": KEY}), "403"), (requests.Timeout(KEY), "timeout"),
    (requests.ConnectionError(KEY), "connection failed"), ((200, []), "unreadable answer")])
def test_a_failure_is_marked_for_the_page_and_says_why(serper, reply, why):
    serper.reply = reply
    text, step = toolset("aiui:web_search_serper").run(OURS, '{"query": "x"}')
    assert text == f"tool unavailable: {why}" and KEY not in repr(step)
    assert (step["ok"], step["reason"], step["off"]) == (False, why, "Web search")


def test_it_is_offered_only_while_the_proxy_has_no_web_search(serper, proxy):
    ts = toolset()
    assert ts.names() == [THEIRS, "fetch_url"]
    assert ts.run(OURS, '{"query": "x"}')[0] == mcp_tools.REFUSED and not serper.asked
    proxy.up = False                                # it goes away in the middle of a chat
    assert ts.run(THEIRS, '{"query": "x"}')[1]["off"] == "Web search"
    assert ts.names() == [OURS, "fetch_url"]        # the next answer has the other one
    assert ts.run(OURS, '{"query": "x"}')[1]["ok"] and len(serper.asked) == 1
    proxy.up, ts._retry_at = True, 0                # and it comes back
    assert ts.names() == [THEIRS, "fetch_url"]


def test_it_needs_the_list_and_no_proxy_at_all_is_fine(serper, proxy, monkeypatch):
    assert toolset(url="").names() == [OURS, "fetch_url"] and not proxy.asked
    without = toolset("safe-web:web_search", url="")
    assert without.names() == ["fetch_url"]
    assert without.run(OURS, '{"query": "x"}')[0] == mcp_tools.REFUSED and not serper.asked
    assert ("aiui", OURS) in mcp_tools.parse_allowlist(mcp_tools.DEFAULT_TOOLS)


def test_it_is_counted_before_it_is_made(serper):
    step = toolset(url="", count=lambda: False).run(OURS, '{"query": "x"}')[1]
    assert step["reason"] == "usage could not be counted" and not serper.asked


def test_the_fourth_call_of_an_answer_is_refused(gw, serper):            # noqa: F811
    ts = toolset(url="")
    for _ in range(2):                              # the next answer has three of its own
        gw.requests.clear()
        serper.asked.clear()
        gw.script = [tool_round(f"s{n}", OURS, '{"query": "x"}')
                     for n in range(4)] + [answer_round("done")]
        _, _, content, steps = run(gw, gw.client(), toolset=ts)
        assert content == "done" and len(serper.asked) == 3
        assert gw.requests[-1]["messages"][-1]["content"] == \
            "web search limit reached, answer with what you have"
        assert steps[-1] == {"kind": "search", "label": "Web search", "ok": False,
                             "reason": "web search limit reached"}


def test_chat_shows_snippet_chips_or_why_there_is_no_search(
        gateway_env, mock, key, serper, gw, monkeypatch):                # noqa: F811
    monkeypatch.setenv("AIUI_MCP_TOOLS", SPEC)
    monkeypatch.delenv("AIUI_MCP_URL", raising=False)
    real = tool_loop.run_answer
    monkeypatch.setattr(tool_loop, "run_answer",
                        lambda client, *a, **kw: real(gw.client(), *a, **kw))

    def ask():
        gw.requests.clear()
        gw.script = [tool_round("s", OURS, '{"query": "fox"}'), answer_round("done")]
        at.chat_input[0].set_value("what colour is a fox?").run()
        assert not at.exception, [e.value for e in at.exception]
        return ([w.value for w in at.warning], gw.requests[-1]["messages"][-1]["content"],
                " ".join(h.proto.body for h in at.get("html")))
    at = user_page(mock, gateway_env)
    line = f"Web search unavailable: {UNREADABLE}"
    shown, told, page = ask()
    assert shown == [line] and UNREADABLE in told and not serper.asked and "snippet" not in page
    key.value = KEY
    shown, told, page = ask()
    assert shown == [line] and [k for k, _ in serper.asked] == [KEY]     # the first answer's
    assert told.startswith(tool_loop.FOUND_NOTE) and "A fox" in told
    assert "a.example · snippet" in page and "b.example · snippet" in page
