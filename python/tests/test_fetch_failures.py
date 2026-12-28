"""A page that could not be read is logged with its host and the reason, and
the reason is on the step's line. No network: the lookup, the connection and the proxy's
answers are fakes.

    .venv/bin/python -m pytest python/tests/test_fetch_failures.py -q
"""
import collections
import json
import re
import socket
import ssl
from types import SimpleNamespace

import pytest
from test_user_picker import gateway_env, mock, user_page                 # noqa: F401

import mcp_tools
import web_tools

HTML = {"Content-Type": "text/html"}
# host -> what its server does, and the reason that is to be said
PAGES = {
    "ok.example": ((200, HTML, b"<p>hello</p>"), None),
    "paywall.example": ((403, HTML, b""), "403"),
    "gone.example": ((404, HTML, b""), "404"),
    "busy.example": ((429, HTML, b""), "429"),
    "slow.example": (TimeoutError("SECRET"), "timeout"),
    "tls.example": (ssl.SSLCertVerificationError("SECRET"), "TLS error"),
    "closed.example": (ConnectionRefusedError("SECRET"), "connection refused"),
    "reset.example": (ConnectionResetError("SECRET"), "connection failed"),
    "big.example": ((200, {**HTML, "Content-Length": "9999999"}, b"x"), "too large"),
    "film.example": ((200, {"Content-Type": "video/mp4"}, b"x"), "not text"),
    "blank.example": ((200, HTML, b"<script>x</script>"), "no text"),
    "loop.example": ((302, {"Location": "/again"}, b""), "too many redirects"),
    "moved.example": ((302, {"Location": "http://paywall.example/x"}, b""), "403"),
    "inside.example": (None, "blocked: not a public address"),
    "nowhere.example": (None, "no such host"),
}
# as universal_fetch's server.py answers when it could not read a site
LISTINGS = {
    "kijiji": ({"ok": False, "url": "https://www.kijiji.example/q/SECRET", "attempts": [
        {"tier": "httpx", "status": 403, "chars": 9}, {"tier": "curl", "status": 403, "chars": 9},
        {"tier": "browser", "error": "TimeoutError: SECRET"}]}, "www.kijiji.example", "403"),
    "slow": ({"ok": False, "url": "https://slow-site.example/", "attempts": [
        {"tier": "browser", "error": "TimeoutError: SECRET"}]}, "slow-site.example", "timeout"),
    "guarded": ({"ok": False, "url": "https://guarded.example/", "attempts": [
        {"tier": "httpx", "error": "ValueError: blocked: SECRET"}]}, "guarded.example", "blocked"),
    "changed": ({"ok": False, "url": "https://changed.example/", "attempts": [
        {"tier": "browser", "status": 200, "ads_parsed": 0}]}, "changed.example",
        "no listings recognized"),
    "refused": ({"ok": False, "reason": "blocked by site", "url": "https://refused.example/",
        "attempts": [{"tier": "browser", "status": 200}]}, "refused.example", "blocked by site"),
    "members": ({"ok": False, "reason": "login needed", "url": "https://members.example/",
        "attempts": [{"tier": "browser", "status": 200}]}, "members.example", "login needed"),
    "chatty": ({"ok": False, "reason": "SECRET", "url": "https://chatty.example/",
        "attempts": [{"tier": "browser", "status": 200}]}, "chatty.example",
        "no listings recognized"),
    "often": ({"rate_limited": True, "retry_after_s": 60, "attempts": []}, "often",
              "rate limited"),
    "unknown": ({"error": "no profile for unknown"}, "-", "site not supported"),
}


@pytest.fixture
def toolset(monkeypatch):
    def resolve(host, port):
        if host == "nowhere.example":
            raise socket.gaierror("SECRET")
        return ["10.0.0.5" if host == "inside.example" else "93.184.216.34"]

    def connect(ip, host, *rest):
        does = PAGES[host][0]
        if isinstance(does, Exception):
            raise does
        return does
    monkeypatch.setattr(web_tools, "resolve_host", resolve)
    monkeypatch.setattr(web_tools, "_open_pinned", connect)
    monkeypatch.setattr(mcp_tools, "list_tools", lambda *a: [
        {"name": "fetch_search", "description": "", "inputSchema": {}}])
    monkeypatch.setattr(mcp_tools, "call_tool", lambda url, server, tool, args, t: SimpleNamespace(
        isError=False, content=[SimpleNamespace(text=json.dumps(LISTINGS[args["site"]][0]))]))
    return mcp_tools.Toolset(url="http://fake.invalid", spec="universal_fetch:fetch_search")


def read(toolset, url):
    return toolset.run("fetch_url", json.dumps({"url": url}))


def failures(log):
    return re.findall(r"(\S+) failed host=(\S+) reason=(.*)", log)


@pytest.mark.parametrize("host", PAGES)
def test_a_page(toolset, capsys, host):
    why = PAGES[host][1]
    _, step = read(toolset, f"https://{host}/SECRET?q=SECRET")
    log = capsys.readouterr().err
    assert (step["ok"], step.get("reason")) == (why is None, why)
    # after a redirect it is the page it led to that failed
    at = "paywall.example" if host == "moved.example" else host
    assert failures(log) == ([("fetch_url", at, why)] if why else [])
    assert "SECRET" not in log + repr(step)


@pytest.mark.parametrize("site", LISTINGS)
def test_a_site_that_gave_no_listings_is_not_a_success(toolset, capsys, site):
    _, host, why = LISTINGS[site]
    text, step = toolset.run("universal_fetch__fetch_search",
                             json.dumps({"site": site, "query": "SECRET"}))
    log = capsys.readouterr().err
    assert (step["ok"], step["reason"]) == (False, why) and "found" not in step
    assert failures(log) == [("universal_fetch__fetch_search", host, why)]
    assert "SECRET" not in log + repr(step)
    assert json.loads(text) == LISTINGS[site][0]            # the model has it all


def test_no_such_listing_is_an_answer(toolset, capsys, monkeypatch):
    monkeypatch.setitem(LISTINGS, "empty", ({"ok": True, "no_results": True, "count": 0, "ads": [],
                                             "url": "https://empty.example/q/SECRET"}, "", ""))
    text, step = toolset.run("universal_fetch__fetch_search", json.dumps({"site": "empty"}))
    assert step == {"kind": "listings", "label": "Listings: empty (0 results)", "ok": True}
    assert failures(capsys.readouterr().err) == [] and json.loads(text)["no_results"] is True


@pytest.mark.parametrize("url, host, why", [
    ("ftp://files.example/x", "files.example", "not http(s)"), ("", "-", "not http(s)"),
    ("http://a.example:99999/", "a.example", "not a valid URL"),
    ("http://[bad/", "-", "not a valid URL")])
def test_what_is_not_a_page_at_all(toolset, capsys, url, host, why):
    _, step = read(toolset, url)
    assert step["reason"] == why
    assert failures(capsys.readouterr().err) == [("fetch_url", host, why)]


def test_a_host_cannot_write_a_line_of_its_own(capsys):
    mcp_tools.log_failed_fetch("fetch_url", "a.example\n[aiui-mcp] ok " + "x" * 500, "403")
    log = capsys.readouterr().err
    assert log.count("\n") == 1 and len(log) < 200


def test_the_log_line_names_nobody(toolset, capsys, monkeypatch):
    """The tool, the host and the reason are the whole line; an address the model put
    where a site or a URL goes is not in it, in any form."""
    monkeypatch.setitem(LISTINGS, "bob@mail.example", LISTINGS["unknown"])
    monkeypatch.setitem(LISTINGS, "bob@slow.example", LISTINGS["often"])
    for site in ("bob@mail.example", "bob@slow.example"):
        toolset.run("universal_fetch__fetch_search", json.dumps({"site": site}))

    def down(*args):
        raise TimeoutError
    monkeypatch.setattr(mcp_tools, "call_tool", down)
    toolset.run("universal_fetch__fetch_search", json.dumps({"site": "bob@mail.example"}))
    read(toolset, "https://bob:pw@paywall.example/")
    lines = [x for x in capsys.readouterr().err.splitlines() if " failed " in x]
    listings = "[aiui-mcp] universal_fetch__fetch_search failed host=- reason="
    assert lines == [f"{listings}site not supported", f"{listings}rate limited",
                     f"{listings}timeout",
                     "[aiui-mcp] fetch_url failed host=paywall.example reason=403"]


def test_the_reason_is_on_the_line_for_everybody(gateway_env, mock):         # noqa: F811
    at = user_page(mock, gateway_env)
    at.session_state["chat_messages"] = [
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "a", "steps": [
            {"kind": "fetch", "label": "Read: paywall.example", "ok": False, "reason": "403"},
            {"kind": "listings", "label": "Listings: kijiji", "ok": False, "reason": "timeout"},
            {"kind": "search", "label": "Searched: x", "ok": False, "reason": "ConnectError"}]}]
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    lines = [c.value for c in at.main.caption]
    assert "Read: paywall.example — unavailable: 403" in lines
    assert "Listings: kijiji — unavailable: timeout" in lines
    assert "Searched: x — unavailable" in lines             # the rig's own affairs: admins only


def test_the_count_per_host(toolset, capsys):
    """One table: every page and site above once (SHOW_COUNTS=1 prints it)."""
    for host in PAGES:
        read(toolset, f"https://{host}/")
    for site in LISTINGS:
        toolset.run("universal_fetch__fetch_search", json.dumps({"site": site}))
    count = collections.Counter((h, why) for _, h, why in failures(capsys.readouterr().err))
    assert sum(count.values()) == len(PAGES) - 1 + len(LISTINGS)
    assert count["paywall.example", "403"] == 2             # its own, and the redirect to it
    with capsys.disabled():
        import os
        if os.environ.get("SHOW_COUNTS"):
            print()
            for (host, why), n in count.most_common():
                print(f"  | {host} | {why} | {n} |")
