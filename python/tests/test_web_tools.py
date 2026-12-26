"""Tests for web_tools.py — fetch_url, the Chat's own page reader.

The two network seams are `web_tools.resolve_host` (DNS) and
`web_tools._open_pinned` (the connection): every test replaces them, except
the redirect-to-127.0.0.1 and size tests, which run a real server on a real
ephemeral 127.0.0.1 port and pin the connection *through* the seam so the
guard still sees the address it would really connect to. Nothing here touches
an external host.

Searching and picture-making are no longer in this module — they come through
the MCP proxy and are tested in test_mcp_tools.py, including running fetch_url
through the toolset.

Run:  .venv/bin/python -m pytest python/tests/test_web_tools.py -q
"""

import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import web_tools

PUBLIC_IP = "93.184.216.34"        # a genuinely public address (not a
                                   # documentation range: ipaddress treats
                                   # 203.0.113.0/24 and 192.0.2.0/24 as private)


# --- the blocked ranges, every one the task lists ------------------------------

@pytest.mark.parametrize("addr", [
    "10.0.0.5", "10.255.255.255",          # 10/8
    "127.0.0.1", "127.8.8.8",                # 127/8 (loopback)
    "169.254.169.254", "169.254.1.1",        # 169.254/16 (metadata, link-local)
    "172.16.0.1", "172.31.255.255",          # 172.16/12
    "192.168.1.1",                           # 192.168/16
    "100.64.0.1", "100.127.255.255",         # 100.64/10 (Tailscale CGNAT)
    "0.0.0.0",                               # unspecified
    "::1",                                   # IPv6 loopback
    "fc00::1", "fd12:3456::1",               # fc00::/7 (IPv6 private)
    "fe80::1",                               # fe80::/10 (IPv6 link-local)
    "::",                                    # IPv6 unspecified
    "224.0.0.1",                             # multicast
    "not-an-ip",                             # unparseable counts as blocked
])
def test_ip_blocked(addr):
    assert web_tools.ip_blocked(addr) is True


@pytest.mark.parametrize("addr", [
    "8.8.8.8", "93.184.216.34", "172.15.255.255", "172.32.0.1",
    "192.169.1.1", "100.63.255.255", "100.128.0.1",
    "2001:4860:4860::8888",
])
def test_public_ips_pass(addr):
    assert web_tools.ip_blocked(addr) is False


# --- fetch_url refuses before it connects --------------------------------------

@pytest.fixture
def no_connect(monkeypatch):
    """_open_pinned that fails the test if the guard let anything through."""
    def boom(*a, **k):
        raise AssertionError(f"connected although the address is blocked: {a}")
    monkeypatch.setattr(web_tools, "_open_pinned", boom)


def test_non_http_schemes_refused(no_connect):
    for url in ("file:///etc/passwd", "ftp://x/y", "gopher://127.0.0.1/",
                "http://", "javascript:alert(1)"):
        with pytest.raises(web_tools.FetchRefused):
            web_tools.fetch_url(url)


def test_literal_loopback_and_metadata_refused(no_connect):
    for url in ("http://127.0.0.1:8603/api/catalog",
                "http://169.254.169.254/latest/meta-data/",
                "http://[::1]/secret",
                "http://10.0.0.5:8080/",
                "http://192.168.1.1/",
                "http://100.64.0.1/",
                "https://[fd00::1]/"):
        with pytest.raises(web_tools.FetchRefused):
            web_tools.fetch_url(url)


def test_hostname_resolving_to_blocked_address_refused(no_connect, monkeypatch):
    # the rig's own address, as a DNS answer would give it
    monkeypatch.setattr(web_tools, "resolve_host", lambda host, port: ["10.0.0.5"])
    with pytest.raises(web_tools.FetchRefused):
        web_tools.fetch_url("http://intranet.example/secret")


def test_dns_answer_changing_between_check_and_connect(monkeypatch):
    """Rebinding: the first answer is public, the second would be loopback.
    fetch_url resolves once and connects to the address it checked — the
    connection never happens a second time, so the changing answer cannot
    matter. The seam records what it was asked to connect to."""
    calls = {"resolve": 0, "connect": []}

    def flaky_resolve(host, port):
        calls["resolve"] += 1
        return [PUBLIC_IP, "127.0.0.1"]     # first answer public, then loopback

    def recording_open(ip, host, scheme, port, target, timeout):
        calls["connect"].append(ip)
        return 200, {"Content-Type": "text/plain"}, b"ok text"

    monkeypatch.setattr(web_tools, "resolve_host", flaky_resolve)
    monkeypatch.setattr(web_tools, "_open_pinned", recording_open)
    text = web_tools.fetch_url("http://rebind.example/page")
    assert text == "ok text"
    assert calls["resolve"] == 1              # checked once, never re-looked-up
    assert calls["connect"] == [PUBLIC_IP]    # connected to the checked address


def test_first_dns_answer_blocked_is_refused(no_connect, monkeypatch):
    monkeypatch.setattr(web_tools, "resolve_host",
                        lambda host, port: ["127.0.0.1", PUBLIC_IP])
    with pytest.raises(web_tools.FetchRefused):
        web_tools.fetch_url("http://mixed.example/page")


# --- redirects: a real server on 127.0.0.1, the guard still in charge ----------

class _RedirectServer:
    """Serves /start as a 302 to wherever it is told, and counts every hit."""

    def __init__(self):
        self.hits = []
        self.location = ""
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.hits.append(self.path)
                if self.path.startswith("/start"):
                    self.send_response(302)
                    self.send_header("Location", outer.location)
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    body = b"secret page"
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def stop(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def redirect_server(monkeypatch):
    srv = _RedirectServer()
    real_open = web_tools._open_pinned
    # The hostname resolves to a public address; the connection is pinned
    # through to the local server (the seam replaces only *where* the bytes
    # go, never the check). The guard sees "127.0.0.1" in the Location and
    # must refuse it.
    def pinned_to_local(ip, host, scheme, port, target, timeout):
        return real_open("127.0.0.1", host, "http", srv.port, target, timeout)
    monkeypatch.setattr(web_tools, "resolve_host", lambda host, port: [PUBLIC_IP])
    monkeypatch.setattr(web_tools, "_open_pinned", pinned_to_local)
    yield srv
    srv.stop()


def test_redirect_to_loopback_refused(redirect_server):
    redirect_server.location = f"http://127.0.0.1:{redirect_server.port}/elsewhere"
    with pytest.raises(web_tools.FetchRefused):
        web_tools.fetch_url(f"http://public.example:{redirect_server.port}/start")
    # and the redirect target was never read
    assert "/elsewhere" not in redirect_server.hits


def test_redirect_to_metadata_refused(redirect_server):
    redirect_server.location = "http://169.254.169.254/latest/meta-data/"
    with pytest.raises(web_tools.FetchRefused):
        web_tools.fetch_url("http://public.example/start")
    assert redirect_server.hits == ["/start"]


def test_safe_redirect_is_followed(redirect_server):
    redirect_server.location = f"http://public.example:{redirect_server.port}/finally"
    text = web_tools.fetch_url(f"http://start.example:{redirect_server.port}/start")
    assert text == "secret page"
    assert redirect_server.hits == ["/start", "/finally"]


def test_redirect_loop_capped(redirect_server):
    redirect_server.location = f"http://public.example:{redirect_server.port}/start"
    with pytest.raises(web_tools.FetchRefused, match="redirect"):
        web_tools.fetch_url(f"http://public.example:{redirect_server.port}/start")
    assert len(redirect_server.hits) <= web_tools.FETCH_MAX_REDIRECTS + 2


# --- the body: text only, capped ------------------------------------------------

@pytest.fixture
def local_server_open(monkeypatch):
    """The hostname resolves to a public address (the seam never looks it up)
    and the pinned connection goes to the local test server instead. Returns
    `install(port)` to point it at a server."""
    monkeypatch.setattr(web_tools, "resolve_host", lambda host, port: [PUBLIC_IP])
    real_open = web_tools._open_pinned

    def install(port):
        monkeypatch.setattr(
            web_tools, "_open_pinned",
            lambda ip, host, scheme, p, target, timeout:
            real_open("127.0.0.1", host, "http", port, target, timeout))

    return install


def _serve_once(body: bytes, ctype: str = "text/html", declare_length=True):
    """A one-route server on an ephemeral 127.0.0.1 port. declare_length=False
    sends no Content-Length over HTTP/1.0, so the body ends at close — the
    shape a chunked/EOF response has in the wild."""
    version = "HTTP/1.1" if declare_length else "HTTP/1.0"

    class H(BaseHTTPRequestHandler):
        protocol_version = version

        def log_message(self, *a):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            if declare_length:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    s = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s, s.server_address[1]


def test_html_is_stripped_to_readable_text(local_server_open):
    html = (b"<html><head><title>T</title><style>body{color:red}</style></head>"
            b"<body><script>var x='<p>fake</p>';</script>"
            b"<h1>Heading</h1><p>Real &amp; text.</p>"
            b"<div>  extra   spaces  </div></body></html>")
    srv, port = _serve_once(html)
    local_server_open(port)
    text = web_tools.fetch_url("http://public.example/page")
    srv.server_close()
    assert "Real & text." in text
    assert "Heading" in text
    assert "color:red" not in text          # style gone
    assert "fake" not in text               # script gone
    assert "  " not in text                 # runs of spaces collapsed


def test_plain_text_passes_through(local_server_open):
    srv, port = _serve_once(b"just text\n\nwith gaps", ctype="text/plain")
    local_server_open(port)
    assert web_tools.fetch_url("http://public.example/x") == "just text\n\nwith gaps"
    srv.server_close()


def test_non_text_content_type_refused(local_server_open):
    srv, port = _serve_once(b"\x89PNG fake image", ctype="image/png")
    local_server_open(port)
    with pytest.raises(web_tools.FetchRefused, match="readable text"):
        web_tools.fetch_url("http://public.example/img.png")
    srv.server_close()


def test_declared_size_over_cap_refused(local_server_open, monkeypatch):
    srv, port = _serve_once(b"x" * 10)
    local_server_open(port)
    # the server lies about the length; the guard must believe the header
    real_open = web_tools._open_pinned

    def over_cap(ip, host, scheme, p, target, timeout):
        status, headers, body = real_open("127.0.0.1", host, "http", port, target, timeout)
        headers["Content-Length"] = str(web_tools.FETCH_MAX_BYTES + 1)
        return status, headers, body

    monkeypatch.setattr(web_tools, "_open_pinned", over_cap)
    with pytest.raises(web_tools.FetchRefused, match="2 MB"):
        web_tools.fetch_url("http://public.example/big")
    srv.server_close()


def test_oversized_body_is_capped_not_read_whole(local_server_open):
    body = b"<p>" + b"word " * 500000 + b"</p>"      # ~2.5 MB, no declared length
    assert len(body) > web_tools.FETCH_MAX_BYTES
    srv, port = _serve_once(body, declare_length=False)
    local_server_open(port)
    text = web_tools.fetch_url("http://public.example/huge")
    srv.server_close()
    assert len(text) <= web_tools.FETCH_MAX_CHARS + 32   # truncated for the model
    assert text.endswith("[truncated]")
