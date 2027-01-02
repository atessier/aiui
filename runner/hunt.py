"""The searches of one run of one agent: which are made, in what order and how many. No plan is made
here, and nothing is judged.

First the broad queries at every site. Then, while the limits leave room, those for single items of the
plan: the item that the fewest sites were asked for, the cheapest of these first, at the site that was
asked the least. What was asked is kept from run to run (`done`), so that the next one goes on from there.
"""
from __future__ import annotations

import re
import threading
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, Future, wait
from dataclasses import dataclass

import places
import runner.listings as listings
from runner.search import Failed, Paused

PAID = ("shopping",)                # these cost money; the others are free
AT_ONCE, PER_SITE = 4, 2            # searches at the same time, and of these at one site
LIMIT, TIME = "not searched: the search limit of the run was reached", "not searched: out of time"
_SIZE = re.compile(r"\b\d+(?:[.,]\d+)?(?: ?(?:gb|go|gigs?|tb|mb|mo)|g)\b(?: ?(?:of |de )?(?:v?ram|gddr\dx?)\b)?", re.I)


def simpler(query, item=None) -> str:
    """The name of the item, or else the query, without brand and memory size: "Nvidia Tesla P40 24GB" is
    "Tesla P40". "" if nothing is left that could be searched for."""
    kept = _SIZE.sub(" ", item or query).split()
    shorter = [w for w in kept if places.folded(w) not in listings.BRANDS]
    if item and shorter == kept and len(kept) > 2 and kept[0].istitle() and not kept[1].isdigit():
        shorter = kept[1:]          # a maker that is not in the list, as far as a name shows it
    return " ".join(shorter if any(any(c.isalpha() for c in w) for w in shorter) else kept)


@dataclass
class Task:
    site: str
    query: str
    item: str | None = None         # of the plan, which it is for
    broad: bool = False
    retry_of: str | None = None     # the query that found nothing
    n: int = 0                      # which search of the run it is, once it is one
    began: float = 0.0


def _beside(fn, *args) -> Future:
    """Its result, from a thread that nobody waits for: when the time is up it is left alone, and it does not
    keep the process there, as those of a ThreadPoolExecutor do."""
    out = Future()

    def go():
        try:
            out.set_result(fn(*args))
        except BaseException as e:
            out.set_exception(e)
    threading.Thread(target=go, daemon=True).start()
    return out


def kind(site) -> str:
    return "paid" if site in PAID else "free"


class Hunt:
    """`request(task)` gives what runner/search.py is to ask, or raises Failed. `queries`: {site:
    (broad queries, [(query, item)])}. `done`: {site: the queries for items that it was asked by the runs before}."""

    def __init__(self, searcher, request, limits, stop_at, queries, done, progress):
        self._searcher, self._request, self._limits, self._stop_at = searcher, request, limits, stop_at
        self._queries, self._sites, self._progress = queries, list(queries), progress
        self.done = {s: [q for q, _ in queries[s][1] if q in done.get(s, ())] for s in self._sites}
        self.spent, self.cached = {"free": 0, "paid": 0}, 0
        self.found = {}             # {site: {(key, which one of that key in its answer): record}} of those that answered
        self.failed = {}            # {site: why}: not asked again in this run
        self.left_out = {}          # {site: why} of broad queries that the limit or the time left no room for
        self.paused = False
        self.unsearched = 0         # how many searches the end of the time left no room for, or cut short
        self.tasks = []             # as they were begun; a failed one is taken out
        self._asked = {s: set() for s in self._sites}
        self._load, self._again = Counter(), []

    def run(self) -> None:
        broad = [Task(site, its[0][n], broad=True) for n in range(2) for site, its in self._queries.items()
                 if n < len(its[0]) and not (n and site in PAID)]
        self._go(lambda room: next((broad.pop(n) for n, t in enumerate(broad) if room(t.site)), None))
        if not self.unsearched:
            self._go(self._next)

    def never_asked(self) -> int:
        """How many items of the plan no site was asked for yet, since the rotation began."""
        done = {i for s in self._sites for q, i in self._queries[s][1] if q in self.done[s]}
        return len({i for s in self._sites for _, i in self._queries[s][1] if i} - done)

    def _of(self) -> int:
        """How many searches the run will have made, as far as can be told now."""
        out = 0
        for its, limit in self._limits.items():
            waiting = {(t.site, places.folded(t.query)) for t in self._again if kind(t.site) == its}
            for site in self._sites:
                if kind(site) == its and site not in self.failed:
                    first, items = self._queries[site]
                    waiting |= {(site, folded) for q in (*first[:1 if site in PAID else 2], *(q for q, _ in items))
                                if (folded := places.folded(q)) not in self._asked[site]}
            out += max(self.spent[its], min(limit, self.spent[its] + len(waiting)))
        return out

    # --- which is next --------------------------------------------------------------------------

    def _targets(self, site):
        return [(q, item or q) for q, item in self._queries[site][1]]

    def _next(self, room) -> Task | None:
        # what is paid goes its own way through the items: the free ones begin with the cheapest all the same
        times = Counter((kind(s), t) for s in self._sites for q, t in self._targets(s) if q in self.done[s])
        best = None
        for at, site in enumerate(self._sites):
            if not room(site) or self.spent[kind(site)] >= self._limits[kind(site)]:
                continue
            new = [(n, q, i) for n, (q, i) in enumerate(self._queries[site][1]) if places.folded(q) not in self._asked[site]]
            if new and all(q in self.done[site] for _, q, _ in new):        # it was asked for all: from the start
                self.done[site] = [q for q in self.done[site] if q not in {q for _, q, _ in new}]
            for n, query, item in new:
                if query not in self.done[site]:
                    rank = (times[kind(site), item or query], n, self._load[site], at)
                    if best is None or rank < best[0]:
                        best = rank, Task(site, query, item)
        return best and best[1]

    # --- asking -----------------------------------------------------------------------------------

    def _left(self) -> float:
        return self._stop_at - time.monotonic()

    def _go(self, choose) -> None:
        """Begin what `choose(room)` gives, as long as it gives something, and wait for all of it; but for nothing
        once the time is up."""
        running = {}

        def room(site):
            return site not in self.failed and sum(t.site == site for t in running.values()) < PER_SITE

        while True:
            while len(running) < AT_ONCE and self._left() > 0:
                task = next((self._again.pop(n) for n, t in enumerate(self._again) if room(t.site)), None) or choose(room)
                if task is None:
                    break
                if future := self._begin(task):
                    running[future] = task
            if not running:
                if self._left() <= 0:
                    self._time_is_up([])
                return
            done = wait(running, max(0.0, self._left()), return_when=FIRST_COMPLETED).done
            if not done:
                return self._time_is_up(list(running.values()))
            for future in done:
                task = running.pop(future)
                got = why = None
                try:
                    got = future.result()
                except Failed as e:
                    why = e
                if str(why) == "timeout" and self._left() <= 0:         # its own limit was the end of the run
                    self._time_is_up([task, *running.values()])
                    return
                found = self._refused(task, why) if why else self._answered(task, got)
                self._progress.searched(task.site, task.n, found, task.began, task.retry_of, str(why) == "timeout")

    def _time_is_up(self, begun) -> None:
        """Count what is left, and give up those that were `begun`: the next run asks for them again."""
        self.unsearched = max(0, self._of() - sum(self.spent.values())) + len(begun)
        for task in begun:
            self._refused(task, Failed(TIME))
            self._progress.searched(task.site, task.n, 0, task.began, task.retry_of, True)
        if self.unsearched:
            for site in self._sites:
                if site not in self.found and site not in self.failed:
                    self.left_out.setdefault(site, TIME)

    def _begin(self, task):
        """The search that was started; None if it was settled without one."""
        its = kind(task.site)
        self._asked[task.site].add(places.folded(task.query))
        self._load[task.site] += 1
        self.tasks.append(task)
        if not task.broad and not task.retry_of:
            self.done[task.site].append(task.query)
        try:
            request = self._request(task)
            got = self._searcher.cached(request)
            if got is not None:
                self.cached += 1
                self._answered(task, got)
                return None
            if its == "paid" and self._searcher.paused():
                raise Paused()
            if self.spent[its] >= self._limits[its]:
                raise Failed(LIMIT)
        except Failed as e:
            self._refused(task, e)
            return None
        self.spent[its] += 1
        task.n, task.began = sum(self.spent.values()), time.monotonic()
        self._progress.search(task.site, task.n, self._of())
        return _beside(self._searcher.search, request, max(0.001, self._left()))

    def _answered(self, task, got) -> int:
        """Keep what it found; how many listings that are."""
        records = listings.records(task.site, got)
        nth = Counter()             # two of one key in an answer are two; in two answers they are the same one
        for r in records:
            nth[r["key"]] += 1
            self.found.setdefault(task.site, {})[r["key"], nth[r["key"]]] = r
        self.found.setdefault(task.site, {})
        if not records and not task.retry_of and kind(task.site) == "free":
            # the broad queries of the site, if this is one, are asked anyway
            others = [simpler(task.query, task.item), *(() if task.broad else self._queries[task.site][0])]
            other = next((q for q in others
                          if q and places.folded(q) not in self._asked[task.site]), None)
            if other:               # once, and in the limit as any other
                self._asked[task.site].add(places.folded(other))
                self._again.append(Task(task.site, other, task.item, task.broad, retry_of=task.query))
        return len(records)

    def _refused(self, task, error) -> int:
        why, self.paused = str(error), self.paused or isinstance(error, Paused)
        self.tasks = [t for t in self.tasks if t is not task]
        if task.query in self.done[task.site] and not task.broad and not task.retry_of:
            self.done[task.site].remove(task.query)         # the next run asks for it again
        if why in (LIMIT, TIME):
            if task.broad and not task.retry_of:
                self.left_out[task.site] = why
        else:
            self.failed.setdefault(task.site, why)
        return 0
