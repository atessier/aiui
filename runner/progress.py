"""How far the run of one agent is: a line in the log for each step, and the step it is at in the run's own
document, for the card. Neither says anything of what the run is about.

A step has its name, a source, numbers and durations, and log.py lets nothing else through (rule 8). While a run goes on its
document has them in clear; the sealed report takes their place at the end (runner/run.py).
"""
from __future__ import annotations

import threading
import time

import runner.log as log

EVERY_S = 3.0                       # from one write to the next, at least
_CLOSE_S = 10.0                     # how long the end of a run waits for a write that is under way


def yes(value) -> str:
    return "yes" if value else "no"


class Progress:
    """The steps of one run, as they begin and end. `ref`: the document of the run; `now` gives the time."""

    def __init__(self, agent_id, ref=None, now=None):
        self._agent, self._ref, self._now = agent_id, ref, now
        self._last, self._new, self._closed = None, threading.Event(), threading.Event()
        # Writes are made beside the run: a slow one does not hold it up, and of the steps that came
        # meanwhile only the last is written.
        self._thread = threading.Thread(target=self._write, daemon=True)
        if ref is not None:
            self._thread.start()

    # --- the document -----------------------------------------------------------------------

    def _at(self, step, **values):
        self._last = {"step": step, **{k: v for k, v in values.items() if log.fits(k, v)}}
        self._new.set()

    def _write(self):
        failed = False
        while True:
            self._new.wait()
            self._new.clear()
            said = self._last
            if said is not None:
                try:
                    self._ref.update({"progress": said, "progress_at": self._now().isoformat()})
                except Exception as e:      # the run goes on without it; an agent that was deleted has none
                    if not failed:
                        log.say("failed", agent=self._agent, kind=type(e).__name__)
                    failed = True
            if self._closed.wait(EVERY_S):
                return

    def close(self) -> None:
        """No write after this one returns: what comes now takes the document's place."""
        self._closed.set()
        self._new.set()
        if self._thread.is_alive():
            self._thread.join(_CLOSE_S)

    # --- the steps ------------------------------------------------------------------------------

    def planning(self) -> None:
        self._at("plan")

    def plan(self, how, items, began) -> None:
        """`how`: made, reused or none (no model made one that can be used)."""
        self._ended("plan", began, plan=how, items=items)

    def search(self, source, n, of) -> None:
        log.say("search", agent=self._agent, source=source, n=n, of=of)
        self._at("search", source=source, n=n, of=of)

    def searched(self, source, n, found, began, retry, timed_out) -> None:
        self._ended("searched", began, source=source, n=n, found=found, retry=yes(retry), timed_out=yes(timed_out))

    def judging(self, n, of) -> None:
        self._at("judge", n=n, of=of)

    def judged(self, n, of, listings, began) -> None:
        self._ended("judged", began, batch=n, of=of, listings=listings)

    def sealing(self) -> None:
        self._at("seal")

    def sealed(self, results, began) -> None:
        self._ended("sealed", began, results=results)

    def _ended(self, event, began, **values):
        log.say(event, agent=self._agent, **values, ms=(time.monotonic() - began) * 1000)
