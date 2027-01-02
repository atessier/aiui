"""Chat's shopping_search: what a product costs and who sells it, from serper.dev.

It runs here and not behind the rig's MCP proxy because the key is here
(session_store.get_serper_key). It is offered when the
allowlist names it, `aiui:shopping_search`, beside web_search (mcp_tools).

Nothing here logs or repeats the query, the key or what the service answered. `_post` is
the seam the tests replace.
"""
from __future__ import annotations

import json
import re

import requests

URL = "https://google.serper.dev/shopping"
TIMEOUT = 15
MAX_RESULTS = 10
QUERY_MAX = 400
COUNTRY = "ca"                  # as fetch_search, whose sites are searched from Montreal

NAME = "shopping_search"
FIRST = ("For a question about a price or where to buy something, call "
         f"{NAME} first, before web_search or fetch_url; at most 2 calls per answer.")
SCHEMA = {"type": "function", "function": {
    "name": NAME,
    "description": "Search shops for a product. Returns title, price, currency, seller, link "
                   "and, when known, rating (of 5) and delivery for each offer. Use it first for any question about a price.",
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "The product, as one would type it."},
            "country": {"type": "string",
                        "description": "Two-letter code of the country to shop in "
                                       f'(default "{COUNTRY}").'},
        },
        "required": ["query"],
    },
}}

# What a price is marked with; a bare "$" is the dollar of the country asked for.
_MARKS = {"US$": "USD", "CA$": "CAD", "C$": "CAD", "A$": "AUD", "AU$": "AUD", "NZ$": "NZD",
          "HK$": "HKD", "S$": "SGD", "R$": "BRL", "MX$": "MXN", "€": "EUR", "£": "GBP",
          "₹": "INR", "₩": "KRW"}
_DOLLARS = {"us": "USD", "ca": "CAD", "au": "AUD", "nz": "NZD", "hk": "HKD", "sg": "SGD",
            "mx": "MXN"}
_NUMBER = re.compile(r"\d(?:[\d.,'\s]*\d)?")


class Failed(Exception):
    """The search did not work; the message is a word or two, for the step and the log."""


class NoCredits(Failed):
    """The same, as the account may make no more searches: it is out of credits, or was refused."""


def price_of(text, country: str = COUNTRY) -> tuple[float | str | None, str]:
    """(price, currency) of a price as a shop writes it: "$1,299.00", "1 299,00 $",
    "US$20". What is more than one amount ("$20/mo", "$5 to $9") stays as it is
    written, so that nobody takes a part of it for the price."""
    if isinstance(text, (int, float)) and not isinstance(text, bool):
        return float(text), ""
    text = " ".join(str(text or "").split())
    if not text:
        return None, ""
    found = _NUMBER.search(text)
    if not found:
        return text, ""
    mark = (text[:found.start()] + text[found.end():]).strip()
    code = mark.upper().replace(" ", "")
    if code == "$":
        currency = _DOLLARS.get(country, "")
    elif re.fullmatch(r"\$?[A-Z]{3}\$?", code):         # "CAD", "$ CAD"
        currency = code.strip("$")
    else:
        currency = _MARKS.get(code, "")
    if not currency and code not in ("", "$"):
        return text, ""
    number = re.sub(r"[\s']", "", found.group())
    # the last mark is a decimal one when one or two digits follow, and it is not a repeat
    tail = re.search(r"[.,](\d{1,2})$", number)
    whole = re.sub(r"[.,]", "", number[:tail.start()] if tail else number)
    return float(f"{whole}.{tail.group(1) if tail else 0}"), currency


def post(url: str, key: str, body: dict):
    # a redirect is not followed: the key would go with it
    return requests.post(url, headers={"X-API-KEY": key}, json=body, timeout=TIMEOUT,
                         allow_redirects=False)


def _post(key: str, body: dict):
    return post(URL, key, body)


def answer(send, key: str, body: dict) -> dict:
    """What serper.dev says to `body`, sent by `send`. Raises Failed."""
    try:
        reply = send(key, body)
    except requests.Timeout:
        raise Failed("timeout") from None
    except requests.RequestException:
        raise Failed("connection failed") from None
    if reply.status_code != 200:
        raise (NoCredits if _no_credits(reply) else Failed)(str(reply.status_code))
    try:
        said = reply.json()
    except ValueError:
        said = None
    if not isinstance(said, dict):
        raise Failed("unreadable answer")
    return said


def _no_credits(reply) -> bool:
    """402 or 403, or another refusal that names the credits: what it says is looked at here, and not kept."""
    if reply.status_code in (402, 403):
        return True
    try:
        said = reply.json()
    except ValueError:
        return False
    return 400 <= reply.status_code < 500 and isinstance(said, dict) and "credit" in str(said.get("message") or said.get("error")).lower()


def search(key: str, query: str, country: str = "", most: int | None = MAX_RESULTS) -> list[dict]:
    """The offers, [{title, price, currency, seller, link}] and the rating and delivery
    of those that have them. `most` of them; None for all that the service gives when it is not
    told how many. Raises Failed.

    An item of the service has title, source, link, price, delivery, rating, ratingCount,
    imageUrl, productId and position (seen live, 2026-12-26). It has no currency: that
    is read from the price."""
    query = str(query or "").strip()[:QUERY_MAX]
    if not query:
        raise Failed("no query")
    country = str(country or "").strip().lower()
    if not re.fullmatch(r"[a-z]{2}", country):
        country = COUNTRY
    listed = answer(_post, key, {"q": query, "gl": country, **({"num": most} if most else {})}).get("shopping")
    offers = []
    for item in listed if isinstance(listed, list) else []:
        if not isinstance(item, dict) or not item.get("title"):
            continue
        price, currency = price_of(item.get("price"), country)
        link = str(item.get("link") or "")
        offers.append({"title": str(item["title"]), "price": price, "currency": currency,
                       "seller": str(item.get("source") or ""),
                       "link": link if link.startswith(("https://", "http://")) else "",
                       **{k: item[k] for k in ("rating", "delivery")
                          if isinstance(item.get(k), (str, int, float)) and item[k]}})
    return offers[:most]


def as_text(offers: list[dict]) -> str:
    return json.dumps(offers, ensure_ascii=False) if offers else "No offers were found."
