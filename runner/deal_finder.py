"""The deal finder: one run of one agent of this kind. A model makes a plan of the brief, once;
the plan's searches are made; code drops what the price, the place or its being a shop rules out;
and the model says what each new listing is to the plan. What no model answers for, plain code
finds and scores by the words of the brief (runner/listings.py).

Nothing is written here: run() gives what runner/run.py is to write, in one commit.
"""
from __future__ import annotations

import math
import time
from collections import Counter

import agent_format

import runner.listings as listings
import runner.log as log
import runner.model as model
import places
import runner.plan as plans
from runner.hunt import LIMIT, Hunt, kind
from runner.model import NoModel
from runner.search import Failed

NEW_MAX = 190                       # results of one run: two writes each, all in one commit
_OTHERS_MAX = 100                   # and what else the memory is told
_BASIC = "basic matching"
_NEVER = ("ebay", "amazon", "facebook", "kijiji")   # these are no shops to fetch, whatever the config says


def run(whole, agent_id, owner, brief, agent, ref) -> dict:
    """{report, fresh, remember, agent, numbers}, or {report, refused}."""
    work = _Work(whole, agent_id, owner, brief, agent)
    if not _positive(brief.get("target")):
        work.note("Not searched: the target price of the brief is not a positive number. "
                  "Edit the agent to correct it.")
        return {"refused": "target not a positive number", "report": work.report()}
    began = time.monotonic()
    whole.progress.planning()
    how = work.prepare()
    whole.progress.plan(how, len((work.plan or {}).get("items", ())), began)
    work.search()
    fresh = work.sort_out(ref)
    if work.left:
        work.note(f"This run was stopped at the time limit. Left for the next one: {', '.join(work.left)}.")
    return {"fresh": fresh, "remember": work.remember, "shown_again": work.shown_again, "agent": {"plan": work.state()}, "report": work.report(),
            "numbers": {"unpriced": work.unpriced, "searches": sum(work.spent.values()), "cached": work.cached, "found": work.found, "new": len(fresh) - work.unpriced,
                        "dropped": work.dropped, "judged": work.judged, "model_calls": work.calls}}


def _in_order(its) -> dict:
    return {why: its[why] for why in agent_format.FUNNEL if its[why]}


def _positive(value) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value > 0


class _Work:
    def __init__(self, whole, agent_id, owner, brief, agent):
        self.whole, self.cfg, self.keys = whole, whole.cfg, whole.keys
        self.agent_id, self.owner, self.brief, self.agent = agent_id, owner, {**agent_format.BRIEF_DEFAULTS, **brief}, agent
        self.wanted = listings.Wanted(brief["what"])
        self.unwanted = [*self.cfg.excluded_sellers, *listings.not_from(brief["what"])]
        self.mark = self.keys.brief_mark(owner, agent_id, brief)    # which plan it is, or would be
        self.made = None            # the plan of this brief, if there is one
        self.plan = None            # the same, while a model can judge by it
        self.basic = None           # else why not, one of log.REASONS
        self.at = {}                # {site: the queries for single items that it was asked, by all runs}
        self.left = []              # the steps that the end of the time left undone
        self.searched = []          # what each source was asked in this run, for the card
        self.model = self.address = None
        self.records, self.sources, self.notes, self.remember = [], [], [], {}
        self.shown_again = []       # the fingerprints that this run takes out of what is hidden
        self.spent = {"free": 0, "paid": 0}    # searches of this run
        self.usd = whole.usd()      # {rate, date}: what a US dollar is worth in this run
        self.funnel = None          # where each listing went, once it is known
        self.cached = self.calls = self.found = self.dropped = self.judged = self.unpriced = 0

    def note(self, text):
        if text not in self.notes:
            self.notes.append(text)

    def report(self) -> dict:
        prices = (self.plan or {}).get("prices") or {}
        return {"sources": self.sources, "model": self.model, "model_calls": self.calls, "notes": self.notes,
                "searched": self.searched, "usd": self.usd, **({"funnel": self.funnel} if self.funnel else {}),
                "order": [{"item": i, "price": prices.get(i)} for i in plans.order(self.plan)] if self.plan else []}

    # --- the plan ----------------------------------------------------------------------------

    def state(self) -> dict:
        """What the agent's document keeps, encrypted: the plan, and how this run went for the card."""
        return self.keys.seal_plan(self.owner, self.agent_id, {
            "of": self.mark, "plan": self.made, "basic": self.basic, "at": self.at})

    def prepare(self) -> str:
        """Find the model, and the plan: the one that is kept for this brief, or a new one. Which it is: made,
        reused, or none that can be used now."""
        kept = self._prepare()
        return "none" if not self.plan else "reused" if kept else "made"

    def _prepare(self) -> bool:
        try:
            kept = self.keys.open_plan(self.owner, self.agent_id, self.agent.get("plan"))
            if kept["of"] == self.mark:
                self.made, self.at = kept["plan"], dict(kept.get("at") or {})
        except agent_format.Unreadable:
            pass                    # none yet, or of another aiui-agent-key
        was_there = self.made is not None
        try:
            self.model = self.whole.gateway.choose()        # said in the run document in any case
            try:
                self.address = self.keys.open_account(self.owner, self.agent_id, self.agent.get("account"))
            except agent_format.Unreadable:
                raise NoModel("no address") from None
            self.whole.gateway.may_ask(self.address)
            if self.made is None:
                if self._time_is_up():
                    raise NoModel("out of time")
                if self._no_more_calls():
                    self.basic = "limit of the run"
                    return False
                self.calls += 1
                self.made = self.whole.gateway.plan(self.model, self.address, self.brief)
                if self.made is None:
                    self.basic = "unusable answer"
                    log.say("model", agent=self.agent_id, reason=self.basic)
                    self.note(f"The model's plan could not be used: {_BASIC} this time.")
        except NoModel as e:
            self.basic = str(e)
            if self.made is None and self._time_is_up():
                self.left.append("the plan")
            self._gave_up(e)
        if not self.basic:
            self.plan = self.made
        return was_there

    def _gave_up(self, e):
        self.note(f"The model stopped: {e}." if self.calls else f"Read without a model: {e}.")
        log.say("model", agent=self.agent_id, reason=str(e))

    def _no_more_calls(self) -> bool:
        if self.calls >= self.cfg.max_model_calls:
            self.note(f"The limit of {self.cfg.max_model_calls} model calls a run was reached.")
            return True
        return self._time_is_up()

    def _time_is_up(self) -> bool:
        return time.monotonic() >= self.whole._stop_at

    def _leave(self, some) -> None:
        """Nobody looked at these: they are found again, and not remembered as if somebody had."""
        for r in some:
            r["left"] = True
        self.left.append(f"judging {len(some)} listing{'s' if len(some) > 1 else ''}")

    # --- searching ---------------------------------------------------------------------------

    def _sites(self):
        """What is searched for the brief's sources, without what its delivery hides."""
        for source in agent_format.asked(self.brief["delivery"], self.brief["sources"]):
            for site in {"shopping": ("shopping", *(s for s in self.cfg.shopping_sites if not s.startswith(_NEVER))),
                         "facebook": ("facebook_marketplace",)}.get(source, (source,)):
                if not listings.is_from(_name(site), self.unwanted):
                    yield site

    def _queries(self, site):
        """(the broad queries, [(query, the item it is for)]) of this site."""
        if not self.plan:
            return [self.wanted.query] if self.wanted.query else [], []
        source = "kijiji" if site in listings.LOCAL else "web" if site == "web" else "shopping"
        return plans.broad(self.plan, source), plans.searches(self.plan, source)

    def search(self):
        """All the searches of the run (runner/hunt.py), and what became of each source."""
        lost, hub = places.problem(self.brief["city"]), places.hub(self.brief["city"])
        sites, limits = list(dict.fromkeys(self._sites())), {"free": self.cfg.max_free_searches, "paid": self.cfg.max_paid_searches}

        def request(task):
            if task.site in listings.LOCAL and lost:
                raise Failed(lost)
            return self.whole.searcher.request(task.site, task.query, hub)
        hunt = Hunt(self.whole.searcher, request, limits, self.whole._stop_at, {s: self._queries(s) for s in sites}, self.at,
                    self.whole.progress)
        hunt.run()
        self.spent, self.cached = hunt.spent, hunt.cached
        self.searched = [{"source": _shown_as(t.site), "query": t.query, "item": t.item,
                          **({"retry_of": t.retry_of} if t.retry_of else {})} for t in hunt.tasks]
        if self.plan:
            self.at = {**self.at, **hunt.done}
        for site in sites:                                              # a failed source is said (6)
            its, why = hunt.found.get(site), hunt.failed.get(site)
            self._source(site, None if its is not None else why or hunt.left_out.get(site, "no listings recognized"),
                         list((its or {}).values()))
            if its is not None and why and not (hunt.paused and kind(site) == "paid"):
                self.note(f"{_name(site)}: a further search failed, {why}.")
                log.say("source", agent=self.agent_id, source=site, reason=why)
        for its in dict.fromkeys(kind(s) for s, why in hunt.left_out.items() if why == LIMIT):
            self.note(f"The limit of {limits[its]} {its} searches a run was reached.")
        if hunt.paused:
            self.note("Paid searches paused: Serper credits")
        if hunt.unsearched:
            self.left.append(f"{hunt.unsearched} search{'es' if hunt.unsearched > 1 else ''}")
        if lost and listings.LOCAL & set(sites):
            self.note("Pickup was not searched: " + ("the city of the brief is not known. Edit the agent to choose one."
                      if lost == "city not known" else "no search is available near the city of the brief."))
        if self.plan and (left := hunt.never_asked()):
            self.note(f"Items of the plan that no source was asked for by name yet: {left}. They come first in the next run. "
                      f"A run makes at most {limits['free']} free and {limits['paid']} paid searches.")

    def _source(self, site, error, records):
        for r in records:
            listings.in_cad(r, self.usd["rate"])
        self.found += len(records)
        self.records += records
        self.sources.append({"source": _shown_as(site), "ok": error is None,
                             "error": error, "found": len(records)})
        if error:
            log.say("source", agent=self.agent_id, source=site, reason=error)

    # --- what is new, and what it is -----------------------------------------------------------

    def _fingerprint(self, r):
        return self.keys.fingerprint(self.owner, self.agent_id, *r["key"])

    def _verdict(self, mark, known):
        """(of, group): what a model said of this listing, for which plan; or (None, None)."""
        try:
            return self.keys.open_verdict(self.owner, self.agent_id, mark, known.get("verdict"))
        except agent_format.Unreadable:
            return None, None

    def _keep(self, mark, r, group=None):
        self.remember[mark] = {"price": r["price"], **({"usd": r["usd"]} if r.get("usd") else {}), **({"verdict": self.keys.seal_verdict(
            self.owner, self.agent_id, mark, self.mark, group)} if group else {})}

    def _unfit(self, r) -> str | None:
        """Why this is no listing to look at, one of agent_format.FUNNEL; None if it is one."""
        if listings.is_shop(r):
            return "shop"
        if r.get("amazon") and r["price"] is None and not listings.has_amount(r["text"]):
            return "no_price_amazon"
        if listings.is_from(listings.seller(r), self.unwanted) or listings.is_from(r["site"], self.unwanted):
            return "seller"
        if listings.broken(r["text"]) and not self.wanted.broken_too:
            return listings.ruled_out(self.brief, r) or "condition"
        if not (listings.for_sale(r) if self.plan else listings.about(self.wanted, r)):
            return self._not_it(r)
        return None

    def _not_it(self, r, group=None) -> str:
        """Why a listing is no result: its price or its place, before what it is."""
        above = group != "drop" and r["price"] is not None and r["price"] > listings.limits(self.brief)[0]
        return listings.ruled_out(self.brief, r) or ("above" if above else "not_acceptable")

    def _count(self, firsts):
        """The funnel: each listing that was found, once, under the first reason that holds for it. What stands for
        others (at more sellers, or found twice) has its own reason, and they the same; or they are its duplicates."""
        for r, first in [*((o, r) for r in firsts for o in r["also"]), *self.twice]:
            why = first.get("why")
            if why in (*agent_format.GROUPS, "no_price"):
                why = self._not_it(r, first["why"])
                why = "duplicate" if why == "not_acceptable" or why == "above" and first["why"] == "bundle" else why
            r["why"] = why
        its = Counter(r.get("why") or "later" for r in self.records)
        self.funnel = {"found": len(self.records), "above": listings.limits(self.brief)[0], "below": self.brief.get("minimum"),
                       "counts": _in_order(its)}
        sellers = {}
        for r in self.records:
            if r.get("offer"):
                sellers.setdefault(r["site"], Counter())[r.get("why") or "later"] += 1
        if sellers:
            self.funnel["sellers"] = [{"seller": name, "found": n.total(), "counts": _in_order(n)} for name, n in
                                      sorted(sellers.items(), key=lambda x: (-x[1].total(), x[0]))]
        return its

    def _known(self, ref):
        """({fingerprint: record}, {fingerprint: price before}, {fingerprint: group}) of what may be of
        use, what the memory has of it, and what a model said of it for this same plan."""
        by_print, twice = {}, []
        for r in self.records:
            r["why"] = self._unfit(r)
            if r["why"]:
                self.dropped += 1
                continue
            mark = self._fingerprint(r)
            other = by_print.get(mark)      # the same ad twice: the one with a price; of two offers the cheaper
            if other is None or r["price"] is not None and (
                    other["price"] is None or r.get("offer") and r["price"] < other["price"]):
                by_print[mark] = r
            if other is not None:
                twice.append((other if by_print[mark] is r else r, mark))
        self.twice = [(r, by_print[mark]) for r, mark in twice]
        memory = ref.collection("memory")
        stored = {s.id: s.to_dict() or {} for s in self.whole.client.get_all(
            [memory.document(m) for m in by_print]) if s.exists} if by_print else {}
        seen, said = {}, {}
        for mark, known in stored.items():
            of, group = self._verdict(mark, known)
            if group == "drop" and of != self.mark:
                continue            # it was nothing to the brief before an edit: new to this one
            # in US dollars it is compared at today's rate: another rate is no other price
            before = {"price": known.get("price"), "usd": known.get("usd")}
            listings.in_cad(before, self.usd["rate"])
            seen[mark] = before["price"]
            if of == self.mark:
                said[mark] = group
        # the same thing at several sellers is known if it is at one of them
        marks = {id(r): mark for mark, r in by_print.items()}
        firsts = {}
        for r in listings.together(by_print.values()):
            mark, r["marks"] = marks[id(r)], [(marks[id(o)], o) for o in r["also"]]
            firsts[mark] = r
            its = [m for m in (mark, *(m for m, _ in r["marks"])) if m in seen]
            if its:
                seen[mark] = min((seen[m] for m in its if seen[m] is not None), default=None)
                said.update({mark: said[m] for m in its if m in said})
                if len(its) <= len(r["marks"]):         # and is then known at all of them
                    for m, o in r["marks"]:
                        self._keep(m, o, said.get(mark))
        return firsts, seen, said

    def _hidden(self, ref, some) -> dict:
        """{fingerprint: the lowest price that it was hidden at, or None if it never comes back} of those of {fingerprint:
        record} that their owner hid, there or at another seller. The page writes these, and only it: what this run
        remembers cannot undo it."""
        hidden, its = ref.collection("hidden"), {m: [m, *(o for o, _ in r["marks"])] for m, r in some.items()}
        found = {s.id: (s.to_dict() or {}).get("price") for s in self.whole.client.get_all(
            [hidden.document(m) for m in dict.fromkeys(m for ms in its.values() for m in ms)]) if s.exists} if its else {}
        at = {mark: [found[m] for m in ms if m in found] for mark, ms in its.items()}
        return {mark: None if None in prices else min(prices) for mark, prices in at.items() if prices}

    def _is_back(self, price, before) -> bool:
        """Whether a hidden listing is so much cheaper now that it is shown again."""
        return None not in (price, before) and price < before and \
            price <= round(before * (1 - self.cfg.hide_reshow_drop_percent / 100), 2)

    def sort_out(self, ref) -> list:
        """[(fingerprint, content)] of the results to write; `remember` gets what the memory
        must hold after it."""
        by_print, seen, said = self._known(ref)
        hidden, todo = self._hidden(ref, by_print), {}
        for mark, r in by_print.items():
            r["why"] = "seen" if mark in seen else None
            if said.get(mark) == "drop":
                self.dropped += 1
                continue
            if mark in hidden:
                if not self._is_back(r["price"], hidden[mark]):
                    r["why"] = "hidden"
                    continue
            elif mark in seen:
                price, before = r["price"], seen[mark]
                if price is None or price == before:
                    continue
                if before is not None and price > before:
                    self._keep(mark, r, said.get(mark))     # a later drop is one from here
                    continue
            r["why"] = None                 # cheaper than before
            todo[mark] = r
        if self.plan:
            # what is known of it already, and what no model can change, is not asked
            self._judge([r for m, r in todo.items() if m not in said and listings.placed(self.brief, r) is not None])
        else:
            self._read_prices([r for m, r in todo.items() if m not in seen and r["unsure"]])

        fresh = []
        hidden |= self._hidden(ref, todo)       # one that its owner hid while the model was judging
        for mark, r in todo.items():
            if mark in hidden and not self._is_back(r["price"], hidden[mark]):
                r["why"] = "hidden"
                continue
            # what comes back is taken out of what is hidden, in the same commit
            if r.get("left") or mark in hidden and len(self.shown_again) + 1 + len(r["marks"]) > _OTHERS_MAX:
                r["why"] = "later"
                continue
            verdict = r.get("verdict")      # of this run
            group = verdict["group"] if verdict else said.get(mark)
            price = r["price"]
            if verdict or r.get("asked"):
                self._keep(mark, r, group)      # not to be asked about again
            if r.get("no_listing") or group == "drop":
                r["why"] = "shop" if r.get("no_listing") else self._not_it(r, group)
                self.dropped += 1
                continue
            if price is None and r.get("amazon"):
                r["why"] = "no_price_amazon"
                self.dropped += 1
                continue
            if r["site"] == "Web" and price is None and not (verdict or r.get("asked")):
                r["why"] = "no_price_web"       # an article, as far as anybody can tell
                self.dropped += 1
                continue
            if verdict:
                content = listings.judged(self.brief, r, group, verdict["reasons"])
            elif group:
                content = listings.judged(self.brief, r, group, [f"Found to be a {group} before"])
            else:
                content = listings.score(self.wanted, self.brief, r) if listings.about(self.wanted, r) else None
            if content is None:
                r["why"] = self._not_it(r, group)
                self.dropped += 1
                if mark in seen:
                    self._keep(mark, r, group)
                elif not verdict:
                    self.remember.pop(mark, None)
                continue
            if len(fresh) >= NEW_MAX:
                self.remember.pop(mark, None)
                self.note(f"More than {NEW_MAX} new listings: the others come with the next runs.")
                break
            for m, o in ((mark, r), *r["marks"]):
                self._keep(m, o, group)
            dropped, back = seen.get(mark), []
            if mark in hidden:
                dropped = hidden[mark]
                back = [f"back: price dropped from {listings._money(dropped)} to {listings._money(price)}"]
                self.shown_again += [mark, *(m for m, _ in r["marks"])]
            r["why"] = "no_price" if content["group"] == agent_format.UNPRICED else content["group"]
            self.unpriced += content["group"] == agent_format.UNPRICED
            fresh.append((mark, {
                "group": content["group"], "title": r["title"], "price": price, "source": r["site"],
                "reasons": [*back, *content["reasons"], *listings.also_at(r)], "link": r["link"], "dropped_from": dropped,
                "prints": [mark, *(m for m, _ in r["marks"])], "item": self._item(r),
                **({"caveat": caveat} if (caveat := self._caveat(r)) else {}),
                **({"approx": True, "usd_rate": self.usd} if r.get("usd") else {}),
                "first_seen": None if dropped else self.whole._now().date().isoformat()}))
        its = self._count(by_print.values())
        if its["no_price_amazon"]:
            self.note(f"Left out, as Amazon's result has no price: {its['no_price_amazon']}.")
        if self.unpriced:
            self.note(f"Set aside, as the price could not be checked: {self.unpriced}.")
        if its["no_price_web"]:
            self.note(f"Left out, as no price could be read: {its['no_price_web']} web pages.")
        # the memory of what is not new fits in the same commit
        room = 2 * NEW_MAX + _OTHERS_MAX - 2 * len(fresh) - len(self.shown_again)
        new = {m for m, _ in fresh}
        for mark in [m for m in self.remember if m not in new][max(room, 0):]:
            del self.remember[mark]
        order = {"match": 0, "bundle": 1, "partial": 2, agent_format.UNPRICED: 3}
        return sorted(fresh, key=lambda x: order[x[1]["group"]])

    def _caveat(self, r) -> str | None:
        """What a buyer may not expect of the item of the plan that this is."""
        return ((self.made or {}).get("caveats") or {}).get(self._item(r))

    def _item(self, r) -> str | None:
        """The item of the plan that this is, if there is a plan."""
        return plans.named(r["title"], self.made["items"]) if self.made else None

    def _price(self, r, price):
        listings.set_price(r, price)
        listings.in_cad(r, self.usd["rate"])

    def _judge(self, some):
        """Let the model say what these are; each that it answered for gets a "verdict"."""
        unusable = done = 0
        for at in range(0, len(some), plans.BATCH):
            if self._no_more_calls():
                break
            batch, began = some[at:at + plans.BATCH], time.monotonic()
            nth = at // plans.BATCH + 1, math.ceil(len(some) / plans.BATCH)
            self.whole.progress.judging(*nth)
            try:
                self.whole.gateway.may_ask(self.address)
                self.calls += 1
                said = self.whole.gateway.judge(self.model, self.address, self.plan, self.brief,
                                                  [_shown(r) for r in batch])
            except NoModel as e:
                self.whole.progress.judged(*nth, len(batch), began)
                self._gave_up(e)
                break
            done += len(batch)
            self.whole.progress.judged(*nth, len(batch), began)
            if said is None:
                log.say("model", agent=self.agent_id, reason="unusable answer")
            for r, one in zip(batch, said or [None] * len(batch)):
                if one is None:
                    unusable += 1
                    continue
                self.judged += 1
                r["verdict"] = one
                if r["price"] is None and r["unsure"]:
                    self._price(r, one["price"])
                r["location"] = r["location"] or one["city"]
        if unusable:
            self.note(f"Scored by {_BASIC}, as the model's answer for them could not be used: {unusable} listings.")
        if done < len(some) and self._time_is_up():
            self._leave(some[done:])
        elif done < len(some):
            self.note(f"Scored by {_BASIC}, as the model was not asked: {len(some) - done} listings.")

    def _read_prices(self, unsure):
        """Without a plan: let a model, if there is one, read the listings whose price plain code could not."""
        if self.basic != "unusable answer":
            return
        at = 0
        try:
            for at in range(0, len(unsure), model.BATCH):
                if self._no_more_calls():
                    break
                some, began = unsure[at:at + model.BATCH], time.monotonic()
                nth = at // model.BATCH + 1, math.ceil(len(unsure) / model.BATCH)
                self.whole.progress.judging(*nth)
                self.whole.gateway.may_ask(self.address)
                self.calls += 1
                for r, said in zip(some, self.whole.gateway.read(self.model, self.address, [r["text"] for r in some])):
                    r["asked"] = True
                    self._price(r, said["price"])
                    r["location"] = r["location"] or said["city"]
                    r["no_listing"] = said["listing"] is False
                self.whole.progress.judged(*nth, len(some), began)
        except NoModel as e:
            self._gave_up(e)
        if self._time_is_up() and (rest := [r for r in unsure[at:] if not r.get("asked")]):
            self._leave(rest)


def _shown(r) -> str:
    """A listing as the model gets it: its text, and its price if that is known."""
    return r["text"] + (f"\nPrice: {r['price']:.2f} CAD" if r["price"] is not None else "")


def _shown_as(site):
    """"kijiji", "web" and "shopping" are names the page knows; the others go by their own."""
    return site if site in ("kijiji", "web", "shopping") else _name(site)


def _name(site):
    return "Web" if site == "web" else listings.SITES.get(site, site)
