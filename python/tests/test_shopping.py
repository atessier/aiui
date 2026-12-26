"""shopping_search: serper.dev is a fake; live_guard.py fails a test that
would reach the real one.

    .venv/bin/python -m pytest python/tests/test_shopping.py -q
"""
import json
from types import SimpleNamespace

import pytest
import requests
from test_tool_loop import answer_round, gw, run, tool_round               # noqa: F401
from test_user_picker import Handler, gateway_env, mock, user_page        # noqa: F401

import mcp_tools
import rig_gateway
import session_store
import shopping
import tool_loop

KEY = "made-up-serper-key"
SPEC = "aiui:shopping_search"
ITEMS = [
    {"title": "RTX 4060 Ti", "source": "Shop A", "link": "https://a.example/p?id=1",
     "price": "$649.99", "position": 1, "imageUrl": "https://img.example/x.png",
     "rating": 4.6, "ratingCount": 120, "productId": "77", "delivery": "Free delivery"},
    {"title": "RTX 4060 Ti OC", "source": "Shop B", "link": "https://b.example/p",
     "price": "US$499.00"},
    {"title": "No price", "source": "Shop C", "link": "javascript:alert(1)"},
    {"source": "no title"}, "not an item"]


@pytest.fixture
def serper(monkeypatch):
    """What it is asked, and what it answers: `.reply` is a (status, body) or an error."""
    fake = SimpleNamespace(asked=[], reply=(200, {"shopping": ITEMS}))

    def post(key, body):
        fake.asked.append((key, body))
        if isinstance(fake.reply, Exception):
            raise fake.reply
        status, said = fake.reply

        def parsed():
            if isinstance(said, str):
                raise ValueError
            return said
        return SimpleNamespace(status_code=status, json=parsed)
    monkeypatch.setattr(shopping, "_post", post)
    return fake


def toolset(spec=SPEC, key=KEY):
    return mcp_tools.Toolset(url="http://fake.invalid", spec=spec, serper_key=lambda: (key, None))


def test_the_offers(serper, capsys):
    text, step = toolset().run("shopping_search", '{"query": "SECRET 4060"}')
    assert json.loads(text) == [
        {"title": "RTX 4060 Ti", "price": 649.99, "currency": "CAD", "seller": "Shop A",
         "link": "https://a.example/p?id=1", "rating": 4.6, "delivery": "Free delivery"},
        {"title": "RTX 4060 Ti OC", "price": 499.0, "currency": "USD", "seller": "Shop B",
         "link": "https://b.example/p"},
        {"title": "No price", "price": None, "currency": "", "seller": "Shop C", "link": ""}]
    assert serper.asked == [(KEY, {"q": "SECRET 4060", "gl": "ca", "num": 10})]
    # the shops are sources that were not opened, as those of a web search
    assert step == {"kind": "search", "label": "Shopping: SECRET 4060", "ok": True,
                    "found": ["a.example", "b.example"]}
    log = capsys.readouterr().err
    assert log == "[aiui-mcp] shopping_search ok\n"


@pytest.mark.parametrize("text, country, price", [
    ("$1,299.00", "ca", (1299.0, "CAD")), ("$1,299.00", "us", (1299.0, "USD")),
    ("$20", "xx", (20.0, "")), ("1 299,00 $", "ca", (1299.0, "CAD")),
    ("1\u00a0299,00\u00a0$", "ca", (1299.0, "CAD")), ("1.299,00 €", "de", (1299.0, "EUR")),
    ("£5.5", "gb", (5.5, "GBP")), ("US$20", "ca", (20.0, "USD")), ("CA$ 20", "us", (20.0, "CAD")),
    ("CAD 20.00", "us", (20.0, "CAD")), ("$20 CAD", "us", (20.0, "CAD")),
    ("$1,299", "us", (1299.0, "USD")), ("1,234,567", "us", (1234567.0, "")),
    ("$20/mo", "us", ("$20/mo", "")), ("$5 to $9", "us", ("$5 to $9", "")),
    ("$20 + $5 shipping", "us", ("$20 + $5 shipping", "")),
    ("Free", "us", ("Free", "")), ("", "us", (None, "")), (None, "us", (None, "")),
    (19.5, "us", (19.5, ""))])
def test_a_price(text, country, price):
    assert shopping.price_of(text, country) == price


@pytest.mark.parametrize("reply, why", [
    ((403, {"message": KEY}), "403"), ((429, {}), "429"), ((302, {}), "302"),
    (requests.Timeout(KEY), "timeout"), (requests.ConnectionError(KEY), "connection failed"),
    ((200, "not json"), "unreadable answer"), ((200, ["a list"]), "unreadable answer")])
def test_a_failure_says_why_and_nothing_else(serper, capsys, reply, why):
    serper.reply = reply
    text, step = toolset().run("shopping_search", '{"query": "SECRET"}')
    assert text == f"tool unavailable: {why}" and (step["ok"], step["reason"]) == (False, why)
    log = capsys.readouterr().err
    assert log == f"[aiui-mcp] shopping_search {why}\n" and KEY not in repr(step) + text


def test_nothing_found_and_nothing_asked(serper):
    serper.reply = (200, {})
    text, step = toolset().run("shopping_search", '{"query": "x", "country": "France"}')
    assert text == "No offers were found." and step["ok"] and "found" not in step
    assert serper.asked[0][1]["gl"] == "ca"                 # not a code: the default
    serper.asked.clear()
    for args in ("{}", "garbled", '{"query": " "}'):
        assert toolset().run("shopping_search", args)[1]["reason"] == "no query"
    assert not serper.asked


def test_it_needs_the_list_to_be_offered_and_a_key_to_run(serper):
    assert toolset().names() == ["shopping_search", "fetch_url"]
    assert toolset(key="").names() == ["shopping_search", "fetch_url"]
    assert toolset(key="").run("shopping_search", '{"query": "x"}')[1]["reason"] == "no key"
    off = toolset(spec="")
    assert off.names() == ["fetch_url"]
    assert off.run("shopping_search", '{"query": "x"}')[0] == mcp_tools.REFUSED
    assert not serper.asked
    assert ("aiui", "shopping_search") in mcp_tools.parse_allowlist(mcp_tools.DEFAULT_TOOLS)


def test_the_request(monkeypatch):
    seen = {}
    monkeypatch.setattr(requests, "post", lambda url, **kw: seen.update(kw, url=url))
    shopping._post(KEY, {"q": "x"})
    assert seen == {"url": "https://google.serper.dev/shopping", "headers": {"X-API-KEY": KEY},
                    "json": {"q": "x"}, "timeout": 15, "allow_redirects": False}


def test_an_answer_with_it(gw, serper):                                    # noqa: F811
    gw.script = [tool_round("s", "shopping_search", '{"query": "4060"}'), answer_round("$649.99")]
    _, _, _, steps = run(gw, gw.client(), toolset=toolset())
    told = gw.requests[-1]["messages"][-1]["content"]
    assert told.startswith(tool_loop.FOUND_NOTE) and "649.99" in told and "reads left" not in told
    assert mcp_tools.sources(steps) == ([], ["a.example", "b.example"])


@pytest.mark.parametrize("spec", [SPEC, "aiui:nothing"])
def test_the_page_tells_the_model_to_use_it_first_only_if_it_has_it(
        gateway_env, mock, monkeypatch, serper, spec):                       # noqa: F811
    seen = {}

    def fake(client, model, messages, toolset=None, **kw):
        seen.update(system=messages[0]["content"], tools=toolset.names())
        yield {"type": "content", "text": "hi"}
        yield {"type": "done", "machine": "", "steps": [], "content": "hi", "usage": None,
               "no_tool_support": False, "rounds": 0, "speed": None, "tool_choice_ignored": False}
    monkeypatch.setattr(tool_loop, "run_answer", fake)
    monkeypatch.setenv("AIUI_MCP_TOOLS", spec)
    at = user_page(mock, gateway_env)
    at.chat_input[0].set_value("what does a 4060 cost?").run()
    assert not at.exception, [e.value for e in at.exception]
    assert ("shopping_search" in seen["tools"]) is (spec == SPEC)
    assert (shopping.FIRST in seen["system"]) is (spec == SPEC)


def test_the_third_call_of_an_answer_is_refused(gw, serper):               # noqa: F811
    serper.reply = (500, {})                # a call that failed was still a call
    ts = toolset()
    for _ in range(2):                      # and the next answer has two of its own
        gw.requests.clear()
        serper.asked.clear()
        gw.script = [tool_round(f"s{n}", "shopping_search", '{"query": "x"}')
                     for n in range(3)] + [answer_round("done")]
        _, _, content, steps = run(gw, gw.client(), toolset=ts)
        assert content == "done" and len(serper.asked) == 2
        assert gw.requests[-1]["messages"][-1]["content"] == \
            "shopping limit reached, answer with what you have"
        assert steps[-1] == {"kind": "search", "label": "Shopping", "ok": False,
                             "reason": "shopping limit reached"}


def test_a_call_is_counted_before_it_is_made(serper):
    counted = []

    def shop(ok, args='{"query": "x"}'):
        return mcp_tools.Toolset(url="http://fake.invalid", spec=SPEC, serper_key=lambda: (KEY, None),
                                 count=lambda: counted.append(len(serper.asked)) or ok
                                 ).run("shopping_search", args)[1]
    assert shop(True)["ok"] and counted == [0] and len(serper.asked) == 1
    assert shop(False)["reason"] == "usage could not be counted" and len(serper.asked) == 1
    assert shop(True, "{}")["reason"] == "no query" and len(counted) == 2


def test_counting_is_one_gateway_request_in_the_persons_name(monkeypatch):
    asked = []

    def get(url, timeout, headers=None, proxies=None):
        asked.append((url, headers))
        return SimpleNamespace(status_code=status, json=dict)
    monkeypatch.setenv("AIUI_GATEWAY_URL", "http://fake.invalid")
    monkeypatch.setattr(rig_gateway, "signed_in_email", lambda: "a@b.example")
    monkeypatch.setattr(rig_gateway, "http_get", get)
    status = 200
    assert rig_gateway.count_request() and rig_gateway.count_request()      # never cached
    assert [(u, h["X-Rig-End-User"]) for u, h in asked] == \
        [("http://fake.invalid/catalog", "a@b.example")] * 2
    status = 503
    assert not rig_gateway.count_request()


def test_the_page_counts_its_shopping(gateway_env, mock, monkeypatch, serper):  # noqa: F811
    seen = []

    def fake(client, model, messages, toolset=None, **kw):
        before = len(Handler.seen)
        toolset.run("shopping_search", '{"query": "x"}')
        seen.extend(Handler.seen[before:])
        yield {"type": "done", "machine": "", "steps": [], "content": "hi", "usage": None,
               "no_tool_support": False, "rounds": 0, "speed": None, "tool_choice_ignored": False}
    monkeypatch.setattr(tool_loop, "run_answer", fake)
    monkeypatch.setattr(session_store, "get_serper_key", lambda cfg: (KEY, None))
    monkeypatch.setenv("AIUI_MCP_TOOLS", SPEC)
    at = user_page(mock, gateway_env)
    at.chat_input[0].set_value("what does a 4060 cost?").run()
    assert not at.exception, [e.value for e in at.exception]
    assert seen == [("GET", "/catalog")] and len(serper.asked) == 1
