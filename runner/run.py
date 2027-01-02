"""One start of the runner: which agents are due or were asked to run, and the run of each,
whatever its kind. The numbers in the comments are the rules of AGENTS-CRYPTO.md, section 8.
"""
from __future__ import annotations

import time
import uuid
from datetime import datetime, timedelta, timezone

import runner                       # noqa: F401  puts agent_format in reach
import agent_format

import schedules

import runner.deal_finder as deal_finder
import runner.grocery as grocery
import runner.log as log
from runner.progress import Progress

_COMMIT = 400                       # writes in one commit; Firestore takes 500
# What runs an agent of each kind this runner knows. Another is refused, never guessed at.
_KINDS = {agent_format.DEAL_FINDER: deal_finder.run, agent_format.GROCERY: grocery.run}


def _fields(snap):
    return (snap.to_dict() or {}) if snap.exists else {}


def _last_run(fields):
    """When it last ran, or last began to: a run that broke off counts as one."""
    last = datetime.min.replace(tzinfo=timezone.utc)
    for name in ("last_run_at", "run_started_at"):
        try:
            last = max(last, datetime.fromisoformat(fields[name]))
        except (KeyError, TypeError, ValueError):
            pass
    return last


def _next_run(fields, every_hours) -> datetime:
    """When its schedule has it run. An agent of before v1.0.9 has no `next_run_at` yet."""
    try:
        return datetime.fromisoformat(fields["next_run_at"])
    except (KeyError, TypeError, ValueError):
        last = _last_run(fields)
        return last + timedelta(hours=every_hours if last.year > 1 else 0)


def _is_due(fields, now, every_hours) -> bool:
    return bool(fields.get("run_requested_at")) or _next_run(fields, every_hours) <= now


def announce(client, cfg, now, busy, started=None) -> None:
    """Say, for the cards of all agents, that this start looked for what is due, whether it is at it, and what
    the config allows of "Run now"."""
    collection, doc = agent_format.RUNNER_DOC
    started = started or now
    try:
        client.collection(collection).document(doc).set({
            "started_at": started.isoformat(), "limit_at": (started + timedelta(minutes=cfg.max_minutes)).isoformat(), "busy": busy,
            "run_now_per_day": cfg.run_now_per_day, "run_now_gap_minutes": cfg.run_now_gap_minutes})
    except Exception as e:          # the runs do not depend on it
        log.say("failed", kind=type(e).__name__)


def _forget(client, snap, run_id) -> None:
    """A run that ended with its process, in the middle: it is over, and its document goes."""
    try:
        snap.reference.update({"run_id": None}, option=client.write_option(last_update_time=snap.update_time))
        snap.reference.collection("runs").document(run_id).delete()
        log.say("skipped", agent=snap.id, reason="broke off")
    except Exception as e:
        log.say("failed", agent=snap.id, kind=type(e).__name__)


def due(client, field_filter, now, every_hours, only=None, force=False, alone=False) -> list[str]:
    """The ids of the active agents that were asked to run, then of those whose next run is due,
    the longest waiting first; but before all of them those that the last start did not reach. One read of Firestore for each active agent, and no more. `alone`: the caller
    has the lock, so that a run that seems to go on does not."""
    found = list(client.collection("aiui_agents").where(filter=field_filter("status", "==", "active")).stream())
    for snap in found if alone else ():
        if run_id := (snap.to_dict() or {}).get("run_id"):
            _forget(client, snap, run_id)
    agents = [(not f.get("run_left_at"), not f.get("run_requested_at"), _next_run(f, every_hours), d.id)
              for d in found for f in [d.to_dict()] if force or _is_due(f, now, every_hours)]
    return [i for *_, i in sorted(agents) if only in (None, i)]


class Runner:
    """`client` is Firestore; `fs` its module's FieldFilter; `clock` the time, for the tests; `rate` what
    a US dollar is worth (runner/rate.py), without which it is what the config says."""

    def __init__(self, cfg, client, field_filter, keys, searcher, gateway, clock=None, rate=None):
        self.cfg, self.client, self.keys = cfg, client, keys
        self.searcher, self.gateway = searcher, gateway
        self._filter, self._rate = field_filter, rate
        self._now = clock or (lambda: datetime.now(timezone.utc))
        self._stop_at = gateway.stop_at = time.monotonic() + cfg.max_minutes * 60
        self.progress = None            # of the agent that is running
        self._saved = None              # the id of the run whose report was written

    def usd(self) -> dict:
        """{rate, date} of the US dollar now; no date if the rate is the config's."""
        return self._rate.at(self._now()) if self._rate else {"rate": self.cfg.usd_to_cad, "date": None}

    def due(self, only=None, now=False) -> list[str]:
        return due(self.client, self._filter, self._now(), self.cfg.every_hours, only, now)

    def run_all(self, only=None, now=False, ids=None) -> dict:
        """Run what is due; `ids` if that was asked already."""
        count = {"agents": 0, "ran": 0, "skipped": 0, "failed": 0}
        ids = self.due(only, now) if ids is None else ids
        for n, agent_id in enumerate(ids):
            if time.monotonic() >= self._stop_at:
                self._leave(ids[n:])
                break
            count["agents"] += 1
            began = time.monotonic()
            try:
                why, numbers = self.run(agent_id, now), {}
                if isinstance(why, dict):
                    why, numbers = None, why
            except Exception as e:      # its text may quote the brief: the kind only
                count["failed"] += 1
                log.say("failed", agent=agent_id, kind=type(e).__name__)
                self._put_off(agent_id)
                continue
            count["skipped" if why else "ran"] += 1
            if why:
                log.say("skipped", agent=agent_id, reason=why)
            else:
                log.say("agent", agent=agent_id, ms=(time.monotonic() - began) * 1000, **numbers)
        return count

    def _leave(self, ids):
        """The time is up before these: they are due still, and first next time."""
        log.say("stopped", agents=len(ids), reason="out of time")
        for agent_id in ids:
            try:
                self.client.collection("aiui_agents").document(agent_id).update({"run_left_at": self._now().isoformat()})
            except Exception as e:
                log.say("failed", agent=agent_id, kind=type(e).__name__)

    def _put_off(self, agent_id):
        """A run that broke counts as one: it must not search and spend again in 5 minutes."""
        try:
            self.client.collection("aiui_agents").document(agent_id).update(
                {"last_run_at": self._now().isoformat(), "last_run_kept": None, "run_requested_at": None})
        except Exception as e:
            log.say("failed", agent=agent_id, kind=type(e).__name__)

    # --- one agent -----------------------------------------------------------------------

    def _schedule(self, owner, agent_id, agent):
        try:
            return self.keys.open_schedule(owner, agent_id, agent.get("schedule"))
        except agent_format.Unreadable:
            return {**schedules.DEFAULT, "hours": self.cfg.every_hours}

    def _state(self, agent_id):
        """(why it must not run or None, reference, snapshot, fields, profile)."""
        ref = self.client.collection("aiui_agents").document(agent_id)
        snap = ref.get()
        agent = _fields(snap)
        if agent.get("status") != "active":                             # 1
            return "not active", ref, snap, agent, {}
        profile = _fields(self.client.collection("users").document(agent["owner"]).get())
        public = profile.get("agent_results_key") or {}
        if len(bytes(public.get("key") or b"")) != 32:                  # 2
            return "no public key", ref, snap, agent, profile
        if agent_format.is_away(profile.get("agents_unlocked_at"), self._now()):        # 4
            return "away", ref, snap, agent, profile
        return None, ref, snap, agent, profile

    def run(self, agent_id, force=True):
        """Why the agent did not run, one of log.REASONS, or the numbers of its run. Unless forced,
        only if it is due still: another start may have run it since that was asked."""
        why, ref, snap, agent, _ = self._state(agent_id)
        if why == "not active":
            return why
        if not (force or _is_due(agent, self._now(), self.cfg.every_hours)):
            return "changed meanwhile"
        owner, brief_was, brief = agent["owner"], agent.get("brief"), None
        kind = agent.get("kind") or agent_format.DEAL_FINDER        # none: from before v1.0.8
        work = _KINDS.get(kind)
        if work:                        # how another kind's brief is written is not known here
            try:
                brief = self.keys.open_brief(owner, agent_id, brief_was)
            except agent_format.Unreadable:
                pass
        # The run is claimed before it begins: of two starts that saw the same request one gets
        # past here, and the request is gone whatever becomes of the run.
        now = self._now()
        claim = {"run_requested_at": None, "run_started_at": now.isoformat()}
        coming = _next_run(agent, self.cfg.every_hours)
        if coming <= now:       # else it was asked for by hand, which does not move the schedule
            coming = schedules.next_run(self._schedule(owner, agent_id, agent), now)
        claim["next_run_at"] = coming.isoformat()
        if agent.get("run_left_at"):
            claim["run_left_at"] = None
        if why == "away":
            claim = {"run_requested_at": None, "status": "away"}
        elif brief:
            more, brief = agent_format.brought_up(self.keys, owner, agent_id, agent, brief)
            claim = {**more, **claim}
            brief_was = claim.get("brief", brief_was)
        if why or work and brief is None:
            return (why or "brief unreadable") if self._commit([("update", ref, claim, snap)]) else "changed meanwhile"
        # The run has its document from now on: how far it is, until its report takes the place of that. Writing
        # there leaves the agent as it is, which its owner may be about to change.
        run_id = uuid.uuid4().hex
        claim |= {"run_id": run_id, "run_limit_at": self._limit_at(now).isoformat()}
        if not self._commit([("update", ref, claim, snap), ("set", ref.collection("runs").document(run_id), {
                "owner": owner, "created_at": now.isoformat(), "started_at": now.isoformat()}, None)]):
            return "changed meanwhile"
        self.progress = Progress(agent_id, ref.collection("runs").document(run_id), self._now)
        self._saved = None
        try:
            return self._go_on(ref, owner, agent_id, brief, brief_was, agent, kind, run_id)
        finally:
            self.progress.close()
            if self._saved != run_id:
                self._broke_off(ref, run_id)

    def _limit_at(self, now) -> datetime:
        """When this start must have ended."""
        return now + timedelta(seconds=max(0.0, self._stop_at - time.monotonic()))

    def _broke_off(self, ref, run_id) -> None:
        """Nothing of the run is kept: nor is it going on, or its document there."""
        try:
            ref.collection("runs").document(run_id).delete()
            snap = ref.get()
            if _fields(snap).get("run_id") == run_id:
                self._commit([("update", ref, {"run_id": None}, snap)])
        except Exception as e:
            log.say("failed", agent=ref.id, kind=type(e).__name__)

    def _go_on(self, ref, owner, agent_id, brief, brief_was, agent, kind, run_id):
        """The run itself, once it is claimed: as run() gives it."""
        work = _KINDS.get(kind)
        done = work(self, agent_id, owner, brief, agent, ref) if work else {
            "refused": "unknown kind", "report": {"sources": [], "model": None, "model_calls": 0, "notes": [
                "Not run: the runner does not know this kind of agent. It may need an update."]}}

        began = time.monotonic()
        self.progress.sealing()
        # Both read again now, however long the searches took: a paused or deleted agent gets
        # nothing (1), and after "start over" the public key is another one (3).
        why, ref, snap, agent, profile = self._state(agent_id)
        if why or agent.get("brief") != brief_was or (agent.get("kind") or agent_format.DEAL_FINDER) != kind \
                or agent.get("run_id") != run_id:       # another start took it for dead
            return why or "changed meanwhile"
        self.progress.close()
        if not self._write(ref, snap, profile["agent_results_key"], owner, agent_id, done, run_id):
            return "changed meanwhile"
        self._saved = run_id
        self.progress.sealed(len(done.get("fresh", ())), began)
        return done.get("refused") or {**done["numbers"], "trimmed": self._trim(ref)}

    def _write(self, ref, snap, public, owner, agent_id, done, run_id) -> bool:
        """What a kind's run gives: {report, and if it was not refused: fresh, remember, agent,
        numbers, headline, for Home, if the kind has one, and shown_again: the fingerprints that are hidden no longer}. Results, memory and the run document in one
        commit, which fails if the agent was changed since `snap`: so all of it is there, or nothing, and never under a deleted agent."""
        now, key = self._now(), bytes(public["key"])

        def sealed(kind, doc_id, at, content):
            return {"owner": owner, "created_at": at.isoformat(), "kid": public.get("kid"),
                    "sealed": agent_format.seal(key, agent_format.payload(
                        kind, owner, agent_id, doc_id, content))}
        ops = [("update", ref, {**done.get("agent", {}), "last_run_at": now.isoformat(), "run_id": None, "last_run_kept": sum(
            content["group"] != agent_format.UNPRICED for _, content in done.get("fresh", []))}, snap)]
        if done.get("headline"):
            ops[0][2]["headline"] = {k: v for k, v in sealed("headline", agent_id, now, done["headline"]).items() if k in ("kid", "sealed")}
            ops[0][2]["headline"]["run_at"] = now.isoformat()
        for n, (_, content) in enumerate(done.get("fresh", [])):
            doc_id = uuid.uuid4().hex
            ops.append(("set", ref.collection("results").document(doc_id), {        # 7
                **sealed("result", doc_id, now - timedelta(microseconds=n), content),
                "unread": content["group"] != agent_format.UNPRICED,
                # the same as the agent's last_run_at: one that is hidden then no longer counts among those the run kept
                **({"run_at": now.isoformat()} if content["group"] != agent_format.UNPRICED else {})}, None))
        for fingerprint in done.get("shown_again", ()):
            ops.append(("delete", ref.collection("hidden").document(fingerprint), None, None))
        for fingerprint, known in done.get("remember", {}).items():
            ops.append(("set", ref.collection("memory").document(fingerprint),
                        {"owner": owner, **known}, None))
        ops.append(("set", ref.collection("runs").document(run_id),                 # 6
                    sealed("run", run_id, now, done["report"]), None))
        return self._commit(ops)

    def _commit(self, ops) -> bool:
        """All of these writes or none. False if a document is not as it was read."""
        from google.api_core.exceptions import FailedPrecondition, NotFound
        batch = self.client.batch()
        for op, ref, data, snap in ops:
            if op == "update":
                batch.update(ref, data, option=self.client.write_option(last_update_time=snap.update_time))
            elif op == "delete":
                batch.delete(ref)
            else:
                batch.set(ref, data)
        try:
            batch.commit()
        except (FailedPrecondition, NotFound):
            return False
        return True

    def _trim(self, ref) -> int:
        """Delete all but the newest results (5)."""
        old = ref.collection("results").order_by("created_at", direction="DESCENDING").offset(
            agent_format.RESULTS_KEPT)
        gone = 0
        while found := list(old.limit(_COMMIT).stream()):
            batch = self.client.batch()
            for doc in found:
                batch.delete(doc.reference)
            batch.commit()
            gone += len(found)
        return gone
