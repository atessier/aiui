"""What the page and the runner on the rig agree on: how a deal finder agent's brief,
fingerprints and results are written (AGENTS-CRYPTO.md).

Needs `cryptography`, places.py and schedules.py only, no Streamlit and no Firestore, so the runner can use it as it is.
Nothing here opens a result: that takes the owner's private key, which only their browser
works out (agents_browser.js).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
from datetime import datetime, timedelta, timezone

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

import places
import schedules

VERSION = 1
SECRET_MIN = 16                 # characters
NONCE_BYTES = 12
BRIEF_INFO = b"aiui agent brief v1"
MEMORY_INFO = b"aiui agent memory v1"
ACCOUNT_INFO = b"aiui agent account v1"

SOURCES = {"kijiji": "Kijiji", "facebook": "Facebook Marketplace", "shopping": "Shopping search", "web": "Web"}
PICKUP_SOURCES = ("kijiji", "facebook")            # the others are for what ships
DELIVERY = {"both": "Pickup or shipped", "pickup": "Pickup only", "shipped": "Shipped only"}
SHIPS_FROM = {"ca": "Canada", "us": "Canada or US", "any": "Anywhere"}
PLAN_VERSION = 3                # another one has every plan made again, by the rules there are then
BRIEF_VERSION = 2               # `v` of a brief: 2 since v1.0.10, where Facebook is a source of its own
# What a brief of before v1.0.9 does not say.
BRIEF_DEFAULTS = {"delivery": "both", "ships_from": "ca", "stretch": 20.0}
GROUPS = ("match", "partial", "bundle")
UNPRICED = "unpriced"           # a result whose price could not be read: in none of them, and never counted as new
# Where a listing that was found went, in the order in which the reasons are looked at: each counts under one.
FUNNEL = ("seen", "hidden", "shop", "no_price_amazon", "no_price", "no_price_web", "above", "below", "outside", "seller", "condition",
          "not_acceptable", "duplicate", "later", *GROUPS)
DEAL_FINDER = "deal_finder"
GROCERY = "grocery_planner"          # grocery.py
KINDS = {DEAL_FINDER: "Deal finder", GROCERY: "Grocery planner"}    # `kind` of an agent, and the page's word for it
# What is searched, one or more for each of SOURCES, and its name
SITES = {"kijiji": "Kijiji", "web": "Web", "canadacomputers": "Canada Computers",
         "bestbuy_ca": "Best Buy", "newegg_ca": "Newegg", "ebay_ca": "eBay", "staples_ca": "Staples",
         "costco_ca": "Costco", "shopping": "Shopping search", "facebook_marketplace": "Facebook Marketplace",
         "grocery": "Grocery prices"}
RUNNER_DOC = ("aiui_runner", "state")       # collection and id of what the runner says of itself, in clear (runner/run.py)
NAME_MAX = 60
RESULTS_KEPT = 200              # an agent's newest
AWAY_AFTER = timedelta(days=30)     # without an unlock


def asked(delivery: str, sources=SOURCES) -> list[str]:
    """Those of these sources that this delivery is for. The others stay in the brief, and are not searched."""
    return [s for s in sources if delivery == "both" or (s in PICKUP_SOURCES) == (delivery == "pickup")]


class Unreadable(Exception):
    """A brief or an address that this secret does not open."""


def bound(*parts) -> bytes:
    """What a ciphertext or fingerprint belongs to; as JSON, so that no two lists of
    parts read the same."""
    return json.dumps(parts).encode()


class Keys:
    """The keys made out of the secret aiui-agent-key."""

    def __init__(self, secret: str):
        value = secret.strip().encode()
        if len(value) < SECRET_MIN:
            raise ValueError(f"the agent key is shorter than {SECRET_MIN} characters")
        self._brief, self._memory, self._account = (
            HKDF(algorithm=SHA256(), length=32, salt=None, info=info).derive(value)
            for info in (BRIEF_INFO, MEMORY_INFO, ACCOUNT_INFO))
        self.kid = hashlib.sha256(b"kid\0" + self._brief).hexdigest()[:16]

    def _seal(self, key: bytes, name: str, owner: str, agent: str, content) -> dict:
        nonce = secrets.token_bytes(NONCE_BYTES)
        text = json.dumps(content, ensure_ascii=False).encode("utf-8", "surrogatepass")
        return {"v": VERSION, "kid": self.kid, "data": nonce + AESGCM(key).encrypt(
            nonce, text, bound(name, VERSION, owner, agent))}

    def _open(self, key: bytes, name: str, owner: str, agent: str, enc):
        try:
            if enc["v"] != VERSION:
                raise Unreadable()
            blob = bytes(enc["data"])
            return json.loads(AESGCM(key).decrypt(
                blob[:NONCE_BYTES], blob[NONCE_BYTES:], bound(name, VERSION, owner, agent)))
        except (InvalidTag, KeyError, TypeError, ValueError):
            raise Unreadable() from None

    def seal_brief(self, owner: str, agent: str, brief: dict) -> dict:
        return self._seal(self._brief, "brief", owner, agent, brief)

    def open_brief(self, owner: str, agent: str, enc: dict) -> dict:
        return self._open(self._brief, "brief", owner, agent, enc)

    def seal_name(self, owner: str, agent: str, name: str) -> dict:
        """The agent's name: it can tell what somebody looks for, as the brief does."""
        return self._seal(self._brief, "name", owner, agent, name)

    def open_name(self, owner: str, agent: str, enc: dict) -> str:
        return self._open(self._brief, "name", owner, agent, enc)

    def seal_schedule(self, owner: str, agent: str, schedule: dict) -> dict:
        """schedules.py; its time zone tells where somebody lives, about."""
        return self._seal(self._brief, "schedule", owner, agent, schedule)

    def open_schedule(self, owner: str, agent: str, enc: dict) -> dict:
        return self._open(self._brief, "schedule", owner, agent, enc)

    def brief_mark(self, owner: str, agent: str, brief: dict) -> str:
        """Changes when a plan made from this brief is no longer its plan: with anything the model
        is told, which is all but the city and the distance."""
        said = {**BRIEF_DEFAULTS, **brief}
        return hmac.new(self._memory, bound("plan of", PLAN_VERSION, owner, agent, said["what"], sorted(asked(said["delivery"], said["sources"])), [
            said.get(k) for k in ("target", "minimum", "stretch", "multiple", "delivery", "ships_from")]),
            "sha256").hexdigest()

    def seal_plan(self, owner: str, agent: str, state: dict) -> dict:
        """What the runner made of the brief: {of: brief_mark(), plan (runner/plan.py) or None,
        basic: why the last run used no model, or None, at: {site: the queries for single items that it
        was asked, since it was last asked for all}}."""
        return self._seal(self._brief, "plan", owner, agent, state)

    def open_plan(self, owner: str, agent: str, enc: dict) -> dict:
        return self._open(self._brief, "plan", owner, agent, enc)

    def seal_verdict(self, owner: str, agent: str, fingerprint: str, of: str, group: str) -> dict:
        """What the model said a listing is, for the plan `of` a brief, so that it is not asked again."""
        return self._seal(self._brief, "verdict", owner, agent, [fingerprint, of, group])

    def open_verdict(self, owner: str, agent: str, fingerprint: str, enc: dict) -> tuple[str, str]:
        """(of, group)"""
        said = self._open(self._brief, "verdict", owner, agent, enc)
        if said[0] != fingerprint:
            raise Unreadable()
        return said[1], said[2]

    def seal_account(self, owner: str, agent: str, address: str) -> dict:
        """The owner's address, for the runner to tell the gateway whose tokens it spends.
        In lower case, as the chats send it: another case would be another person there."""
        return self._seal(self._account, "account", owner, agent, address.strip().lower())

    def open_account(self, owner: str, agent: str, enc: dict) -> str:
        return self._open(self._account, "account", owner, agent, enc)

    def fingerprint(self, owner: str, agent: str, site: str, listing: str) -> str:
        """The id of a listing in the agent's memory. Under a key, because listing ids are
        public numbers: a plain hash is undone by trying them all."""
        return hmac.new(self._memory, bound("listing", VERSION, owner, agent, site, listing),
                        "sha256").hexdigest()


def first_name(what: str) -> str:
    """A name out of a brief: its first line, as far as a name goes."""
    line = next((x for x in str(what or "").splitlines() if x.strip()), "")
    return " ".join(line.split())[:NAME_MAX].strip()


def brought_up(keys: Keys, owner: str, agent: str, fields: dict, brief: dict) -> tuple[dict, dict]:
    """(what an agent of an earlier version lacks, to be saved with it; its brief as it is then).
    v1.0.8 brought the kind and the name, v1.0.9 the delivery, the stretch and the schedule, v1.0.10
    Facebook Marketplace as a source, which was searched with "Shopping search" until then. Another kind of agent has no
    earlier version."""
    more, was = {}, brief
    if fields.get("kind") not in (None, DEAL_FINDER):
        return more, brief
    if not fields.get("kind"):
        more["kind"] = DEAL_FINDER
    if not fields.get("name"):
        more["name"] = keys.seal_name(owner, agent, first_name(brief["what"]))
    if "delivery" not in brief:
        city = brief.get("city") or ""          # one that is not known is kept, for the card to ask about
        brief = {**BRIEF_DEFAULTS, **brief, "city": places.city(city) or city}
        more["settings_notice"] = True          # until the owner saves the agent
    if brief.get("v") != BRIEF_VERSION:
        had = brief["sources"]
        brief = {**brief, "v": BRIEF_VERSION,
                 "sources": [s for s in SOURCES if s in had or s == "facebook" and "shopping" in had]}
    if brief != was:
        more["brief"] = keys.seal_brief(owner, agent, brief)
    if not fields.get("schedule"):
        more["schedule"] = keys.seal_schedule(owner, agent, schedules.DEFAULT)
        if not fields.get("next_run_at"):
            last, now = fields.get("last_run_at"), datetime.now(timezone.utc)
            more["next_run_at"] = (schedules.next_run(schedules.DEFAULT, datetime.fromisoformat(last))
                                   if last else now).isoformat()
    return more, brief


def public_key(raw: bytes) -> dict:
    """An owner's public key as `users/<owner>.agent_results_key` holds it."""
    if len(raw) != 32:
        raise ValueError("not an X25519 public key")
    return {"v": VERSION, "kid": key_id(raw), "key": raw,
            "created_at": datetime.now(timezone.utc).isoformat()}


def key_id(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()[:16]


def payload(kind: str, owner: str, agent: str, doc_id: str, content: dict) -> bytes:
    """What goes into the sealed box: the place it is for, then the content. The browser
    refuses it anywhere else.

    "result": {group (one of GROUPS, or UNPRICED), title, price (CAD or None), source, reasons [text], caveat (of the item
               of the plan that it is, if that has one), link, approx (true if converted from US dollars,
               and then usd_rate {rate, date (of the Bank of Canada's rate; None: the config's)}),
               first_seen (ISO date; None for a lower price), dropped_from (the price before,
               or None), prints [fingerprint] (of the listing, and of the same thing at other sellers: what the browser says
               when its owner hides it), item (of the plan that it is, or None)}
    "run":    {sources: [{source, ok, error (text or None), found (a number)}],
               model (its id, or None), model_calls (a number), notes [text],
               searched [{source, query, item (or None), retry_of (the query that found nothing before it, if any)}], order [{item, price (the model's estimate, or
               None)}]: what each source was asked, and the plan's items in the order they are searched,
               usd {rate, date}, as usd_rate of a result: what US dollars were converted with,
               funnel {found, above, below (the price limits), counts {one of FUNNEL: how many}}, whose counts add up
               to found, and, if Shopping search found any, sellers [{seller, found, counts}]: the same of its offers by seller}
    Of a grocery planner a "result" is {group "week", ...} and a "headline", whose id is the agent's, {stores, total, budget,
    missing}: runner/grocery.py says what is in them.
    A "hide" is the owner's reason for hiding a result, {why, pad}, under the id of that result. Only the browser seals it."""
    if kind not in ("result", "run", "headline"):
        raise ValueError(f"no such kind: {kind}")
    return json.dumps({"v": VERSION, "kind": kind, "owner": owner, "agent": agent, "id": doc_id,
                       "content": content}, ensure_ascii=False).encode("utf-8", "replace")


def seal(public: bytes, data: bytes) -> bytes:
    """For the runner: `data` for who has the private key, and nobody else, us included.
    Needs PyNaCl, which the app itself does not have."""
    from nacl.public import PublicKey, SealedBox
    return SealedBox(PublicKey(bytes(public))).encrypt(data)


def is_away(unlocked_at: str | None, now: datetime | None = None) -> bool:
    """Whether the owner has not unlocked for so long that their agents stop."""
    if not unlocked_at:
        return True
    return (now or datetime.now(timezone.utc)) - datetime.fromisoformat(unlocked_at) > AWAY_AFTER


def b64(raw: bytes) -> str:
    return base64.b64encode(bytes(raw)).decode()
