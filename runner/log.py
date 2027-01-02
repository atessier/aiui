"""What the runner says to its log, and the only way it does (rule 8).

A line is a known event with agent ids, counts, durations and known reasons. A value that is
none of these is not written, whoever passes it: no brief, query, listing, address or result
can get out this way. What other libraries log, and tracebacks, are cut off in quiet().
"""
from __future__ import annotations

import logging
import os
import re
import sys
import threading
import warnings

# Why a source, a model call or an agent gave nothing. The run document says it in these
# words too; what a site or a library said is never passed on.
REASONS = frozenset({
    "timeout", "blocked by site", "login needed", "rate limited", "unavailable", "unreadable answer",
    "no listings recognized", "not searched: the search limit of the run was reached",
    "not searched: out of time", "no search for this city", "not active", "no public key", "away",
    "changed meanwhile", "brief unreadable", "target not a positive number", "none running", "no address", "no key", "refused",
    "daily limit of the owner", "limit of the runner", "error", "no models named",
    "unknown kind", "paused: Serper credits", "city not known", "unusable answer", "limit of the run", "broke off", "out of time",
    "the list is empty", "no prices", "its process is gone", "older than the time limit", "over the time limit"})
EVENTS = frozenset({"start", "end", "agent", "source", "model", "skipped", "failed", "waiting for lock", "lock cleared", "stopped", "check",
                    "plan", "search", "searched", "judged", "sealed"})       # the steps of a run (progress.py)
_ID = re.compile(r"[0-9a-f]{32}")
_SITE = re.compile(r"(?:kijiji|web|shopping|canadacomputers|bestbuy_ca|newegg_ca|ebay_ca|staples_ca|costco_ca"
                   r"|facebook_marketplace|bankofcanada|grocery)")
_CLASS = re.compile(r"[A-Z][A-Za-z]{2,40}")
_NAMES = frozenset({"agents", "ran", "skipped", "failed", "ms", "searches", "cached", "found", "new",
                    "dropped", "judged", "model_calls", "trimmed", "unpriced", "agent", "source", "reason", "kind",
                    "plan", "items", "n", "of", "batch", "listings", "results", "retry", "timed_out", "pid", "held_s"})
_WORDS = {"plan": ("made", "reused", "none"), "retry": ("yes", "no"), "timed_out": ("yes", "no")}


def fits(name, value) -> bool:
    if name not in _NAMES:
        return False
    if name == "agent":
        return bool(_ID.fullmatch(str(value)))
    if name == "source":
        return bool(_SITE.fullmatch(str(value)))
    if name == "reason":
        return value in REASONS
    if name == "kind":              # the class of an exception
        return bool(_CLASS.fullmatch(str(value)))
    if name in _WORDS:
        return value in _WORDS[name]
    return type(value) in (int, float)


def say(event: str, **values) -> None:
    if event not in EVENTS:
        event = "failed"
    said = " ".join(f"{k}={round(v) if type(v) is float else str(v).replace(' ', '_')}"
                    if fits(k, v) else "[left out]" for k, v in values.items())
    print(f"[aiui-agents] {event} {said}".rstrip(), flush=True)


def _only_the_kind(kind, *_):
    say("failed", kind=getattr(kind, "__name__", "Error"))


def quiet() -> None:
    """Nothing but say() writes from here on: libraries log addresses and queries, and a
    traceback quotes what the code was working on."""
    os.environ.setdefault("GRPC_VERBOSITY", "NONE")
    logging.disable(logging.CRITICAL)
    warnings.filterwarnings("ignore")
    sys.excepthook = _only_the_kind
    threading.excepthook = lambda args: _only_the_kind(args.exc_type)
    sys.unraisablehook = lambda args: _only_the_kind(args.exc_type)
