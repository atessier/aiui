"""A stand-in for the runner on the rig: no searching, made-up finds, but sealed, stored and
remembered as AGENTS-CRYPTO.md section 8 says. For the tests and tools/agents_demo.py, over
the in-memory Firestore only."""
import uuid
from datetime import datetime, timedelta, timezone

import agent_format

FINDS = [
    {"group": "match", "title": "RTX 4060 Ti 16 GB, like new", "price": 380.0, "source": "Kijiji",
     "reasons": ["Under the target of $400", "12 km away"], "link": "https://example.com/ad/1001",
     "dropped_from": 430.0},
    {"group": "match", "title": "Carte graphique 4060 Ti 16 Go, état neuf 👍", "price": 395.5,
     "source": "Shopping search", "reasons": ["Under the target of $400"],
     "link": "https://example.com/ad/1002", "dropped_from": None},
    {"group": "partial", "title": "RTX 4060 Ti (memory not said)", "price": 340.0, "source": "Kijiji",
     "reasons": ["Right model", "The listing does not say 8 or 16 GB"],
     "caveat": "8 GB versions exist", "link": "https://example.com/ad/1003", "dropped_from": None},
    {"group": "bundle", "title": "Gaming PC, Ryzen 5 with a 4060 Ti 16 GB", "price": 760.0,
     "source": "Web", "reasons": ["Under the ceiling of $800", "Contains the card"],
     "link": "https://example.com/ad/1004", "dropped_from": None},
]
SOURCES = [{"source": "kijiji", "ok": True, "error": None, "found": 2},
           {"source": "shopping", "ok": True, "error": None, "found": 1},
           {"source": "web", "ok": False, "error": "blocked by site", "found": 0}]
SEARCHED = [{"source": s, "query": q, "item": i} for s, q, i in (
    ("kijiji", "RTX 4060 Ti", "RTX 4060 Ti 16 GB"), ("shopping", "RTX 4060 Ti 16GB", "RTX 4060 Ti 16 GB"), ("web", "RTX 4070", "RTX 4070"))]
USD = {"rate": 1.4394, "date": "2026-12-29"}
FUNNEL = {"found": 84, "above": 480.0, "below": None, "counts": {"seen": 17, "not_acceptable": 31, "above": 22, "no_price": 13, "match": 1},
          "sellers": [{"seller": "Amazon CA", "found": 1, "counts": {"above": 1}}]}
NO_PRICE = {"group": "unpriced", "title": "RTX 4060 Ti 16 GB, ask me", "price": None, "source": "Kijiji",
            "reasons": ["No price was found"], "link": "https://example.com/ad/1005", "dropped_from": None}
PLAN = {"broad": ["RTX 16GB"], "queries": {"kijiji": ["RTX 4060 Ti"], "shopping": ["RTX 4060 Ti 16GB"], "web": ["RTX 4060 Ti 16GB"]},
        "items": ["RTX 4060 Ti 16 GB", "RTX 4070"], "must": ["16 GB"], "exclude": ["laptop"],
        "bundle": "a gaming PC that has the card"}


def run(client, keys, agent_id, finds=FINDS, sources=SOURCES, now=None):
    """One run of this agent. Returns the ids of its results, or a word: why it did not run."""
    now = now or datetime.now(timezone.utc)
    ref = client.collection("aiui_agents").document(agent_id)
    agent = ref.get().to_dict()
    if not agent or agent["status"] != "active":
        return "not active"
    owner = agent["owner"]
    profile = client.collection("users").document(owner).get().to_dict() or {}
    public = profile.get("agent_results_key")
    if not public:
        return "no public key"
    if agent_format.is_away(profile.get("agents_unlocked_at"), now):
        ref.update({"status": "away"})
        return "away"
    brief = keys.open_brief(owner, agent_id, agent["brief"])        # what it would search with
    ref.update({"last_run_at": now.isoformat(), "run_requested_at": None, "plan": keys.seal_plan(
        owner, agent_id, {"of": keys.brief_mark(owner, agent_id, brief), "plan": PLAN, "basic": None, "at": {"kijiji": []}})})

    def put(part, kind, at, content, **more):
        doc = uuid.uuid4().hex
        ref.collection(part).document(doc).set({
            "owner": owner, "created_at": at.isoformat(), "kid": public["kid"], **more,
            "sealed": agent_format.seal(public["key"], agent_format.payload(
                kind, owner, agent_id, doc, content))})
        return doc

    ids = []
    for n, find in enumerate(finds):
        mark = keys.fingerprint(owner, agent_id, find["source"], find["link"])
        priced = find["group"] != agent_format.UNPRICED
        ids.append(put("results", "result", now - timedelta(seconds=n),
                       {"first_seen": now.date().isoformat(), "prints": [mark], "item": PLAN["items"][0], **find}, unread=priced,
                       **({"run_at": now.isoformat()} if priced else {})))
        ref.collection("memory").document(mark).set({"owner": owner, "price": find["price"]})
    put("runs", "run", now, {"sources": sources, "searched": SEARCHED, "funnel": FUNNEL, "usd": USD})
    old = ref.collection("results").order_by("created_at", direction="DESCENDING").stream()
    for doc in list(old)[agent_format.RESULTS_KEPT:]:
        doc.reference.delete()
    return ids
