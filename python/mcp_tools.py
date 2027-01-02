"""Chat's tools in gateway mode: an allowlisted MCP client for the rig's proxy.

mcp-proxy serves every MCP server it knows at
``<AIUI_MCP_URL>/servers/<name>/mcp`` (streamable HTTP). Chat does not
talk to all of them: it offers exactly the tools named in the allowlist, and
nothing else reaches the model or runs.

  AIUI_MCP_URL    base URL of the proxy          (unset: none of its tools)
  AIUI_MCP_TOOLS  "server:tool,server:tool,…"    (default: safe-web web search,
                  Serper web and shopping search, universal_fetch listings, grocery prices, sd-image images)

`aiui:shopping_search` and `aiui:web_search_serper` are on that list like the
others, but they are run here and not by the proxy (shopping.py, web_search.py),
and the model sees them without the `aiui`. The second stands in for the proxy's
`web_search`: it is offered, and runs, only while no server offers that one.

The model sees each allowed tool as ``<server>__<tool>``. A tool a server
offers but the list lacks is never sent; a call to any name that is not on the
list is refused with a tool error instead of running. Some names are refused
whatever the list says — ``web_url_read``, ``fetch_content``, ``fetch_details``
and everything on ``ddg-search``, and of ``grocery`` all but its four reading
tools (``add_prices`` above all): they are dropped from the list even when it
names them. Since Dec 21 the proxy serves neither ``searxng`` nor ``ddg-search``
any more (search is the ``safe-web`` server's one ``web_search`` tool, and the
page readers here are Chat's own), but the deny stays: an old env list or a
server that comes back must not widen what Chat runs.

Connections are lazy and per session: nothing is opened at import, and the
tool list is read once per :class:`Toolset` (one per Chat session), not once
per message. A server that does not answer drops only its own tools — the rest
are still offered — and a call to one of them comes back to the model as
"tool unavailable" rather than as a crash. It is asked again once RETRY_S have
passed, so a restart of the proxy costs a session its tools for a minute, not
for good.

Every call has a timeout (30 s, longer for the tools TIMEOUTS names) and its
result is capped at 12 000 characters, so one chatty tool cannot fill the
context.

Nothing here is logged but the tool's own name and what went wrong: the error
class and, when the proxy answered with an HTTP error, its status and the start
of its body with the call's own words and anything like a credential taken out.
A page or a site that could not be read is logged with its host and the reason
(:func:`log_failed_fetch`).
No query, no URL, no result ever reaches the hub log (:func:`hub_log`). The httpx and mcp
loggers are muted on connect for the same reason — they would otherwise write
the proxy URL on every call.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import sys
import time
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

import shopping
import web_search
import web_tools

ENV_URL = "AIUI_MCP_URL"
ENV_TOOLS = "AIUI_MCP_TOOLS"
# Same sidecar proxy every rig call goes through on Cloud Run
# (rig_gateway.ENV_PROXY); empty means direct.
ENV_PROXY = "AIUI_RIG_PROXY"
OWN_SERVER = "aiui"         # on the allowlist, the tools that are run here
DEFAULT_TOOLS = ("safe-web:web_search,"
                 "aiui:web_search_serper,"
                 "aiui:shopping_search,"
                 "universal_fetch:fetch_search,"
                 "sd-image-async:generate_image,"
                 "sd-image-hq:generate_image,"
                 "grocery:deals,"
                 "grocery:price,"
                 "grocery:history,"
                 "grocery:status")

SEPARATOR = "__"          # safe-web__web_search
MCP_PATH = "/servers/{server}/mcp"

# Refused whatever AIUI_MCP_TOOLS says: the proxy's page readers (Chat reads
# pages itself, through web_tools.fetch_url and its blocked-address guard) and
# the whole DuckDuckGo server. The proxy dropped searxng and ddg-search on
# Dec 21; the deny keeps an old list (or a returning server) from running them.
DENY_SERVERS = ("ddg-search",)
DENY_TOOLS = ("web_url_read", "fetch_content", "fetch_details")
# A chat reads the grocery dataset and never writes to it: prices are saved on the Agents page alone, once their
# owner has confirmed them (agents/grocery_page.py). Of this server nothing else is offered or run, whatever it adds.
ONLY_TOOLS = {"grocery": ("deals", "price", "history", "status")}
WRITING_TOOLS = ("add_prices",)         # on no server, under whatever name the proxy has it

CALL_TIMEOUT = 30.0                     # seconds per tool call
# …except the ones that are slow by design: "server:tool", else the tool's name.
TIMEOUTS = {
    "universal_fetch:fetch_search": 75.0,       # 10-40 s
    "sd-image-async:generate_image": 240.0,
    "sd-image-hq:generate_image": 900.0,        # about 10 min at 768x768
    "generate_image": 240.0,
}
# What the page says while a call runs, for a wait nobody would sit through
# without a word.
BUSY_LABELS = {"sd-image-hq:generate_image": "Generating (HQ, up to 15 min)…"}
RETRY_S = 60.0                          # before a server that failed to list is asked again
MAX_RESULT_CHARS = 12000                # what the model gets, per result
MAX_LOGGED_BODY = 200                   # of an HTTP error's body, in the hub log

UNAVAILABLE = "tool unavailable"
# The image tools pass on httpx's words when their sd-server is not there. The
# HQ one is stopped whenever a model needs the card's memory.
STOPPED = {"sd-image-hq": "the HQ image server is stopped (it is off while a large "
                          "model such as DeepSeek is loaded)"}
_NO_CONNECTION = re.compile(r"connection attempts failed|connection refused|ConnectError",
                            re.IGNORECASE)
REFUSED = "refused: that tool is not on the list Chat offers"

# tool name -> (step kind, label prefix, the argument the label shows)
STEP_LABELS = {
    "searxng_web_search": ("search", "Searched: ", "query"),
    "web_search": ("search", "Searched: ", "query"),
    "search": ("search", "Searched: ", "query"),
    "fetch_search": ("listings", "Listings: ", "site"),
    "generate_image": ("image", "Image: ", "prompt"),
    "price": ("tool", "Grocery price: ", "query"),
    "history": ("tool", "Grocery price history: ", "query"),
    "deals": ("tool", "Grocery deals: ", "store"),
    "status": ("tool", "Grocery data: ", None),
}
_FALLBACK_LABEL = ("tool", "Called: ", None)

IMAGE_RE = re.compile(r"!\[[^\]]*\]\(([^)\s]*)\)")

# A picture whose URL is a tailnet address (an image server at home, say) cannot load in a browser outside the tailnet — the
# <img> just spins. Such lines render as a note with the link instead.
TAILNET_NET = ipaddress.ip_network("100.64.0.0/10")   # CGNAT — Tailscale's range
TAILNET_NOTE = "image available on the tailnet only"


# --- configuration ---------------------------------------------------------------

def base_url() -> str:
    """The proxy's base URL, from AIUI_MCP_URL; "" when there is no proxy."""
    return os.environ.get(ENV_URL, "").strip().rstrip("/")


def parse_allowlist(spec: str | None = None) -> list[tuple[str, str]]:
    """[(server, tool)] in the order the list gives them, de-duplicated, with
    every denied name taken out — a denied entry does not come back through the
    environment either."""
    raw = spec if spec is not None else (os.environ.get(ENV_TOOLS) or DEFAULT_TOOLS)
    out: list[tuple[str, str]] = []
    for item in (raw or "").split(","):
        item = item.strip()
        if not item or ":" not in item:
            continue
        server, tool = (p.strip() for p in item.split(":", 1))
        if not server or not tool or is_denied(server, tool):
            continue
        if (server, tool) not in out:
            out.append((server, tool))
    return out


def is_denied(server: str | None, tool: str | None) -> bool:
    """True for a name Chat refuses no matter what the list says."""
    server, tool = (server or "").strip().lower(), (tool or "").strip().lower()
    if tool in DENY_TOOLS or tool in WRITING_TOOLS:
        return True
    return server in DENY_SERVERS or tool not in ONLY_TOOLS.get(server, (tool,))


def tool_name(server: str, tool: str) -> str:
    """The name the model sees: <server>__<tool>."""
    return f"{server}{SEPARATOR}{tool}"


def split_name(name: str) -> tuple[str, str]:
    """``safe-web__web_search`` -> ("safe-web", "web_search").
    A name with no separator has no server: ("", name), which is never on the
    list, so it is refused."""
    server, sep, tool = (name or "").partition(SEPARATOR)
    return (server, tool) if sep else ("", name or "")


def hub_log(line: str) -> None:
    """One line to the hub's own log: the tool's name and what went wrong.
    Never a query, a URL or a result — callers pass an error's text through
    loggable_body() first."""
    print(f"[aiui-mcp] {line}", file=sys.stderr, flush=True)


def log_failed_fetch(name: str, host: str, reason: str) -> None:
    """A line for each page or site that could not be read, to count by host: the
    tool, the host, the reason, and nothing of who asked or in which chat. The model
    wrote the host: what does not look like one is left out whole, not cleaned up, as
    an address without its @ still names somebody."""
    if not re.fullmatch(r"[\w.:-]{1,253}", host or ""):
        host = "-"
    hub_log(f"{name} failed host={host} reason={reason}")


# --- the MCP transport (imported lazily: the module must load without it) --------

def _quiet_loggers() -> None:
    """httpx and mcp log the proxy URL on every request; the hub log carries
    tool names and error classes only, so they are muted here."""
    for name in ("httpx", "httpcore", "mcp"):
        logging.getLogger(name).setLevel(logging.WARNING)


def _server_url(url: str, server: str) -> str:
    return url + MCP_PATH.format(server=server)


_SECRET = re.compile(
    r"\b[\w-]*(?:key|token|secret|password|authorization|cookie)\b[\"']?\s*[:=]\s*[\"']?"
    r"(?:(?:bearer|basic)\s+)?[^\s\"',;}]+"
    r"|\b(?:bearer|basic)\s+[^\s\"',;}]+"
    r"|\b(?:sk|rgw|ghp|tskey)-[\w-]+|\beyJ[\w.-]+|\b[\w-]{32,}"
    r"|https?://[^\s\"'<>]+", re.IGNORECASE)


def _strings(value) -> list[str]:
    """Every string and number in a JSON value."""
    if isinstance(value, dict):
        return [s for v in value.values() for s in _strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in _strings(v)]
    return [] if value is None or isinstance(value, bool) else [str(value)]


def loggable_body(body: str, args: dict | None = None) -> str:
    """The start of an HTTP error's body, fit for the log: one line, without
    addresses, credentials, or any word of the call's arguments (an error may
    quote what it was asked)."""
    text = _SECRET.sub("[…]", body or "")
    words = {w for s in _strings(args or {}) for w in re.findall(r"\w{3,}", s)}
    if words:
        text = re.sub(r"\b(?:" + "|".join(map(re.escape, sorted(words, key=len, reverse=True)))
                      + r")\b", "[…]", text, flags=re.IGNORECASE)
    return " ".join(text.split())[:MAX_LOGGED_BODY]


def error_detail(exc: BaseException) -> str:
    """The error class and, when the proxy answered with an HTTP error, what it
    said: "HTTPStatusError 421 Invalid Host header"."""
    return " ".join([error_class(exc), *getattr(exc, "http_error", ())]).rstrip()


def _run(go, timeout: float, args: dict | None = None):
    """Run `go(refused)` under the timeout. `refused` collects the HTTP errors
    the proxy answered with; the last one travels on the exception, because the
    MCP client's own does not always carry it (a 404 becomes "session
    terminated") and never with a body."""
    refused: list[tuple[int, str]] = []
    try:
        return asyncio.run(asyncio.wait_for(go(refused), timeout))
    except Exception as e:
        if refused:
            status, body = refused[-1]
            e.http_error = (str(status), loggable_body(body, args))
        raise


def _session(url: str, server: str, timeout: float, refused: list | None = None):
    """One connected MCP session to a server, as an async context manager.
    The socket timeout sits a little past ours: `asyncio.wait_for` is what
    abandons a slow call, so the reason is a timeout this module chose."""
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    _quiet_loggers()

    proxy = os.environ.get(ENV_PROXY, "").strip() or None

    async def note_error(response):
        # Only a POST carries a call: the client's own GET for a side stream is
        # refused by many servers in the ordinary course of things.
        if refused is None or response.status_code < 400 or response.request.method != "POST":
            return
        body = ""
        try:
            await response.aread()
            body = response.text
        except httpx.HTTPError:
            pass
        refused.append((response.status_code, body))

    @asynccontextmanager
    async def open_session():
        async with httpx.AsyncClient(timeout=timeout + 5.0, proxy=proxy,
                                     event_hooks={"response": [note_error]}) as client:
            async with streamable_http_client(_server_url(url, server),
                                              http_client=client) as (r, w, _):
                async with ClientSession(r, w) as s:
                    await s.initialize()
                    yield s

    return open_session()


def list_tools(url: str, server: str, timeout: float = CALL_TIMEOUT) -> list[dict]:
    """[{"name","description","inputSchema"}] a server offers. Raises when it
    is down — the caller drops that server's tools and keeps the rest."""
    async def go(refused):
        async with _session(url, server, timeout, refused) as s:
            resp = await s.list_tools()
        return resp.tools

    tools = _run(go, timeout)
    return [{"name": t.name, "description": t.description or "",
             "inputSchema": t.inputSchema or {}} for t in tools]


def call_tool(url: str, server: str, tool: str, args: dict,
              timeout: float = CALL_TIMEOUT):
    """One tool call, abandoned after `timeout`. Returns the MCP result."""
    async def go(refused):
        async with _session(url, server, timeout, refused) as s:
            return await s.call_tool(tool, args)

    return _run(go, timeout, args)


def error_class(exc: BaseException) -> str:
    """The one word that goes to the log and the step: a timeout, or the
    exception's class. An anyio task group is unwrapped to what it carries."""
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "timeout"
    subs = getattr(exc, "exceptions", None)      # ExceptionGroup / BaseExceptionGroup
    if subs:
        for sub in subs:
            if not isinstance(sub, asyncio.CancelledError):
                return error_class(sub)
        return "timeout"
    cls = type(exc).__name__
    return "timeout" if cls.endswith("Timeout") else cls


# --- results ---------------------------------------------------------------------

def truncate(text: str, limit: int = MAX_RESULT_CHARS) -> str:
    """Cap a result so one tool cannot fill the context."""
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n…[truncated]"


def result_text(result) -> str:
    """The text of an MCP result: the text blocks joined, or the structured
    payload when a tool returns only that."""
    parts = [getattr(b, "text", "") or "" for b in (getattr(result, "content", None) or [])]
    text = "\n".join(p for p in parts if p)
    if not text:
        structured = getattr(result, "structuredContent", None)
        text = json.dumps(structured, ensure_ascii=False) if structured else ""
    if getattr(result, "isError", False):
        text = ("tool error: " + text) if text else "tool error"
    return truncate(text)


def image_markdown(text: str) -> str:
    """The markdown image line of a result, or "" — sd-image-async returns one
    and Chat renders it (through visible_image) so the picture shows in the
    answer when the viewer can reach it."""
    m = IMAGE_RE.search(text or "")
    return m.group(0) if m else ""


# What fetch_search itself says is the matter. Only these words are taken over: the reason
# is shown and logged, and the rest of an answer is not.
_LISTINGS_REASONS = ("blocked by site", "login needed")


def _no_listings(text: str) -> bool:
    """The site was searched and has no such listing: an answer, not a failure."""
    try:
        said = json.loads(text)
    except ValueError:
        return False
    return isinstance(said, dict) and said.get("no_results") is True


def _listings_failure(text: str) -> tuple[str, str] | None:
    """(host, reason) when fetch_search answered that it could not read the site. It
    says so in its JSON and not as an MCP error, so it looked like a success."""
    try:
        said = json.loads(text)
    except ValueError:
        return None
    if not isinstance(said, dict) or not (
            said.get("ok") is False or said.get("rate_limited") or said.get("error")):
        return None
    tries = [a for a in said.get("attempts") or [] if isinstance(a, dict)]
    status = [a["status"] for a in tries if isinstance(a.get("status"), int)]
    errors = " ".join(str(a.get("error") or "") for a in tries)
    http = [s for s in status if s not in (200, 599)]       # 599: curl's own failure
    if said.get("rate_limited"):
        reason = "rate limited"
    elif said.get("error"):
        reason = "site not supported"
    elif said.get("reason") in _LISTINGS_REASONS:
        reason = said["reason"]
    elif 200 in status:
        reason = "no listings recognized"
    elif http:
        reason = str(http[-1])
    elif "timeout" in errors.lower():
        reason = "timeout"
    else:
        reason = "blocked" if "blocked:" in errors else "connection failed"
    # a site it does not know is whatever the model wrote there, not a host
    return _hostname(str(said.get("url") or "")) or ("-" if said.get("error") else ""), reason


_FOUND_RE = re.compile(r'"url"\s*:\s*"(https?://[^"\s]+)"')


def found_hosts(text: str) -> list[str]:
    """The hosts a search or a listing named, once each, in its order: pages that
    were seen in a result and not opened."""
    hosts = (_hostname(u) for u in _FOUND_RE.findall(text or ""))
    return list(dict.fromkeys(h for h in hosts if h))


def sources(steps) -> tuple[list[str], list[str]]:
    """(read, found) of an answer's steps, hosts once each. The place of a host in
    `read` is its [n]: the model is given the same number with the page (tool_loop)
    as the chip under the answer shows. `found` has no page that was also read."""
    read = [str(s.get("label") or "").removeprefix("Read: ") for s in steps or []
            if s.get("kind") == "fetch" and s.get("ok", True)]
    read = list(dict.fromkeys(h for h in read if h))
    found = [h for s in steps or [] for h in s.get("found") or [] if s.get("ok", True)]
    return read, [h for h in dict.fromkeys(found) if h not in read]


def is_tailnet_url(url: str) -> bool:
    """True when the URL's host is only reachable from inside the tailnet:
    a CGNAT address (100.64.0.0/10 — Tailscale's range) or a *.ts.net name.
    Loopback and other addresses are left alone."""
    try:
        host = urlsplit(url or "").hostname or ""
    except ValueError:
        return False
    if host.lower().endswith(".ts.net"):
        return True
    try:
        return ipaddress.ip_address(host) in TAILNET_NET
    except ValueError:
        return False


def visible_image(line: str) -> str:
    """What to render for one image markdown line: a tailnet-addressed
    picture becomes a note with the link, anything else renders as-is."""
    m = IMAGE_RE.search(line or "")
    if m and is_tailnet_url(m.group(1)):
        url = m.group(1)
        return f"_{TAILNET_NOTE}_ — [{url}]({url})"
    return line


def render_images(steps) -> list[str]:
    """The pictures a turn produced, in order: the markdown lines of its image
    steps, tailnet-addressed ones replaced by a note. The Chat page renders
    these under the answer."""
    return [visible_image(s["image"]) for s in (steps or [])
            if s.get("kind") == "image" and s.get("image")]


def _friendly(description: str) -> str:
    """A server's description with the tools Chat refuses named out of it:
    a search server may tell the model to follow up with `web_url_read` or
    `fetch_details`, which are not on the list — the model would spend a
    round being refused. Chat reads pages with its own fetch_url."""
    out = description or ""
    for name in DENY_TOOLS:
        out = re.sub(rf"`?{re.escape(name)}`?", "fetch_url", out)
    return out


def _json_object(arguments) -> dict:
    try:
        args = json.loads(arguments) if (arguments or "").strip() else {}
    except ValueError:
        return {}
    return args if isinstance(args, dict) else {}


# --- the toolset ------------------------------------------------------------------

class Toolset:
    """One Chat session's tools: what is offered, and what runs when the model
    calls one. Discovery is lazy and happens once per server that answers; one
    that is down drops only its own tools, and is asked again after RETRY_S."""

    def __init__(self, url: str | None = None, spec: str | list | None = None,
                 call_timeout: float = CALL_TIMEOUT, serper_key=None, count=None):
        """`serper_key` gives (key, why there is none) for the two Serper searches. It
        is called when the tool is, never kept: the tool is offered without a key too, so that a
        search without one is said and the next one looks again.
        `count` puts one request on the person's daily usage and says whether it did:
        a Serper search that could not be counted is not made."""
        self.url = base_url() if url is None else (url or "").rstrip("/")
        self.spec = (parse_allowlist() if spec is None
                     else (parse_allowlist(spec) if isinstance(spec, str)
                           else [(s, t) for s, t in spec if not is_denied(s, t)]))
        self.call_timeout = call_timeout
        self._serper_key = serper_key or (lambda: ("", "no key"))
        self._count = count or (lambda: True)
        self._entries: dict[str, dict] = {}     # model name -> entry
        self._schemas: list[dict] | None = None
        self._offered: dict[str, dict] = {}     # server -> {tool name: listing}
        self._down: dict[str, str] = {}         # server -> error class
        self._retry_at = 0.0                    # when the down ones are asked again

    # -- what the model is offered ------------------------------------------------

    def timeout_for(self, server: str, tool: str) -> float:
        return TIMEOUTS.get(f"{server}:{tool}", TIMEOUTS.get(tool, self.call_timeout))

    def busy_label(self, name: str) -> str | None:
        """What to show while this call runs, or None for an ordinary one."""
        return BUSY_LABELS.get(":".join(split_name(name))) if name in self._entries else None

    def schemas(self, force: bool = False) -> list[dict]:
        """The OpenAI tool list: the allowed MCP tools, then Chat's own
        fetch_url. Read once: a later call goes back only to the servers that
        failed, and no sooner than RETRY_S after they did."""
        if force:
            self._offered = {}
        if self._schemas is None or force or (
                self._down and time.monotonic() >= self._retry_at):
            self._discover()
        return self._schemas

    def names(self) -> list[str]:
        return [s["function"]["name"] for s in self.schemas()]

    def entry(self, name: str) -> dict | None:
        return self._entries.get(name)

    def _discover(self) -> None:
        entries: dict[str, dict] = {}
        self._down = {}
        servers: list[str] = []
        for server, _tool in self.spec:
            if self.url and server not in servers and server != OWN_SERVER:
                servers.append(server)
        for server in servers:
            allowed = [t for s, t in self.spec if s == server]
            try:
                if server not in self._offered:
                    self._offered[server] = {
                        t["name"]: t for t in list_tools(self.url, server,
                                                         self.call_timeout)}
                offered = self._offered[server]
            except Exception as e:                      # a down server: its tools go
                self._down[server] = error_class(e)
                hub_log(" ".join(tool_name(server, t) for t in allowed)
                        + " " + error_detail(e))
                continue
            for tool in allowed:
                live = offered.get(tool)
                if live is None:
                    continue            # the server does not offer what is listed
                kind, prefix, arg = STEP_LABELS.get(tool, _FALLBACK_LABEL)
                entries[tool_name(server, tool)] = {
                    "name": tool_name(server, tool), "server": server, "tool": tool,
                    "kind": kind, "prefix": prefix, "arg": arg,
                    "schema": {"type": "function",
                               "function": {"name": tool_name(server, tool),
                                            "description": _friendly(live["description"]),
                                            "parameters": live["inputSchema"] or
                                            {"type": "object", "properties": {}}}},
                }
        self._entries = entries
        self._retry_at = time.monotonic() + RETRY_S
        # Chat's own page reader is always offered: it is the only one that
        # checks the address before it connects.
        self._schemas = [e["schema"] for e in entries.values()] + \
            ([web_search.SCHEMA] if self._stands_in() else []) + \
            ([shopping.SCHEMA] if self._shops() else []) + \
            list(web_tools.FETCH_TOOLS)

    def _shops(self) -> bool:
        return (OWN_SERVER, shopping.NAME) in self.spec

    def _stands_in(self) -> bool:
        """Whether web_search_serper is a tool now: no web_search of the proxy is."""
        return ((OWN_SERVER, web_search.NAME) in self.spec
                and not any(e["tool"] == "web_search" for e in self._entries.values()))

    # -- what runs -----------------------------------------------------------------

    def execute(self, name: str, arguments: str) -> tuple[str, dict]:
        """Run one tool call. Returns (result text for the model, step for the
        UI). Never raises: a refusal, an unavailable server and a failing tool
        are all strings the model can answer with."""
        args = _json_object(arguments)
        server, tool = split_name(name)

        # Not on the list — including everything denied — so it never runs.
        if is_denied(server, tool) or (server, tool) not in self.spec:
            hub_log(f"{name or '(none)'} refused")
            return REFUSED, {"kind": "refused", "label": f"Not allowed: {name}",
                             "ok": False, "reason": "not on the list"}

        entry = self._entries.get(name)
        if entry is None:
            # Allowed, but its server did not answer (or does not offer it).
            self.schemas()
            entry = self._entries.get(name)
        if entry is None:
            reason = self._down.get(server) or "not offered"
            hub_log(f"{name} {reason}")
            return UNAVAILABLE, {"kind": STEP_LABELS.get(tool, _FALLBACK_LABEL)[0],
                                 "label": _label(entry, tool, args), "ok": False,
                                 "reason": reason, **_off(tool)}

        timeout = self.timeout_for(server, tool)
        try:
            result = call_tool(self.url, server, tool, args, timeout)
        except Exception as e:
            reason = error_class(e)
            hub_log(f"{name} {error_detail(e)}")
            if tool == "web_search":        # still there? the next answer asks, and
                self._offered.pop(server, None)     # has the other search if it is not
                self._schemas = None
            if entry["kind"] == "listings":
                log_failed_fetch(name, _site(args), reason)
            return UNAVAILABLE, {"kind": entry["kind"],
                                 "label": _label(entry, tool, args), "ok": False,
                                 "reason": reason, **_off(tool)}

        text = result_text(result)
        hub_log(f"{name} {'tool error' if getattr(result, 'isError', False) else 'ok'}")
        step = {"kind": entry["kind"], "label": _label(entry, tool, args),
                "ok": not getattr(result, "isError", False)}
        if not step["ok"]:
            step["reason"] = "tool error"
            if server in STOPPED and _NO_CONNECTION.search(text):
                step["reason"] = STOPPED[server]
                text = f"{UNAVAILABLE}: {STOPPED[server]}. Do not call it again now."
        failed = _listings_failure(text) if entry["kind"] == "listings" else None
        if failed and step["ok"]:
            step.update(ok=False, reason=failed[1])
            log_failed_fetch(name, failed[0] or _site(args), failed[1])
        if entry["kind"] == "image":
            step["image"] = image_markdown(text)
        if step["ok"] and entry["kind"] == "listings" and _no_listings(text):
            step["label"] += " (0 results)"     # and no host was found in it
        elif step["ok"] and entry["kind"] in ("search", "listings"):
            found = found_hosts(text)
            if found:
                step["found"] = found       # their hosts, and nothing else of a result
        return text, step

    def execute_fetch(self, arguments) -> tuple[str, dict]:
        """Chat's own fetch_url: the address guard is in web_tools."""
        url = str((arguments or {}).get("url") or "").strip()
        host = _host(url)
        label = f"Read: {host}"
        try:
            text = web_tools.fetch_url(url)
        except web_tools.FetchRefused as e:
            log_failed_fetch("fetch_url", e.host or _hostname(url), e.reason)
            return str(e), {"kind": "fetch", "label": label, "ok": False,
                            "reason": e.reason}
        hub_log("fetch_url ok")
        return text, {"kind": "fetch", "label": label, "ok": True}

    def execute_shopping(self, args: dict) -> tuple[str, dict]:
        return self._serper(shopping, args, "Shopping", "Shopping search",
                            lambda key, query: shopping.search(key, query, args.get("country")))

    def execute_web_search(self, args: dict) -> tuple[str, dict]:
        return self._serper(web_search, args, "Searched", "Web search", web_search.search)

    def _serper(self, module, args: dict, label: str, off: str, search) -> tuple[str, dict]:
        """One search by serper.dev, counted before it is made: each is paid for."""
        query = str(args.get("query") or "").strip()
        step = {"kind": "search", "ok": True,
                "label": f"{label}: " + query[:80] + ("…" if len(query) > 80 else "")}
        try:
            if not query:
                raise shopping.Failed("no query")
            key, why = self._serper_key()
            if not key:
                raise shopping.Failed(why or "no key")
            if not self._count():
                raise shopping.Failed("usage could not be counted")
            results = search(key, query)
        except shopping.Failed as e:
            hub_log(f"{module.NAME} {e}")
            return f"{UNAVAILABLE}: {e}", {**step, "ok": False, "reason": str(e),
                                           **({"off": off} if query else {})}
        hub_log(f"{module.NAME} ok")
        found = list(dict.fromkeys(h for r in results for h in [_hostname(r["link"])] if h))
        if found:
            step["found"] = found
        return truncate(module.as_text(results)), step

    def run(self, name: str, arguments: str) -> tuple[str, dict]:
        """The dispatcher the tool loop uses: fetch_url goes to Chat's own
        reader, the two Serper searches to serper.dev, everything else to the proxy."""
        if name == "fetch_url":
            return self.execute_fetch(_json_object(arguments))
        if name == shopping.NAME and self._shops():
            return self.execute_shopping(_json_object(arguments))
        if name == web_search.NAME:
            self.schemas()              # says whether the proxy has a search of its own
            if self._stands_in():
                return self.execute_web_search(_json_object(arguments))
        return self.execute(name, arguments)


def _hostname(url: str) -> str:
    """The host of a URL, or "" when it has none."""
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


def fetch_host(arguments: str) -> str:
    """The host a fetch_url call asks for, or "": what its failures are counted under."""
    return _hostname(str(_json_object(arguments).get("url") or "").strip()).rstrip(".")


def _site(args: dict) -> str:
    """The site a listings call named: a word such as "kijiji", or a host."""
    site = str(args.get("site") or "")
    return _hostname(site) or site.split("/")[0]


def _host(url: str) -> str:
    try:
        from urllib.parse import urlsplit
        return urlsplit(url).hostname or url
    except ValueError:
        return url


def _off(tool: str) -> dict:
    """What marks the step of a web search that could not run: the page warns of it."""
    return {"off": "Web search"} if tool == "web_search" else {}


def _label(entry: dict | None, tool: str, args: dict) -> str:
    """The step's label: "Searched: <query>", "Listings: <site>",
    "Image: <prompt>", "Read: <host>" — the argument it is about, never the
    result."""
    prefix = (entry or {}).get("prefix") or _FALLBACK_LABEL[1]
    arg = (entry or {}).get("arg") or _FALLBACK_LABEL[2]
    value = str(args.get(arg) or "").strip() if arg else ""
    if not value:
        value = tool
    value = value[:80] + ("…" if len(value) > 80 else "")
    return f"{prefix}{value}"


_default: Toolset | None = None


def default_toolset() -> Toolset:
    """The process-wide toolset (the Chat page keeps one per session)."""
    global _default
    if _default is None:
        _default = Toolset()
    return _default