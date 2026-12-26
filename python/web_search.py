"""Chat's web_search_serper: a web search by serper.dev, for when the MCP proxy has none.

Like shopping_search it runs here, with the same key (session_store.get_serper_key), when
the allowlist names it: `aiui:web_search_serper`. It is offered only while no `web_search`
of the proxy is (mcp_tools): that one is the rig's own, and this one is paid for.

Nothing here logs or repeats the query, the key or what the service answered. `_post` is
the seam the tests replace.
"""
from __future__ import annotations

import json

import requests

import shopping

URL = "https://google.serper.dev/search"
MAX_RESULTS = 8

NAME = "web_search_serper"
SCHEMA = {"type": "function", "function": {
    "name": NAME,
    "description": "Search the web. Returns title, snippet and link for each result: open a "
                   "page with fetch_url to read it. At most 3 calls per answer.",
    "parameters": {
        "type": "object",
        "properties": {"query": {"type": "string", "description": "What to search for."}},
        "required": ["query"],
    },
}}


def _post(key: str, body: dict):
    return shopping.post(URL, key, body)


def search(key: str, query: str) -> list[dict]:
    """The results, [{title, snippet, link}], the service's quick answer first when it
    gives one. Raises shopping.Failed."""
    said = shopping.answer(_post, key, {"q": query[:shopping.QUERY_MAX], "num": MAX_RESULTS})
    listed = said.get("organic")
    found = [_result(r) for r in (listed if isinstance(listed, list) else [])
             if isinstance(r, dict) and r.get("title")][:MAX_RESULTS]
    box = said.get("answerBox")
    if isinstance(box, dict) and (box.get("answer") or box.get("snippet")):
        found.insert(0, {**_result(box), "snippet": str(box.get("answer") or box["snippet"])})
    return found


def _result(r: dict) -> dict:
    link = str(r.get("link") or "")
    return {"title": str(r.get("title") or ""), "snippet": str(r.get("snippet") or ""),
            "link": link if link.startswith(("https://", "http://")) else ""}


def as_text(results: list[dict]) -> str:
    return json.dumps(results, ensure_ascii=False) if results else "No results were found."
