"""The agents in Firestore. AGENTS-CRYPTO.md says what is stored where; how it is
written is agent_format.py's.

  aiui_agents/<id>                {owner, status, kind, created_at, updated_at, name, brief,
                                   schedule and account (encrypted), run_requested_at,
                                   run_requests, zone_notice (its schedule followed
                                   the owner's time zone), next_run_at and settings_notice (these
                                   two also by the runner);
                                   by the runner: last_run_at, run_started_at, plan (encrypted),
                                   run_id (the run that goes on, or None), run_limit_at,
                                   last_run_kept (how many results the last run kept, or None),
                                   headline {kid, sealed, run_at} (a grocery planner's best mix, for Home)}
  aiui_agents/<id>/results/<id>   {owner, created_at, unread, kid, sealed, run_at (last_run_at of the run that found
                                  it, if it counts as kept)}                    by the runner;
                                  hidden and hidden_why (the reason, sealed by the browser) by the page
  aiui_agents/<id>/hidden/<fp>    {owner, price (when it was hidden; None: it never comes back)}, by the page; the runner
                                  deletes it when it shows the listing again
  aiui_agents/<id>/runs/<id>      {owner, created_at, kid, sealed}              by the runner;
                                  while it goes on {owner, created_at, started_at, progress
                                  {step, source, n, of}, progress_at}, in clear
  aiui_agents/<id>/memory/<fp>    {owner, price, verdict (encrypted)}                              by the runner

Every function takes `user`, the signed-in address, and finds nothing that is another
owner's. Nothing in the app can open what is sealed.
"""
from __future__ import annotations

import base64
import os
import re
import uuid
from datetime import datetime, timedelta, timezone

import streamlit as st

import agent_format
import dev_local
import grocery
import places
import schedules
import session_store

COLLECTION = "aiui_agents"
MAX_AGENTS = 3
DEFAULT_SECRET = "aiui-agent-key"
ENV_KEY = "AIUI_AGENT_KEY"      # dev mode only

ACTIVE, PAUSED, AWAY, DELETING = "active", "paused", "away", "deleting"
PARTS = ("results", "runs", "memory", "hidden")
RUNS_SHOWN = 10

KEY_FIELD = "agent_results_key"         # in users/<owner>: agent_format.public_key()
UNLOCKED_FIELD = "agents_unlocked_at"   # the runner stops agents whose owner is away
CHANGED_FIELD = "agents_changed_at"     # makes two creations at once see each other

WHAT_MAX, CITY_MAX, TARGET_MAX, KM_MAX = 2000, 100, 1_000_000, 500
MULTIPLE_MAX, MULTIPLE, KM, STRETCH_MAX = 10.0, 2.0, 50, 100
OVERTIME = timedelta(minutes=5)     # after its limit a run that said nothing is not going on
# "Run now", as long as the runner has not said what its config allows: how many in any 24 hours for each agent
# (0: any number), and the minutes from its last run, or the last request, to one asked for by hand
RUN_NOW = {"per_day": 0, "gap": 5}
_OLD_RUN = timedelta(minutes=30)    # a run of a runner before v1.0.12 that does not end stops counting as one
_DAY = timedelta(hours=24)
_DELETES = 400                  # Firestore takes 500 writes in one commit
_HIDE_MAX, _WHY_MAX, _PRICE_MAX = 200, 1000, 1e9        # of one listing: its fingerprints, the bytes of a reason, a price


class Refused(Exception):
    """What the user asked cannot be done; the sentence says why."""


class NotEnabled(Refused):
    def __init__(self):
        super().__init__("Agents are not enabled yet.")


class NotFound(Refused):
    """No such agent, or somebody else's: the same words."""

    def __init__(self):
        super().__init__("This agent was not found.")


def _now():
    return datetime.now(timezone.utc).isoformat()


# --- the server's key ----------------------------------------------------------

def keys(cfg) -> agent_format.Keys | None:
    """The keys for briefs, or None while the secret is missing or unusable. In dev mode
    it is AIUI_AGENT_KEY and never the real one; elsewhere that variable is not looked at."""
    try:
        if dev_local.flag_set():
            return agent_format.Keys(os.environ.get(ENV_KEY, ""))
        project = session_store._adc_project(cfg)
        if not project:
            return None
        name = cfg.get("secret_agent_key") or DEFAULT_SECRET
        return agent_format.Keys(session_store._cached_secret(project, name))
    except Exception as e:
        if not dev_local.flag_set():        # the kind only: its text may quote the value
            print(f"[aiui:agents] no agent key: {type(e).__name__}", flush=True)
        return None


# --- the owner's public key --------------------------------------------------------

def _profile(client, user):
    return session_store._profile(client, session_store.owner_id(user))


def public_key(client, user) -> dict | None:
    return session_store._fields(_profile(client, user).get()).get(KEY_FIELD)


def unlocked(client, user, raw: bytes) -> bool:
    """The browser says which public key is this owner's, after an unlock. Stores it, and
    when that was. True if it takes the place of another one."""
    new = agent_format.public_key(raw)
    ref = _profile(client, user)
    old = session_store._fields(ref.get()).get(KEY_FIELD)
    same = bool(old) and bytes(old.get("key") or b"") == raw
    ref.set({UNLOCKED_FIELD: _now(), **({} if same else {KEY_FIELD: new})}, merge=True)
    return bool(old) and not same


# --- briefs --------------------------------------------------------------------------

def _number(value, low, high, name):
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise Refused(f"{name} must be a number.") from None
    if not low <= number <= high:       # also refuses nan
        raise Refused(f"{name} must be between {low:,g} and {high:,g}.")
    return number


def _price(value, name):
    """A price as a plain amount. "250,100" was once taken for 250100: a text with anything
    but digits and a point for the cents is refused, not guessed at."""
    if isinstance(value, str) and not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", value.strip()):
        raise Refused(f"{name} must be a plain amount, like 250 or 250.50, without commas, "
                      "spaces or a dollar sign.")
    return round(_number(value, 1, TARGET_MAX, name), 2)


def no_pickup(city):
    return f"Pickup search isn't available near {city} yet; use Shipped only"


def city_problem(brief):
    """What the card says of a stored city that cannot be used, or None."""
    why = None if brief["delivery"] == "shipped" else places.problem(brief["city"])
    if why == "city not known":
        return (f'"{brief["city"]}" is not a place that agents know, so Kijiji and Facebook Marketplace are not '
                "searched. Edit the agent to choose a city.")
    return why and no_pickup(places.city(brief["city"]))


def checked(brief: dict) -> dict:
    """The brief as it is stored: these fields and no others. Raises Refused."""
    what, city = (str(brief.get(k) or "").strip() for k in ("what", "city"))
    if not what:
        raise Refused("Say what to look for.")
    if len(what) > WHAT_MAX:
        raise Refused(f"What to look for can have {WHAT_MAX:,} characters.")
    if len(city) > CITY_MAX or not city and brief.get("delivery") != "shipped":
        raise Refused(f"Give a city, of at most {CITY_MAX} characters.")
    chosen = brief.get("sources") or []
    if not chosen or any(s not in agent_format.SOURCES for s in chosen):
        raise Refused("Choose at least one source.")
    delivery, ships_from = brief.get("delivery") or "both", brief.get("ships_from") or "ca"
    if delivery not in agent_format.DELIVERY or ships_from not in agent_format.SHIPS_FROM:
        raise Refused("Choose how you get it, and where it may ship from.")
    if not agent_format.asked(delivery, chosen):
        names = " or ".join(agent_format.SOURCES[s] for s in agent_format.asked(delivery))
        raise Refused(f"Choose at least one source for {agent_format.DELIVERY[delivery].lower()}: {names}.")
    if not str(brief.get("target") or "").strip():
        raise Refused("Give a target price.")
    target = _price(brief["target"], "The target price")
    minimum = brief.get("minimum")
    if minimum is not None and not str(minimum).strip():
        minimum = None
    if minimum is not None:
        minimum = _price(minimum, "The minimum price")
        if minimum > target:
            raise Refused("The minimum price cannot be above the target price.")
    known = places.city(city)
    if delivery != "shipped":
        if not known:
            raise Refused(f'"{city}" is not a place that agents know. Choose one from the list.')
        if places.problem(known):
            raise Refused(no_pickup(known))
    # what the delivery hides is stored as it was, and not used
    return {"v": agent_format.BRIEF_VERSION, "what": what, "target": target, "minimum": minimum,
            "multiple": round(_number(brief.get("multiple", MULTIPLE), 1, MULTIPLE_MAX,
                                      "The bundle ceiling"), 2),
            "stretch": round(_number(agent_format.BRIEF_DEFAULTS["stretch"] if brief.get("stretch") is None
                                     else brief["stretch"], 0, STRETCH_MAX, "The stretch"), 2),
            "delivery": delivery, "ships_from": ships_from,
            "city": known or city, "km": int(_number(brief.get("km") or KM, 1, KM_MAX, "The distance")),
            "sources": [s for s in agent_format.SOURCES if s in chosen]}


def checked_brief(kind, brief) -> dict:
    """The brief of an agent of this kind, as it is stored. Raises Refused."""
    if kind != agent_format.GROCERY:
        return checked(brief)
    try:
        return grocery.checked(brief)
    except grocery.Wrong as e:
        raise Refused(str(e)) from None


def checked_name(name) -> str:
    name = " ".join(str(name or "").split())
    if not name:
        raise Refused("Give the agent a name.")
    if len(name) > agent_format.NAME_MAX:
        raise Refused(f"A name can have {agent_format.NAME_MAX} characters.")
    return name


def checked_schedule(schedule) -> dict:
    try:
        return schedules.checked(schedule)
    except schedules.Wrong as e:
        raise Refused(str(e)) from None


def checked_kind(kind) -> str:
    if kind not in agent_format.KINDS:
        raise Refused("There is no such kind of agent.")
    return kind


# --- agents -----------------------------------------------------------------------------

def _agents(client):
    return client.collection(COLLECTION)


def _of(client, user):
    where = session_store.firestore.FieldFilter("owner", "==", session_store.owner_id(user))
    return _agents(client).where(filter=where)


def _mine(client, user, agent_id):
    """(reference, snapshot, fields) of an agent of this user; NotFound otherwise."""
    if not re.fullmatch(r"[0-9a-f]{32}", str(agent_id or "")):
        raise NotFound()
    ref = _agents(client).document(agent_id)
    snap = ref.get()
    fields = session_store._fields(snap)
    if not fields or fields.get("owner") != session_store.owner_id(user):
        raise NotFound()
    return ref, snap, fields


def _read(open_it, owner, agent_id, enc):
    try:
        return open_it(owner, agent_id, enc) if open_it else None
    except agent_format.Unreadable:
        return None


def _bring_up(client, key, owner, doc, fields, brief) -> tuple[dict, dict]:
    """Give an agent of an earlier version what it lacks. Not saved if it was changed since it
    was read, or by the runner at the same moment: the next read does it."""
    more, brief = agent_format.brought_up(key, owner, doc.id, fields, brief)
    if more:
        try:
            doc.reference.update(more, option=client.write_option(last_update_time=doc.update_time))
        except Exception as e:
            print(f"[aiui:agents] bring up: {type(e).__name__}", flush=True)
    return more, brief


def list_agents(client, user, key, allowed=RUN_NOW) -> list[dict]:
    """[{id, status, kind, created_at, name, brief, plan, run, schedule, notice}], oldest first. `name` and
    `brief` are None if they cannot be read, which is always so without a key; `plan` is what
    the runner made of this brief, or None; `run` is run_state(), with `allowed`."""
    owner, found = session_store.owner_id(user), []
    for doc in _of(client, user).stream():
        fields = doc.to_dict()
        known = (fields.get("kind") or agent_format.DEAL_FINDER) in agent_format.KINDS
        brief = _read(key and known and key.open_brief, owner, doc.id, fields.get("brief"))
        if brief:
            more, brief = _bring_up(client, key, owner, doc, fields, brief)
            fields.update(more)
        plan = _read(key and key.open_plan, owner, doc.id, fields.get("plan"))      # only a deal finder has one
        if not (brief and plan and plan.get("of") == key.brief_mark(owner, doc.id, brief)):
            plan = None                 # of the brief before an edit
        found.append({"id": doc.id, "status": fields.get("status"), "brief": brief, "plan": plan,
                      "name": _read(key and key.open_name, owner, doc.id, fields.get("name")),
                      "kind": fields.get("kind") or agent_format.DEAL_FINDER,
                      "schedule": _read(key and key.open_schedule, owner, doc.id, fields.get("schedule"))
                      or schedules.DEFAULT,
                      "notice": bool(fields.get("settings_notice")), "zone_notice": bool(fields.get("zone_notice")),
                      "run": run_state(fields, _current(doc.reference, fields), allowed), "created_at": fields.get("created_at") or ""})
    return sorted(found, key=lambda a: a["created_at"])


def overview(client, user, key) -> list[dict]:
    """[{id, status, kind, created_at, name, last, kept, run}], oldest first, for Home: what the agents'
    own documents say of them, without the brief and the plan. `last` is when it last ran and `kept` how many results that
    run kept, without those that were hidden since, or None; `headline` is sealed for the owner's browser, and only a grocery planner has one: none if
    its week was hidden."""
    owner, found = session_store.owner_id(user), []
    for doc in _of(client, user).stream():
        fields = doc.to_dict()
        kept, head = fields.get("last_run_kept"), fields.get("headline") or {}
        kept = max(0, kept - _hidden_of(doc.reference, fields.get("last_run_at"))) if type(kept) is int else None
        if head and _hidden_of(doc.reference, head.get("run_at")):
            head = {}
        found.append({"id": doc.id, "status": fields.get("status"), "kind": fields.get("kind") or agent_format.DEAL_FINDER,
                      "name": _read(key and key.open_name, owner, doc.id, fields.get("name")),
                      "last": _when(fields.get("last_run_at")), "kept": kept,
                      "headline": agent_format.b64(head.get("sealed") or b"") or None,
                      "run": run_state(fields, _current(doc.reference, fields)), "created_at": fields.get("created_at") or ""})
    return sorted(found, key=lambda a: a["created_at"])


def count(client, user) -> int:
    return len(list(_of(client, user).stream()))


def create(client, user, key, brief, name, kind=agent_format.DEAL_FINDER, schedule=schedules.DEFAULT) -> str:
    """A new active agent. Refused without the server's key, without the owner's public key
    (nothing could be sealed for them), and beyond MAX_AGENTS, in two tabs at once too: the
    commit fails if the profile changed since the agents were counted, and changes it."""
    if key is None:
        raise NotEnabled()
    kind, name, brief, schedule = checked_kind(kind), checked_name(name), checked_brief(kind, brief), checked_schedule(schedule)
    owner, profile = session_store.owner_id(user), _profile(client, user)
    for _ in range(4):
        snap = profile.get()
        if not session_store._fields(snap).get(KEY_FIELD):
            raise Refused("Your browser has not made your key for results yet. Reload the page "
                          "and try again; it needs a browser that can run WebAssembly.")
        if count(client, user) >= MAX_AGENTS:
            raise Refused(f"You already have {MAX_AGENTS} agents. Delete one to make another.")
        agent_id, now = uuid.uuid4().hex, _now()
        batch = client.batch()
        batch.update(profile, {CHANGED_FIELD: f"{now} {agent_id}"},
                     option=client.write_option(last_update_time=snap.update_time))
        batch.create(_agents(client).document(agent_id), {
            "owner": owner, "status": ACTIVE, "kind": kind, "created_at": now, "updated_at": now,
            "name": key.seal_name(owner, agent_id, name),
            "schedule": key.seal_schedule(owner, agent_id, schedule),
            "next_run_at": schedules.first_run(schedule, _when(now), None).isoformat(),
            "brief": key.seal_brief(owner, agent_id, brief),
            "account": key.seal_account(owner, agent_id, user)})
        try:
            batch.commit()
            return agent_id
        except Exception as e:
            if not session_store._raced(e):
                raise
    raise Refused("Your profile was changed in that moment. Try again.")


def _change(client, user, agent_id, fields):
    ref, snap, stored = _mine(client, user, agent_id)
    if stored.get("status") == DELETING:
        raise Refused("This agent is being deleted.")
    ref.update({**fields, "updated_at": _now()},
               option=client.write_option(last_update_time=snap.update_time))


def edit(client, user, key, agent_id, brief, name, schedule=None) -> None:
    """`schedule`: None leaves it as it is. Only another one moves the next run."""
    if key is None:
        raise NotEnabled()
    owner = session_store.owner_id(user)
    _, _, stored = _mine(client, user, agent_id)
    kind = checked_kind(stored.get("kind") or agent_format.DEAL_FINDER)     # this form is not that of a kind it does not know
    name, brief = checked_name(name), checked_brief(kind, brief)
    more = {}
    if schedule is not None:
        schedule = checked_schedule(schedule)
        was = _read(key.open_schedule, owner, agent_id, stored.get("schedule")) or schedules.DEFAULT
        more["schedule"] = key.seal_schedule(owner, agent_id, schedule)
        if schedule != {**was, **({"tz": schedule["tz"]} if was["every"] == "hours" else {})}:
            more["next_run_at"] = _first_run(schedule, stored)
    _change(client, user, agent_id, {**more, "settings_notice": None, "zone_notice": None, "kind": kind,
                                     "name": key.seal_name(owner, agent_id, name),
                                     "brief": key.seal_brief(owner, agent_id, brief),
                                     "account": key.seal_account(owner, agent_id, user)})


def change_brief(client, user, key, agent_id, change) -> None:
    """Store `change(brief)` in the place of the brief. It is asked again if the brief was changed in the same moment, so
    that of two changes at once none is lost. What it raises as grocery.Wrong is said as a refusal."""
    if key is None:
        raise NotEnabled()
    owner = session_store.owner_id(user)
    for turn in range(4):
        ref, snap, stored = _mine(client, user, agent_id)
        if stored.get("status") == DELETING:
            raise Refused("This agent is being deleted.")
        brief = _read(key.open_brief, owner, agent_id, stored.get("brief"))
        if brief is None:
            raise Refused("The brief cannot be read with the server's present key.")
        try:
            brief = checked_brief(stored.get("kind"), change(brief))
        except grocery.Wrong as e:
            raise Refused(str(e)) from None
        try:
            ref.update({"brief": key.seal_brief(owner, agent_id, brief), "updated_at": _now()},
                       option=client.write_option(last_update_time=snap.update_time))
            return
        except Exception as e:
            if not session_store._raced(e):
                raise
    raise Refused("The agent was changed in that moment. Try again.")


def follow_zone(client, user, key, tz) -> tuple[int, int]:
    """The user's time zone is another one now: a run at 9:00 is at 9:00 there. (how many agents have another
    time of day now, how many could not be changed). Their cards say so until their owner has seen it."""
    owner, moved, failed = session_store.owner_id(user), 0, 0
    for doc in _of(client, user).stream() if key else ():
        try:
            for turn in range(3):       # the runner may write to it in the same moment
                ref, snap, stored = _mine(client, user, doc.id)
                schedule = _read(key.open_schedule, owner, doc.id, stored.get("schedule"))
                if not schedule or schedule["tz"] == tz or stored.get("status") == DELETING:
                    break
                schedule, more = {**schedule, "tz": tz}, {}
                if schedule["every"] != "hours":
                    more = {"next_run_at": _first_run(schedule, stored), "zone_notice": True}
                try:
                    ref.update({**more, "schedule": key.seal_schedule(owner, doc.id, schedule), "updated_at": _now()},
                               option=client.write_option(last_update_time=snap.update_time))
                except Exception as e:
                    if turn == 2 or not session_store._raced(e):
                        raise
                    continue
                moved += bool(more)
                break
        except Exception as e:
            print(f"[aiui:agents] zone: {type(e).__name__}", flush=True)
            failed += 1
    return moved, failed


def zone_seen(client, user, agent_id) -> None:
    _change(client, user, agent_id, {"zone_notice": None})


def _first_run(schedule, stored) -> str:
    return schedules.first_run(schedule, _when(_now()), _when(stored.get("last_run_at"))).isoformat()


def pause(client, user, agent_id, paused=True, key=None) -> None:
    """`key` opens the schedule: a resumed agent runs at its next time, not at one it missed."""
    more = {}
    if not paused and key:
        _, _, stored = _mine(client, user, agent_id)
        schedule = _read(key.open_schedule, stored["owner"], agent_id, stored.get("schedule"))
        if schedule:
            more["next_run_at"] = _first_run(schedule, stored)
    # a run that was asked for does not wait for the day it is resumed
    _change(client, user, agent_id, {**more, "status": PAUSED if paused else ACTIVE, "run_requested_at": None})


# --- a run asked for by hand ----------------------------------------------------------------

def _when(text):
    try:
        return datetime.fromisoformat(text)
    except (TypeError, ValueError):
        return None


def _requests(fields, now) -> list[str]:
    """When a run was asked for in the last 24 hours, oldest first."""
    return sorted(t for t in fields.get("run_requests") or [] if (at := _when(t)) and now - at < _DAY)


def _current(ref, fields) -> dict:
    """The document of the run that goes on, {} if there is none."""
    run_id = fields.get("run_id")
    return session_store._fields(ref.collection("runs").document(run_id).get()) if run_id else {}


def runner(client) -> dict:
    """{started: when the runner last looked for what is due, or None; busy: whether it is at an agent;
    per_day, gap: what its config allows of "Run now", or RUN_NOW}."""
    collection, doc = agent_format.RUNNER_DOC
    try:
        said = session_store._fields(client.collection(collection).document(doc).get())
    except Exception as e:
        print(f"[aiui:agents] runner: {type(e).__name__}", flush=True)
        said = {}
    limit = _when(said.get("limit_at"))
    allowed = {name: value if type(value := said.get(field)) in (int, float) and 0 <= value <= most else RUN_NOW[name]
               for name, field, most in (("per_day", "run_now_per_day", 10_000), ("gap", "run_now_gap_minutes", 24 * 60))}
    # one that broke off with the machine did not say that it ended
    return {"started": _when(said.get("started_at")), **allowed,
            "busy": bool(said.get("busy") and limit and _when(_now()) < limit + OVERTIME)}


def run_state(fields, current=None, allowed=RUN_NOW) -> dict:
    """{queued: since when, or None; running; again: when a run can be asked for, None for
    now; next: when it runs by its schedule, None if it is not active}, times as datetime;
    started, limit (when it must have ended), progress ({step, source, n, of}, {} before the first) and progress_at of the run that goes
    on, out of `current`, its document}. `allowed`: per_day and gap, as in runner()."""
    now = _when(_now())
    last, started = _when(fields.get("last_run_at")), _when(fields.get("run_started_at"))
    queued = _when(fields.get("run_requested_at"))
    asked, per_day = _requests(fields, now), int(allowed["per_day"])
    ends = [t + timedelta(minutes=allowed["gap"]) for t in (last, started, _when(asked[-1]) if asked else None) if t]
    if per_day and len(asked) >= per_day:
        ends.append(_when(asked[-per_day]) + _DAY)
    again = max(ends, default=now)
    coming = _when(fields.get("next_run_at")) or (last or now) + timedelta(hours=schedules.HOURS if last else 0)
    return {"queued": queued, "next": coming if fields.get("status") == ACTIVE else None, "again": again if again > now else None,
            # one that broke off with the machine stops being "running" after the gap
            # (of a runner before v1.0.12, which has no run_id)
            "running": bool(fields["run_id"]) if "run_id" in fields else
            bool(started and not (last and last >= started) and now - started < _OLD_RUN),
            "started": started, "limit": _when(fields.get("run_limit_at")), "progress": (current or {}).get("progress") or {},
            "progress_at": _when((current or {}).get("progress_at"))}


def run_of(client, user, agent_id) -> dict:
    """run_state() of one agent, as it is now: for the card while it runs."""
    ref, _, fields = _mine(client, user, agent_id)
    return run_state(fields, _current(ref, fields))


def run_now_rule(allowed) -> str:
    """What `allowed` says, in words; "" if it allows everything."""
    per_day, gap = int(allowed["per_day"]), allowed["gap"]
    return ", and ".join([*([f"at most {per_day} run{'s' if per_day > 1 else ''} a day by hand"] if per_day else []),
                          *([f"none within {gap:g} minute{'s' if gap != 1 else ''} of its last run"] if gap else [])])


def in_words(when) -> str:
    """How long until then: "in 12 min", "in 5 h 10 min"."""
    minutes = max(1, -int(-(when - _when(_now())).total_seconds() // 60))
    hours, minutes = divmod(minutes, 60)
    return "in " + " ".join([*([f"{hours} h"] if hours else []), *([f"{minutes} min"] if minutes else [])])


def request_run(client, user, agent_id) -> None:
    """Ask the runner for a run at its next start. The limits are checked on what the write is
    conditioned on, so two tabs cannot pass them together."""
    ref, snap, stored = _mine(client, user, agent_id)
    if stored.get("status") != ACTIVE:
        raise Refused("Only an active agent can be run. Resume it first.")
    allowed = runner(client)
    state = run_state(stored, None, allowed)
    if state["queued"]:
        raise Refused("This agent is queued already.")
    if state["running"]:
        raise Refused("This agent is running now.")
    if state["again"]:
        raise Refused(f"This agent can be run again {in_words(state['again'])}: {run_now_rule(allowed)}.")
    now = _now()
    try:
        ref.update({"run_requested_at": now, "run_requests": [*_requests(stored, _when(now)), now]},
                   option=client.write_option(last_update_time=snap.update_time))
    except Exception as e:
        if not session_store._raced(e):
            raise
        raise Refused("The agent was changed in that moment. Try again.") from None


def delete(client, user, agent_id) -> None:
    """The agent and all under it. Its document goes last: Firestore keeps what is under
    a document that is gone, and nobody would find it. If this fails midway the agent is
    still listed, does not run, and can be deleted again."""
    ref, _, _ = _mine(client, user, agent_id)
    ref.update({"status": DELETING, "updated_at": _now()})
    for part in PARTS:
        while found := list(ref.collection(part).limit(_DELETES).stream()):
            batch = client.batch()
            for doc in found:
                batch.delete(doc.reference)
            batch.commit()
    ref.delete()


def delete_all(client, user):
    """(how many agents went, [errors]); one that fails does not keep the others."""
    try:
        ids = [doc.id for doc in _of(client, user).stream()]
    except Exception as e:
        return 0, [str(e)]
    gone, errors = 0, []
    for agent_id in ids:
        try:
            delete(client, user, agent_id)
            gone += 1
        except Exception as e:
            errors.append(str(e))
    return gone, errors


# --- results: sealed, as the runner left them ---------------------------------------------

def _newest(ref, part, owner, most):
    # a run that goes on has nothing sealed yet
    found = ref.collection(part).order_by("created_at", direction="DESCENDING").limit(most + (part == "runs"))
    return [{"id": d.id, "at": f.get("created_at") or "", "kid": f.get("kid"),
             "unread": bool(f.get("unread")), "hidden": bool(f.get("hidden")),
             "why": agent_format.b64(f.get("hidden_why") or b""), "sealed": agent_format.b64(f.get("sealed") or b"")}
            for d in found.stream() for f in [d.to_dict()] if f.get("owner") == owner
            and (f.get("sealed") or not f.get("started_at"))][:most]


def results(client, user, agent_id, most=agent_format.RESULTS_KEPT) -> dict:
    """{results, runs}, newest first and at most so many results, for the browser to open."""
    ref, _, _ = _mine(client, user, agent_id)
    owner = session_store.owner_id(user)
    return {"results": _newest(ref, "results", owner, most),
            "runs": _newest(ref, "runs", owner, RUNS_SHOWN)}


def _count(query) -> int:
    return int(query.count(alias="n").get()[0][0].value)       # gives no document back


def _hidden_of(ref, run_at) -> int:
    """How many of the results that this run kept are hidden."""
    field = session_store.firestore.FieldFilter
    return _count(ref.collection("results").where(filter=field("run_at", "==", run_at)).where(
        filter=field("hidden", "==", True))) if run_at else 0


def hide(client, user, agent_id, move) -> None:
    """Hide a listing or show it again, as the browser says it: {hide, results {id: the sealed reason in base64},
    prints [fingerprint], price}. `results` are all that the agent has of this listing. Nothing here opens the reason; without
    a price the listing stays hidden whatever it costs. Raises Refused if it is not of that shape."""
    ref, _, _ = _mine(client, user, agent_id)
    owner, move = session_store.owner_id(user), move if isinstance(move, dict) else {}
    its, prints, price = move.get("results"), move.get("prints"), move.get("price")
    try:
        whys = {str(i): base64.b64decode(why or "", validate=True) for i, why in its.items()}
        good = all(re.fullmatch(r"[0-9a-f]{32}", i) for i in whys) and all(re.fullmatch(r"[0-9a-f]{64}", p) for p in prints)
    except (AttributeError, TypeError, ValueError):
        good = False
    if not (good and 0 < len(whys) <= agent_format.RESULTS_KEPT and len(prints) <= _HIDE_MAX
            and all(len(why) <= _WHY_MAX for why in whys.values())
            and (price is None or type(price) in (int, float) and 0 < price < _PRICE_MAX)):
        raise Refused("That result could not be hidden or shown. Reload the page and try again.")
    batch, some = client.batch(), False
    for doc in client.get_all([ref.collection("results").document(i) for i in whys]):
        if session_store._fields(doc).get("owner") == owner:       # else gone meanwhile, as an old one
            batch.update(doc.reference, {"hidden": True, "unread": False, "hidden_why": whys[doc.id]} if move.get("hide")
                         else {"hidden": False, "hidden_why": None})
            some = True
    if not some:
        raise Refused("That result is not there any more.")
    for fingerprint in set(prints):
        mark = ref.collection("hidden").document(fingerprint)
        if move.get("hide"):
            batch.set(mark, {"owner": owner, "price": price})
        else:
            batch.delete(mark)
    batch.commit()


def add_not(client, user, key, agent_id, item) -> str:
    """Add "not <item>" to what a deal finder looks for, once; the line. Its next run makes a new plan by it."""
    item = " ".join(str(item or "").split())
    if not 0 < len(item) <= 100:
        raise Refused("There is nothing to add to the brief.")
    line = f"not {item}"

    def change(brief):
        if "what" not in brief:
            raise Refused("This kind of agent has no such brief.")
        if line.lower() in nots(brief):
            return brief
        return {**brief, "what": f"{brief['what'].rstrip()}\n{line}"}
    change_brief(client, user, key, agent_id, change)
    return line


def nots(brief) -> list[str]:
    """The lines of a brief that begin with "not", in lower case: what need not be suggested again."""
    return [line for text in str(brief.get("what") or "").splitlines() if (line := " ".join(text.lower().split())).startswith("not ")]


def _unread(ref):
    return ref.collection("results").where(
        filter=session_store.firestore.FieldFilter("unread", "==", True))


def mark_read(client, user, agent_id, ids) -> None:
    """Those the browser has shown. Only what is unread under this agent is written to,
    whatever `ids` names."""
    ref, _, _ = _mine(client, user, agent_id)
    asked = {i for i in ids if isinstance(i, str)}
    batch, some = client.batch(), False
    for doc in _unread(ref).limit(_DELETES).stream():
        if doc.id in asked:
            batch.update(doc.reference, {"unread": False})
            some = True
    if some:
        batch.commit()


@st.cache_data(ttl=30, show_spinner=False)
def _unread_of(_client, _user, owner):
    # `owner` is what it is remembered by
    return {doc.id: _count(_unread(doc.reference))
            for doc in _of(_client, _user).stream()}


def unread(client, user) -> int:
    """How many results this user has not seen, for the sidebar: 0 if it cannot be told."""
    return sum(unread_of_each(client, user).values())


def unread_of_each(client, user) -> dict[str, int]:
    """The same for each agent, by its id; {} if it cannot be told."""
    try:
        return _unread_of(client, user, session_store.owner_id(user))
    except Exception as e:
        print(f"[aiui:agents] unread: {type(e).__name__}", flush=True)
        return {}


def forget_unread() -> None:
    _unread_of.clear()
