"""The searches, through the tools of the MCP proxy, and their cache.

The same query is asked once an hour, whoever's agent asks. What is kept meanwhile is on
the disk, encrypted under a key made from aiui-agent-key, in a file whose name tells nothing.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import secrets
import time
from datetime import datetime
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from runner.config import private

CACHE_S = 3600
PAUSE_FILE = "paid-paused"          # in the cache folder: the day on which no more paid searches are made


class Failed(Exception):
    """The source gave nothing; the message is one of log.REASONS, never the site's words."""


class Paused(Failed):
    """Serper is out of credits, or refuses the key: no paid search for the rest of the day."""

    def __init__(self):
        super().__init__("paused: Serper credits")


# --- the proxy ------------------------------------------------------------------------

def call(url, server, tool, args, timeout) -> list:
    """What a tool of the proxy answers: the JSON of each text block. Raises Failed."""
    import httpx
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async def go():
        async with httpx.AsyncClient(timeout=timeout + 5, trust_env=False) as http, \
                streamable_http_client(f"{url.rstrip('/')}/servers/{server}/mcp", http_client=http) as (r, w, _), \
                ClientSession(r, w) as session:
            await session.initialize()
            return await session.call_tool(tool, args)

    try:
        result = asyncio.run(asyncio.wait_for(go(), timeout))
    except Exception as e:
        raise Failed("timeout" if _timed_out(e) else "unavailable") from None
    if getattr(result, "isError", False):
        raise Failed("unavailable")
    try:
        return [json.loads(b.text) for b in result.content if getattr(b, "text", None)]
    except ValueError:
        raise Failed("unreadable answer") from None


def _timed_out(e) -> bool:
    inside = getattr(e, "exceptions", None)
    return any(map(_timed_out, inside)) if inside else \
        isinstance(e, TimeoutError) or type(e).__name__.endswith("Timeout")


def ads(blocks) -> list:
    """The listings in a fetch_search answer; Failed with why there are none."""
    said = blocks[0] if blocks else None
    if not isinstance(said, dict):
        raise Failed("unreadable answer")
    if isinstance(said.get("ads"), list) and said.get("ok") is not False:
        return said["ads"]
    if said.get("rate_limited"):
        raise Failed("rate limited")
    if said.get("reason") in ("blocked by site", "login needed"):
        raise Failed(said["reason"])
    if said.get("error"):
        raise Failed("unavailable")
    tried = [a for a in said.get("attempts") or [] if isinstance(a, dict)]
    if tried and all("Timeout" in str(a.get("error") or "") for a in tried):
        raise Failed("timeout")
    raise Failed("no listings recognized")


def web(blocks) -> list:
    """The results in a web_search answer: a block for each, or one with all."""
    found = [r for b in blocks for r in (b if isinstance(b, list) else [b]) if isinstance(r, dict)]
    if any(r.get("error") for r in found):
        raise Failed("unavailable")
    return found


def paid(cfg, query) -> list:
    """The offers that serper.dev finds, a paid search, by the chats' own shopping_search: all of the answer,
    where a chat has the first ten. Amazon is one of the sellers. Raises Failed."""
    import shopping
    try:
        key = private(cfg.path("serper_key_file"), "serper_key_file").read_text(encoding="utf-8").strip()
        key.encode("ascii")
    except Exception:               # whatever it was, it may quote the key
        raise Failed("no key") from None
    if not key:
        raise Failed("no key")
    try:
        return shopping.search(key, query, most=None)
    except shopping.NoCredits:
        raise Paused() from None
    except shopping.Failed as e:
        raise Failed({"timeout": "timeout", "401": "refused", "429": "rate limited",
                      "unreadable answer": "unreadable answer"}.get(str(e), "unavailable")) from None
    except Exception:
        raise Failed("unavailable") from None


# --- the cache ----------------------------------------------------------------------------

def clean(folder: Path, clock=time.time) -> None:
    """Remove the searches that are older than an hour. Needs no key."""
    for path in folder.glob("*.search"):
        try:
            if clock() - path.stat().st_mtime >= CACHE_S:
                path.unlink()
        except OSError:
            pass


class Cache:
    def __init__(self, folder: Path, secret: str, clock=time.time):
        self._folder, self._clock, self._paused = folder, clock, None
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._key = HKDF(algorithm=SHA256(), length=32, salt=None,
                         info=b"aiui agent search cache v1").derive(secret.strip().encode())

    def _file(self, what) -> Path:
        return self._folder / (hmac.new(self._key, what, "sha256").hexdigest() + ".search")

    def clean(self) -> None:
        clean(self._folder, self._clock)

    def get(self, what: bytes):
        """What was found, or None."""
        try:
            blob = self._file(what).read_bytes()
            said = json.loads(AESGCM(self._key).decrypt(blob[:12], blob[12:], what))
        except (OSError, InvalidTag, ValueError):
            return None
        return said["found"] if 0 <= self._clock() - said["at"] < CACHE_S else None

    def put(self, what: bytes, found) -> None:
        nonce = secrets.token_bytes(12)
        text = json.dumps({"at": self._clock(), "found": found}).encode()
        path = self._file(what)
        part = path.with_suffix(".part")
        fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(nonce + AESGCM(self._key).encrypt(nonce, text, what))
        os.replace(part, path)


    # --- whether paid searches are paused: by day, here, for all agents and every start of the runner

    def _today(self) -> str:
        return datetime.fromtimestamp(self._clock()).date().isoformat()

    def pause(self) -> None:
        self._paused = self._today()
        try:
            (self._folder / PAUSE_FILE).write_text(self._paused, encoding="utf-8")
        except OSError:
            pass                    # then for this start only

    def paused(self) -> bool:
        try:
            said = (self._folder / PAUSE_FILE).read_text(encoding="utf-8").strip()
        except (OSError, ValueError):
            said = None
        return self._today() in (said, self._paused)


class Searcher:
    """`search()` for all agents of one start of the runner."""

    def __init__(self, cfg, cache: Cache, ask=call, paid=paid):
        self._cfg, self._cache, self._ask, self._paid = cfg, cache, ask, paid

    def request(self, site, query, hub):
        """(server, tool, arguments) for this site. Failed if it has no search for the city."""
        if site == "web":
            return "safe-web", "web_search", {"query": f"{query} for sale Canada", "max_results": 20}
        if site == "shopping":
            if not self._cfg.serper_key_file:
                raise Failed("no key")
            return "aiui", "shopping_search", {"query": query}
        args = {"site": site, "query": query}
        if site in ("kijiji", "facebook_marketplace"):
            if not hub:
                raise Failed("no search for this city")
            args["location"] = hub["kijiji" if site == "kijiji" else "facebook"]
        if site == "kijiji":
            args["category"] = "buy-sell"
        return "universal_fetch", "fetch_search", args

    def ask(self, server, tool, args, within) -> list:
        """What a tool answers now: not kept, as the grocery dataset is on this machine. Raises Failed."""
        return self._ask(self._cfg.mcp_url, server, tool, args, within)

    def cached(self, request):
        return self._cache.get(json.dumps(request, sort_keys=True).encode())

    def paused(self) -> bool:
        """Whether no paid search is to be made any more today."""
        return self._cache.paused()

    def search(self, request, within=float("inf")) -> list:
        """Ask the site, for no longer than `within` seconds, and keep what it gives. A failure is not kept.
        Raises Failed."""
        server, tool, args = request
        if server == "aiui":
            try:
                found = self._paid(self._cfg, args["query"])
            except Paused:
                self._cache.pause()
                raise
        else:
            blocks = self._ask(self._cfg.mcp_url, server, tool, args, min(self._cfg.search_timeout_s, within))
            found = web(blocks) if tool == "web_search" else ads(blocks)
        self._cache.put(json.dumps(request, sort_keys=True).encode(), found)
        return found
