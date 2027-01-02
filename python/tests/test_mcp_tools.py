"""Tests for mcp_tools.py — the allowlisted MCP client, against a mock proxy.

The proxy is `mcp_mock`: real MCP servers mounted the way mcp-proxy mounts
them, on 127.0.0.1 with an ephemeral port, recording every tool they serve —
so nothing real is reached and the tests can prove the negative (a denied or
unlisted tool never runs, not merely never offered).

Run:  .venv/bin/python -m pytest python/tests/test_mcp_tools.py -q
"""
from __future__ import annotations

import asyncio
import json
import os
import selectors
import sys
import threading
import time
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import mcp_tools                                     # noqa: E402
from mcp_mock import CALLS, served, start_proxy     # noqa: E402

DEFAULT_SPEC = ("safe-web:web_search,"
                "universal_fetch:fetch_search,"
                "sd-image-async:generate_image")


@pytest.fixture(scope="module")
def proxy():
    """One mock proxy for the module: (base URL, server names)."""
    p = start_proxy()
    yield p.url, p.names
    p.stop()


@pytest.fixture
def ts(proxy):
    """A toolset on the default list, with the call log emptied."""
    base, _ = proxy
    CALLS.clear()
    return mcp_tools.Toolset(url=base, spec=DEFAULT_SPEC)


# --- what Chat offers ----------------------------------------------------------------

def test_only_the_listed_tools_are_offered(ts):
    assert ts.names() == ["safe-web__web_search",
                          "universal_fetch__fetch_search",
                          "sd-image-async__generate_image",
                          "fetch_url"]            # Chat's own page reader


def test_the_default_list_names_safe_web_not_searxng():
    """Since Dec 21 the proxy serves safe-web's one `web_search` tool, not the
    searxng server it replaced: the default names the new one, and searxng is
    not in it."""
    assert mcp_tools.DEFAULT_TOOLS.startswith("safe-web:web_search,")
    assert "searxng" not in mcp_tools.DEFAULT_TOOLS
    old = os.environ.pop("AIUI_MCP_TOOLS", None)
    try:
        assert mcp_tools.parse_allowlist()[0] == ("safe-web", "web_search")
    finally:
        if old is not None:
            os.environ["AIUI_MCP_TOOLS"] = old


def test_a_tool_the_server_offers_but_the_list_lacks_is_never_sent(proxy):
    base, _ = proxy
    CALLS.clear()
    narrow = mcp_tools.Toolset(url=base, spec="catalog:list_ok")
    assert narrow.names() == ["catalog__list_ok", "fetch_url"]
    # and it does not run either, when the model reaches for it by name
    result, step = narrow.run("catalog__not_listed", "{}")
    assert mcp_tools.REFUSED in result and step["ok"] is False
    assert served() == []


def test_an_offered_tool_carries_its_real_schema(ts):
    schema = next(s for s in ts.schemas()
                  if s["function"]["name"] == "safe-web__web_search")
    assert schema["function"]["parameters"]["required"] == ["query"]


def test_a_description_does_not_send_the_model_to_a_denied_tool(ts):
    """The mock's web_search tells the model to follow up with `web_url_read`
    — a tool Chat refuses. The offered description names fetch_url instead, so
    the model is not sent to spend a round on a refusal."""
    schema = next(s for s in ts.schemas()
                  if s["function"]["name"] == "safe-web__web_search")
    desc = schema["function"]["description"]
    assert "web_url_read" not in desc and "fetch_url" in desc


# --- the hard deny --------------------------------------------------------------------

def test_the_hard_deny_beats_the_list(proxy, monkeypatch):
    """Names in AIUI_MCP_TOOLS are still refused when they are on the deny
    list: the environment cannot widen what Chat runs."""
    base, _ = proxy
    CALLS.clear()
    monkeypatch.setenv("AIUI_MCP_TOOLS",
                       DEFAULT_SPEC + ",ddg-search:search,searxng:web_url_read,"
                                      "universal_fetch:fetch_details")
    wide = mcp_tools.Toolset(url=base)
    assert wide.names() == ["safe-web__web_search",
                            "universal_fetch__fetch_search",
                            "sd-image-async__generate_image", "fetch_url"]
    for name in ("ddg-search__search", "searxng__web_url_read",
                 "universal_fetch__fetch_details"):
        result, step = wide.run(name, '{"query": "x", "url": "https://x"}')
        assert mcp_tools.REFUSED in result, name
        assert step["ok"] is False and step["kind"] == "refused"
    assert served() == []                          # none of them ran


def test_a_name_that_is_not_a_tool_at_all_is_refused(ts):
    result, step = ts.run("rm_rf", "{}")
    assert mcp_tools.REFUSED in result and step["ok"] is False


def test_denied_names_are_dropped_when_the_list_is_read():
    assert mcp_tools.parse_allowlist(
        "searxng:web_url_read,ddg-search:search,catalog:good") == [("catalog", "good")]
    assert mcp_tools.parse_allowlist() == [("safe-web", "web_search"),
                                           ("aiui", "web_search_serper"),
                                           ("aiui", "shopping_search"),
                                           ("universal_fetch", "fetch_search"),
                                           ("sd-image-async", "generate_image"),
                                           ("sd-image-hq", "generate_image"),
                                           *(("grocery", t) for t in ("deals", "price", "history", "status"))]
    # junk is skipped, a repeat does not double the tool
    assert mcp_tools.parse_allowlist("nonsense,,safe-web:web_search,") == \
        [("safe-web", "web_search")]


# --- running a tool ---------------------------------------------------------------------

def test_a_listed_tool_runs_and_the_model_gets_its_result(ts):
    result, step = ts.run("safe-web__web_search", '{"query": "montreal weather"}')
    assert json.loads(result)[0]["title"] == "M3.ca"
    assert step == {"kind": "search", "label": "Searched: montreal weather", "ok": True,
                    "found": ["m3.ca"]}
    assert served() == [("safe-web", "web_search")]


def test_the_step_shows_what_the_tool_was_asked_for(ts):
    _, step = ts.run("universal_fetch__fetch_search",
                     '{"site": "m3.ca", "query": "condo"}')
    assert step["kind"] == "listings" and step["label"] == "Listings: m3.ca"


def test_arguments_the_model_garbled_still_come_back_as_an_answer(ts):
    """Broken JSON is not a crash: it runs as an empty call, and whatever the
    server makes of that is a string the model can reply to."""
    result, step = ts.run("safe-web__web_search", "{not json")
    assert isinstance(result, str) and isinstance(step, dict)
    assert result.startswith("tool error")        # the server wants `query`
    assert step["ok"] is False and step["reason"] == "tool error"


def test_a_server_down_drops_only_its_own_tools(proxy):
    base, _ = proxy
    CALLS.clear()
    mixed = mcp_tools.Toolset(url=base, spec=DEFAULT_SPEC + ",nosuch:list_something")
    # the three real tools are still offered …
    assert "safe-web__web_search" in mixed.names()
    # … the dead one is not, and calling it says so instead of raising
    assert "nosuch__list_something" not in mixed.names()
    result, step = mixed.run("nosuch__list_something", "{}")
    assert result == mcp_tools.UNAVAILABLE
    assert step["ok"] is False and step["reason"]
    assert served() == []


def test_a_timeout_is_a_tool_error_the_model_can_answer_with(proxy):
    base, _ = proxy
    CALLS.clear()
    quick = mcp_tools.Toolset(url=base, spec="slowpoke:sleepy", call_timeout=1.0)
    started = time.monotonic()
    result, step = quick.run("slowpoke__sleepy", '{"seconds": 5}')
    assert time.monotonic() - started < 4          # abandoned at the timeout, not at 5 s
    assert result == mcp_tools.UNAVAILABLE
    assert step["ok"] is False and step["reason"] == "timeout"


def test_a_result_is_truncated_to_what_the_model_can_use(proxy):
    base, _ = proxy
    CALLS.clear()
    wide = mcp_tools.Toolset(url=base, spec="big:wall")
    result, step = wide.run("big__wall", "{}")
    assert len(result) <= mcp_tools.MAX_RESULT_CHARS + 32
    assert result.endswith("[truncated]")
    assert served() == [("big", "wall")]


def test_a_picture_comes_back_as_a_markdown_line_the_page_renders(ts):
    result, step = ts.run("sd-image-async__generate_image",
                          '{"prompt": "amur tiger in snow"}')
    assert step["kind"] == "image" and step["label"] == "Image: amur tiger in snow"
    assert step["image"] == "![amur tiger in snow](http://127.0.0.1:8092/generated/test-picture.png)"
    assert mcp_tools.render_images([step]) == [step["image"]]
    assert step["image"] in result


def test_a_tool_that_reports_an_error_says_so_to_the_model(ts):
    """The server's own failure reaches the model as text (and the step is
    marked not-ok) rather than raising inside the turn."""
    result, step = ts.run("universal_fetch__fetch_search", '{"query": "no site"}')
    assert result.startswith("tool error")        # `site` is required
    assert step["ok"] is False and step["reason"] == "tool error"


# --- fetch_url stays Chat's own --------------------------------------------------------------

def test_fetch_url_goes_through_the_address_guard(ts):
    """No proxy involved: a local address is refused before anything connects."""
    result, step = ts.run("fetch_url", '{"url": "http://127.0.0.1:8001/secret"}')
    assert "not a public address" in result
    assert step["kind"] == "fetch" and step["ok"] is False
    assert step["label"] == "Read: 127.0.0.1"


# --- the hub log --------------------------------------------------------------------------------

def test_the_log_carries_the_tool_name_and_never_what_was_asked(ts, capsys):
    ts.run("safe-web__web_search", '{"query": "secret query words"}')
    ts.run("universal_fetch__fetch_search", '{"site": "private.example", "query": "q"}')
    ts.run("fetch_url", '{"url": "http://10.0.0.5/hidden/path"}')
    ts.run("ddg-search__search", '{"query": "another secret"}')
    ts.run("nosuch__thing", "{}")
    log = capsys.readouterr().err
    assert "safe-web__web_search" in log                 # the name is there …
    for leak in ("secret query words", "private.example", "another secret",
                 "/hidden/path"):
        assert leak not in log, leak
    # the host of a page that could not be read is, to see which sites fail
    assert "fetch_url failed host=10.0.0.5 reason=blocked: not a public address" in log
    # … and so is what went wrong, and nothing else
    assert "refused" in log


def test_a_timeout_is_logged_as_a_class_not_as_the_arguments(proxy, capsys):
    base, _ = proxy
    CALLS.clear()
    quick = mcp_tools.Toolset(url=base, spec="slowpoke:sleepy", call_timeout=1.0)
    quick.run("slowpoke__sleepy", '{"seconds": 5, "note": "keep me out"}')
    log = capsys.readouterr().err
    assert "slowpoke__sleepy timeout" in log     # the name and the class …
    assert "keep me out" not in log              # … and nothing that was asked

# --- tailnet pictures ---------------------------------------------------------------------------

TAILNET_LINE = "![amur tiger](http://100.64.0.10:8092/generated/tiger.png)"
LOCAL_LINE = "![amur tiger](http://127.0.0.1:8092/generated/tiger.png)"


def test_tailnet_addresses_are_recognised():
    assert mcp_tools.is_tailnet_url("http://100.64.0.10:8092/generated/tiger.png")
    assert mcp_tools.is_tailnet_url("http://100.64.0.5/x.png")        # CGNAT range edge
    assert mcp_tools.is_tailnet_url("https://my-host.ts.net/x.png")
    assert not mcp_tools.is_tailnet_url("http://127.0.0.1:8092/x.png")
    assert not mcp_tools.is_tailnet_url("http://10.0.0.5/x.png")      # plain LAN, left alone
    assert not mcp_tools.is_tailnet_url("http://8.8.8.8/x.png")
    assert not mcp_tools.is_tailnet_url("")


def test_a_tailnet_picture_renders_as_a_note_with_the_link():
    out = mcp_tools.visible_image(TAILNET_LINE)
    assert mcp_tools.TAILNET_NOTE in out
    assert "![amur tiger]" not in out                 # no <img> that would spin forever
    assert out.count("http://100.64.0.10:8092/generated/tiger.png") == 2   # text + href


def test_a_reachable_picture_renders_unchanged():
    assert mcp_tools.visible_image(LOCAL_LINE) == LOCAL_LINE


def test_render_images_applies_the_note_per_step():
    steps = [{"kind": "image", "image": TAILNET_LINE},
             {"kind": "image", "image": LOCAL_LINE},
             {"kind": "search", "label": "ignored"}]
    rendered = mcp_tools.render_images(steps)
    assert len(rendered) == 2
    assert mcp_tools.TAILNET_NOTE in rendered[0]
    assert rendered[1] == LOCAL_LINE


def test_image_markdown_still_returns_the_original_line():
    """The stored step keeps the markdown; the note is a render-time decision,
    so a saved session renders the same way after a reload."""
    text = f"here it is:\n\n{TAILNET_LINE}\n\nenjoy"
    assert mcp_tools.image_markdown(text) == TAILNET_LINE


# --- how long each tool may take -----------------------------------------------------------------

class _JumpingSelector(selectors.DefaultSelector):
    """Never waits: the time the loop would have slept is added to its clock."""
    skipped = 0.0

    def select(self, timeout=None):
        events = super().select(0)
        if not events and timeout:
            self.skipped += timeout
        return events


class _JumpingLoop(asyncio.SelectorEventLoop):
    def __init__(self):
        self._jump = _JumpingSelector()
        super().__init__(self._jump)

    def time(self):
        return super().time() + self._jump.skipped


@pytest.fixture
def slow_tool(monkeypatch):
    """`slow_tool("server:tool", seconds)` calls a fake tool that takes that
    long, by the clock the timeouts are measured with, and not in real time."""
    monkeypatch.setattr(asyncio.events, "new_event_loop", _JumpingLoop)

    def call(name, seconds):
        async def call_tool(tool, args):
            await asyncio.sleep(seconds)
            return SimpleNamespace(content=[SimpleNamespace(text="the result")], isError=False)

        async def list_tools():
            return SimpleNamespace(tools=[SimpleNamespace(
                name=name.split(":")[1], description="", inputSchema={})])

        @asynccontextmanager
        async def session(*a, **k):
            yield SimpleNamespace(call_tool=call_tool, list_tools=list_tools)
        monkeypatch.setattr(mcp_tools, "_session", session)
        return mcp_tools.Toolset(url="http://mock", spec=name).run(name.replace(":", "__"), "{}")
    return call


@pytest.mark.parametrize("name, seconds", [
    ("universal_fetch:fetch_search", 35), ("sd-image-hq:generate_image", 300),
    ("sd-image-hq:generate_image", 890), ("sd-image-async:generate_image", 230),
    ("another-image:generate_image", 230), ("safe-web:web_search", 29)])
def test_a_tool_slow_by_design_returns(slow_tool, name, seconds):
    result, step = slow_tool(name, seconds)
    assert result == "the result" and step["ok"] is True


@pytest.mark.parametrize("name, seconds", [
    ("safe-web:web_search", 31), ("other:fetch_search", 31),
    ("universal_fetch:fetch_search", 76), ("sd-image-async:generate_image", 241),
    ("sd-image-hq:generate_image", 901)])
def test_every_tool_still_has_a_limit(slow_tool, name, seconds):
    result, step = slow_tool(name, seconds)
    assert result == mcp_tools.UNAVAILABLE
    assert step["ok"] is False and step["reason"] == "timeout"


def test_a_stopped_hq_server_says_so_at_once(proxy):
    base, _ = proxy
    hq = mcp_tools.Toolset(url=base, spec="sd-image-hq:generate_image")
    started = time.monotonic()
    result, step = hq.run("sd-image-hq__generate_image", '{"prompt": "a tiger"}')
    assert time.monotonic() - started < 5
    assert "HQ image server is stopped" in result
    assert step["ok"] is False and "DeepSeek" in step["reason"]
    assert step["image"] == ""


def test_only_the_hq_picture_announces_its_wait(proxy):
    base, _ = proxy
    ts = mcp_tools.Toolset(url=base, spec=DEFAULT_SPEC + ",sd-image-hq:generate_image")
    said = {n: ts.busy_label(n) for n in ts.names()}
    assert said.pop("sd-image-hq__generate_image") == "Generating (HQ, up to 15 min)…"
    assert set(said.values()) == {None}


# --- an HTTP error from the proxy, in the log -----------------------------------------------------

@pytest.fixture
def refusing():
    """A proxy that answers every POST with `.status` and `.body(request)`."""
    state = SimpleNamespace(status=421, body=lambda request: "Invalid Host header")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            request = self.rfile.read(int(self.headers["Content-Length"])).decode()
            raw = state.body(request).encode()
            self.send_response(state.status)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state.url = f"http://127.0.0.1:{server.server_address[1]}"
    yield state
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("status", [421, 404, 500])
def test_the_log_says_what_the_proxy_answered(refusing, capsys, status):
    """Dec 25: "HTTPStatusError" alone hid a 421 Invalid Host header."""
    refusing.status = status
    ts = mcp_tools.Toolset(url=refusing.url, spec="safe-web:web_search")
    assert ts.names() == ["fetch_url"]
    log = capsys.readouterr().err
    assert log.startswith("[aiui-mcp] safe-web__web_search ")
    assert log.rstrip().endswith(f" {status} Invalid Host header")


def test_a_failing_call_is_logged_without_what_was_asked(refusing, proxy, capsys):
    base, _ = proxy
    ts = mcp_tools.Toolset(url=base, spec="safe-web:web_search")
    ts.schemas()
    ts.url = refusing.url                     # it goes wrong between list and call
    refusing.body = lambda request: "Bad thing\n in montreal condos, token=abc123 " + "xx " * 200
    result, step = ts.run("safe-web__web_search", '{"query": "Montreal condos"}')
    assert result == mcp_tools.UNAVAILABLE and step["reason"] == "HTTPStatusError"
    line = capsys.readouterr().err.splitlines()[-1]
    assert " 421 Bad thing in […] […], […] xx xx" in line
    assert len(line) < 300
    for leak in ("montreal", "condos", "abc123"):
        assert leak not in line.lower()


def test_a_logged_body_carries_no_secret_and_no_argument():
    body = ('{"error": "bad", "api_key": "sk-1234567", "Authorization": "Bearer abc.def", '
            '"at": "http://10.0.0.5/x?q=1", "input": "Café au lait", "n": 90210}')
    out = mcp_tools.loggable_body(body, {"q": "café", "deep": {"list": ["LAIT", 90210]}})
    for leak in ("1234567", "abc.def", "10.0.0.5", "Café", "lait", "90210"):
        assert leak not in out
    assert '"error": "bad"' in out
    assert "f0" not in mcp_tools.loggable_body("left " + "f0" * 20)      # an opaque string
    assert len(mcp_tools.loggable_body("yes " * 99)) == 200


# --- a server that was down when the list was read ------------------------------------------------

@pytest.fixture
def listing(monkeypatch):
    """`list_tools` with servers that can be taken down, and a clock to move."""
    state = SimpleNamespace(down={"universal_fetch", "safe-web"}, asked=[], now=1000.0)
    tools = {"safe-web": "web_search", "universal_fetch": "fetch_search",
             "sd-image-async": "generate_image"}

    def list_tools(url, server, timeout):
        state.asked.append(server)
        if server in state.down:
            raise ConnectionError("restarting")
        return [{"name": tools[server], "description": "", "inputSchema": {}}]
    monkeypatch.setattr(mcp_tools, "list_tools", list_tools)
    monkeypatch.setattr(mcp_tools, "time", SimpleNamespace(monotonic=lambda: state.now))
    return state


def test_a_server_that_failed_to_list_is_asked_again_after_a_minute(listing):
    ts = mcp_tools.Toolset(url="http://mock", spec=DEFAULT_SPEC)
    assert ts.names() == ["sd-image-async__generate_image", "fetch_url"]
    listing.asked.clear()
    listing.down.clear()                      # the proxy is back …
    listing.now += 59
    assert len(ts.names()) == 2 and listing.asked == []       # … not asked yet
    listing.now += 1
    assert ts.names() == ["safe-web__web_search", "universal_fetch__fetch_search",
                          "sd-image-async__generate_image", "fetch_url"]
    assert listing.asked == ["safe-web", "universal_fetch"]   # only those that failed
    listing.now += 3600
    ts.names()
    assert len(listing.asked) == 2            # all answered: never asked again


def test_a_server_still_down_is_asked_once_a_minute_not_per_message(listing):
    ts = mcp_tools.Toolset(url="http://mock", spec="safe-web:web_search")
    for _ in range(12):                       # a message every 10 s for two minutes
        assert ts.names() == ["fetch_url"]
        listing.now += 10
    assert listing.asked == ["safe-web"] * 2


def test_a_proxy_restart_gives_the_session_its_tools_back(proxy, monkeypatch):
    """Over real HTTP: nothing listens at first, then the proxy does."""
    base, _ = proxy
    CALLS.clear()
    ts = mcp_tools.Toolset(url="http://127.0.0.1:9", spec="safe-web:web_search")
    assert ts.names() == ["fetch_url"]
    ts.url = base
    _, step = ts.run("safe-web__web_search", '{"query": "x"}')
    assert step["ok"] is False                # within the minute: still unavailable
    monkeypatch.setattr(mcp_tools, "time",
                        SimpleNamespace(monotonic=lambda: time.monotonic() + 61))
    _, step = ts.run("safe-web__web_search", '{"query": "x"}')
    assert step["ok"] is True and served() == [("safe-web", "web_search")]


def test_without_a_proxy_only_chats_own_tools_are_offered(monkeypatch):
    """AIUI_MCP_URL unset: no address is guessed, and nobody is asked."""
    def never(*a, **k):
        raise AssertionError("asked a proxy")
    monkeypatch.setattr(mcp_tools, "list_tools", never)
    for name in (mcp_tools.ENV_URL, mcp_tools.ENV_TOOLS):
        monkeypatch.delenv(name, raising=False)
    ts = mcp_tools.Toolset()
    assert ts.names() == ["web_search_serper", "shopping_search", "fetch_url"]
    text, step = ts.execute("safe-web__web_search", '{"query": "x"}')
    assert text == mcp_tools.UNAVAILABLE and step["reason"] == "not offered"
