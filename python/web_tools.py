"""Chat's own page reader: fetch_url — the only tool that reads a URL.

Searching and picture-making live behind the rig's MCP proxy and are offered
by `mcp_tools`; what stays here is the one tool Chat runs itself, because it
is the one that has to check the address before it connects.

fetch_url   http/https only. The host is resolved once, the resolved address
            is checked against the blocked ranges (private, loopback,
            link-local, metadata, Tailscale, unspecified) and the connection
            is made *to that checked address* — a second lookup never happens,
            so a DNS answer that changes between check and connect (rebinding)
            cannot slip a private address past the guard. Every redirect is
            resolved and checked the same way before it is followed. The body
            is capped at 2 MB, the whole fetch at 15 s, and only readable text
            comes back: scripts, styles and markup are stripped and the rest
            is truncated to a size the model can use.

A refusal has a short reason and the host, which mcp_tools logs.
Nothing here prints or logs a query, a URL's path or any fetched content.

`FETCH_TOOLS` is the schema the Chat sends to the model; `resolve_host` and
`_open_pinned` are the two seams the tests replace. Running a call is
`mcp_tools.Toolset.run()`.

The DuckDuckGo `web_search` that used to live here is gone: DDG blocks this
rig's address, and searching is now the proxy's safe-web `web_search` tool.
"""

from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
from urllib.parse import urlsplit, urljoin

FETCH_TIMEOUT = 15              # seconds for the whole fetch, per connection
FETCH_MAX_BYTES = 2 * 1024 * 1024
FETCH_MAX_CHARS = 12000         # what the model gets, after extraction
FETCH_MAX_REDIRECTS = 5

# The ranges fetch_url refuses: everything private, loopback, link-local,
# the cloud metadata address, Tailscale's CGNAT range and the unspecified
# addresses, both families. Checked with ipaddress, so "192.168.1.1",
# "169.254.169.254", "127.0.0.1", "::1", "fd00::/8" and friends are all in.
BLOCKED_V4 = ("0.0.0.0/8", "10.0.0.0/8", "127.0.0.0/8", "169.254.0.0/16",
              "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")
BLOCKED_V6 = ("::/128", "::1/128", "fc00::/7", "fe80::/10")
_BLOCKED_NETS = tuple(ipaddress.ip_network(n) for n in BLOCKED_V4 + BLOCKED_V6)

FETCH_TOOLS = [
    {"type": "function", "function": {
        "name": "fetch_url",
        "description": "Fetch one http(s) URL and return it as readable "
                       "text (markup, scripts and styles stripped, truncated "
                       "to a few thousand words). Private and local "
                       "addresses are refused.",
        "parameters": {
            "type": "object",
            "properties": {
                "url": {"type": "string",
                        "description": "The full http:// or https:// URL."},
            },
            "required": ["url"],
        },
    }},
]

# --- fetch_url ----------------------------------------------------------------

class FetchRefused(Exception):
    """A URL fetch_url will not do: not http(s), a blocked address, too big,
    or not readable text. The message is what the model sees; `reason` is the few
    words for the step's line and the log ("403", "timeout", "too large"), and
    `host` where it happened, which after a redirect is not where it began."""

    def __init__(self, message: str, reason: str = "refused", host: str = ""):
        super().__init__(message)
        self.reason, self.host = reason, host


def _why(exc: BaseException) -> str:
    """A connection's failure in a word or two."""
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, ssl.SSLError):
        return "TLS error"
    if isinstance(exc, ConnectionRefusedError):
        return "connection refused"
    return "connection failed"


def ip_blocked(addr: str) -> bool:
    """True when an address is in a refused range (or unparseable)."""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return True
    if any(ip in net for net in _BLOCKED_NETS):
        return True
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_unspecified or ip.is_multicast or ip.is_reserved)


def resolve_host(host: str, port: int) -> list[str]:
    """The addresses a hostname resolves to. Seam for the tests."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    seen, out = set(), []
    for info in infos:
        addr = info[4][0]
        if addr not in seen:
            seen.add(addr)
            out.append(addr)
    return out


def _open_pinned(ip: str, host: str, scheme: str, port: int,
                 target: str, timeout: float):
    """One GET to `ip` with the TLS name and Host header kept as `host`, so
    the connection goes where the guard checked and the server still sees the
    hostname it was asked for. Returns (status, headers, body bytes)."""
    if scheme == "https":
        ctx = ssl.create_default_context()
        raw = socket.create_connection((ip, port), timeout=timeout)
        conn = http.client.HTTPSConnection(ip, port, timeout=timeout, context=ctx)
        conn.sock = ctx.wrap_socket(raw, server_hostname=host)
    else:
        conn = http.client.HTTPConnection(ip, port, timeout=timeout)
    try:
        conn.request("GET", target, headers={
            "Host": host,
            "User-Agent": "aiui-chat-fetch/1.0",
            "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
            "Accept-Encoding": "identity",
        })
        resp = conn.getresponse()
        body = resp.read(FETCH_MAX_BYTES)      # never past the cap
        return resp.status, dict(resp.getheaders()), body
    finally:
        conn.close()


def fetch_url(url: str) -> str:
    """(readable text for the model, or the refusal). Raises FetchRefused
    only internally — execute() turns it into a string."""
    try:
        return _fetch(url)
    except ValueError:          # a port, an address or a name that cannot be one
        raise FetchRefused("refused: that is not a valid URL", "not a valid URL")


def _fetch(url: str) -> str:
    cur = urlsplit((url or "").strip())
    if cur.scheme not in ("http", "https") or not cur.hostname:
        raise FetchRefused(f"refused: only http and https URLs can be read "
                           f"(got {cur.scheme or 'no scheme'}://)", "not http(s)")

    redirects = 0
    while True:
        port = cur.port or (443 if cur.scheme == "https" else 80)
        target = cur.path or "/"
        if cur.query:
            target += "?" + cur.query
        # Resolve and check first; then connect *to that address* — no second
        # lookup, so a DNS answer that changes in between (rebinding) cannot
        # slip past the check.
        ip = _first_allowed(cur.hostname, port)
        try:
            status, headers, body = _open_pinned(ip, cur.hostname, cur.scheme,
                                                 port, target, FETCH_TIMEOUT)
        except (OSError, http.client.HTTPException, ssl.SSLError) as e:
            raise FetchRefused(f"could not read {cur.hostname}: {type(e).__name__}",
                               _why(e), cur.hostname)
        if status in (301, 302, 303, 307, 308):
            loc = headers.get("Location") or headers.get("location")
            if not loc:
                raise FetchRefused(f"{cur.hostname} redirected with no target",
                                   "bad redirect", cur.hostname)
            if redirects >= FETCH_MAX_REDIRECTS:
                raise FetchRefused("too many redirects", "too many redirects", cur.hostname)
            redirects += 1
            # A redirect is resolved and checked exactly like the first URL.
            came_from = cur.hostname
            cur = urlsplit(urljoin(cur.geturl(), loc))
            if cur.scheme not in ("http", "https") or not cur.hostname:
                raise FetchRefused("refused: a redirect left http(s)", "bad redirect",
                                   came_from)
            continue
        if status != 200:
            raise FetchRefused(f"{cur.hostname} answered HTTP {status}", str(status), cur.hostname)
        ctype = (headers.get("Content-Type") or headers.get("content-type") or "").lower()
        if ctype and not _is_textish(ctype):
            raise FetchRefused(f"refused: {ctype.split(';')[0]} is not readable text",
                               "not text", cur.hostname)
        declared = headers.get("Content-Length") or headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > FETCH_MAX_BYTES:
            raise FetchRefused("refused: the page is larger than 2 MB", "too large", cur.hostname)
        text = _to_text(body, ctype)
        if not text.strip():
            raise FetchRefused("the page had no readable text", "no text", cur.hostname)
        return text


def _first_allowed(host: str, port: int = 80) -> str:
    """Resolve once and refuse a blocked address. The caller connects to
    exactly this address — there is no second lookup to race against."""
    try:
        ipaddress.ip_address(host)     # a literal address: check it directly
        ips = [host]
    except ValueError:
        try:
            ips = resolve_host(host, port)
        except (OSError, socket.gaierror) as e:
            raise FetchRefused(f"could not resolve {host}: {type(e).__name__}",
                               "timeout" if isinstance(e, TimeoutError) else "no such host",
                               host)
        if not ips:
            raise FetchRefused(f"{host} did not resolve", "no such host", host)
    # The first answer is checked and the connection pinned to it. Later
    # answers never come into it: there is no second lookup to change.
    candidate = ips[0]
    if ip_blocked(candidate):
        raise FetchRefused(f"refused: {host} is not a public address",
                           "blocked: not a public address", host)
    return candidate


def _is_textish(content_type: str) -> bool:
    base = content_type.split(";")[0].strip()
    return (base.startswith("text/") or base in
            ("application/xhtml+xml", "application/json", "application/xml"))


class _TextExtractor:
    """HTML to readable text: no scripts, styles, markup noise or attributes."""

    SKIP = {"script", "style", "noscript", "template", "svg", "iframe", "head"}
    BREAK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
             "section", "article", "header", "footer", "blockquote", "pre"}

    def __init__(self):
        from html.parser import HTMLParser
        self._parser = HTMLParser(convert_charrefs=True)
        self._pieces: list[str] = []
        self._skip = 0
        p = self._parser
        p.handle_starttag = self._start
        p.handle_endtag = self._end
        p.handle_data = self._data

    def _start(self, tag, attrs):
        if tag in self.SKIP:
            self._skip += 1
        elif tag in self.BREAK:
            self._pieces.append("\n")

    def _end(self, tag):
        if tag in self.SKIP and self._skip:
            self._skip -= 1
        elif tag in self.BREAK:
            self._pieces.append("\n")

    def _data(self, data):
        if not self._skip:
            self._pieces.append(data)

    def text(self, html: str) -> str:
        self._parser.feed(html)
        self._parser.close()
        out = "".join(self._pieces)
        out = "\n".join(" ".join(line.split()) for line in out.split("\n"))
        out = "\n".join(ln for ln in out.split("\n") if ln)
        if len(out) > FETCH_MAX_CHARS:
            out = out[:FETCH_MAX_CHARS].rstrip() + "\n…[truncated]"
        return out


def _to_text(body: bytes, content_type: str) -> str:
    charset = "utf-8"
    for part in (content_type or "").split(";"):
        if part.strip().lower().startswith("charset="):
            charset = part.split("=", 1)[1].strip() or "utf-8"
    try:
        text = body.decode(charset, errors="replace")
    except LookupError:
        text = body.decode("utf-8", errors="replace")
    base = (content_type or "").split(";")[0].strip()
    if base.endswith(("html", "xml")) or base.startswith("text/html"):
        return _TextExtractor().text(text)
    if base == "application/json":
        return text[:FETCH_MAX_CHARS]
    return text.strip()


