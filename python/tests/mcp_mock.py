"""The mock MCP proxy the aiui tests drive.

Real MCP servers (the `mcp` package's FastMCP), mounted at
`/servers/<name>/mcp` the way mcp-proxy mounts them, served by uvicorn on
127.0.0.1 with an ephemeral port — so nothing real is reached and no fixed
port is taken. Every tool the proxy serves is appended to `CALLS` as
(server, tool, arguments), which is how the tests prove the negative: a
denied or unlisted tool is not only left out of the list Chat sends, it never
runs.

Servers, and what each is for:

    safe-web         web_search (listed) + web_url_read (denied)
    universal_fetch  fetch_search (listed) + fetch_details (denied)
    sd-image-async   generate_image — returns the markdown line for a picture
    sd-image-hq      generate_image — fails the way the real one does when its
                     sd-server is stopped
    ddg-search       search + fetch_content — the whole server is denied
    catalog          list_ok (listed in the narrow spec) + not_listed (never listed)
    slowpoke         sleepy — takes longer than the caller's timeout
    big              wall — a ~100 kB answer, for the truncation test

Run with `start_proxy()`; it stops itself when the test ends.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from contextlib import asynccontextmanager, AsyncExitStack

import uvicorn
from mcp.server.fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.routing import Mount

# What the proxy served, in order: (server, tool, arguments).
CALLS: list[tuple] = []


def _record(server: str, tool: str, args: dict) -> None:
    CALLS.append((server, tool, args))


def build_servers() -> dict[str, FastMCP]:
    """One FastMCP per server name, tools wired to record what they were asked."""
    servers: dict[str, FastMCP] = {}

    def make(name):
        srv = FastMCP(name, stateless_http=True)
        servers[name] = srv
        return srv

    srv = make("safe-web")

    def web_search(query: str) -> str:
        """Search the web. To read a result, follow up with `web_url_read`."""
        _record("safe-web", "web_search", {"query": query})
        return json.dumps([{"title": "M3.ca", "url": "https://m3.ca",
                           "content": "-4C, snow"}])

    def web_url_read(url: str) -> str:
        """Read a page. Denied by aiui whatever the list says."""
        _record("safe-web", "web_url_read", {"url": url})
        return "the page says 42"

    srv.tool()(web_search)
    srv.tool()(web_url_read)

    fetch = make("universal_fetch")

    def fetch_search(site: str, query: str) -> str:
        """Parsed listings for one site."""
        _record("universal_fetch", "fetch_search", {"site": site, "query": query})
        return json.dumps([{"title": "2-bedroom", "price": "1 800", "url": "https://x/1"}])

    def fetch_details(url: str) -> str:
        """One listing. Denied by aiui."""
        _record("universal_fetch", "fetch_details", {"url": url})
        return "details"

    fetch.tool()(fetch_search)
    fetch.tool()(fetch_details)

    image = make("sd-image-async")

    def generate_image(prompt: str, width: int = 512, height: int = 512) -> str:
        """Make a picture; the markdown line is what the page renders."""
        _record("sd-image-async", "generate_image", {"prompt": prompt})
        return (f"Here it is:\n\n![{prompt}]"
                "(http://127.0.0.1:8092/generated/test-picture.png)\n")

    image.tool()(generate_image)

    hq = make("sd-image-hq")

    def generate_image_hq(prompt: str) -> str:
        """The slow picture; its sd-server is not running."""
        _record("sd-image-hq", "generate_image", {"prompt": prompt})
        import httpx
        raise httpx.ConnectError("All connection attempts failed")

    hq.tool(name="generate_image")(generate_image_hq)

    ddg = make("ddg-search")

    def search(query: str) -> str:
        """DuckDuckGo — the whole server is denied by aiui."""
        _record("ddg-search", "search", {"query": query})
        return "ddg results"

    def fetch_content(url: str) -> str:
        """Denied by name as well as by server."""
        _record("ddg-search", "fetch_content", {"url": url})
        return "content"

    ddg.tool()(search)
    ddg.tool()(fetch_content)

    catalog = make("catalog")

    def list_ok() -> str:
        """Listed in the narrow spec, and offered."""
        _record("catalog", "list_ok", {})
        return "listed"

    def not_listed() -> str:
        """Served by the proxy, missing from the list: never sent, never run."""
        _record("catalog", "not_listed", {})
        return "should never come back"

    catalog.tool()(list_ok)
    catalog.tool()(not_listed)

    slow = make("slowpoke")

    async def sleepy(seconds: int) -> str:
        """Takes longer than the caller's timeout."""
        _record("slowpoke", "sleepy", {"seconds": seconds})
        await asyncio.sleep(seconds)        # the other servers keep answering
        return "too late"

    slow.tool()(sleepy)

    big = make("big")

    def wall() -> str:
        """A very long answer, for the truncation test."""
        _record("big", "wall", {})
        return "word " * 20000                     # ~100 kB
    big.tool()(wall)

    return servers


class Proxy:
    """A running mock proxy: `.url` is the base URL, `.stop()` shuts it down."""

    def __init__(self, servers: dict[str, FastMCP]):
        self.names = list(servers)
        apps = [s.streamable_http_app() for s in servers.values()]

        @asynccontextmanager
        async def lifespan(app):
            # Each mounted server needs its own task group started.
            async with AsyncExitStack() as stack:
                for a in apps:
                    await stack.enter_async_context(a.router.lifespan_context(a))
                yield

        self.app = Starlette(routes=[Mount(f"/servers/{name}", a)
                                     for name, a in zip(self.names, apps)],
                             lifespan=lifespan)
        self.server = uvicorn.Server(uvicorn.Config(self.app, host="127.0.0.1",
                                                    port=0, log_level="error"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 30
        while not self.server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        if not self.server.started:
            raise RuntimeError("the mock proxy did not start")
        self.url = f"http://127.0.0.1:{self.server.servers[0].sockets[0].getsockname()[1]}"

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


def start_proxy() -> Proxy:
    """Start one mock proxy with every server above; CALLS is emptied first."""
    CALLS.clear()
    return Proxy(build_servers())


def served() -> list[tuple]:
    """The (server, tool) pairs the proxy ran, in order."""
    return [(s, t) for s, t, _ in CALLS]