"""The agents: who may have how many, whose they are, and what the page says.

Firestore is the in-memory fake, the runner is fake_runner.py; the crypto is real. What the
browser does with it is in test_agents_crypto.py.

    .venv/bin/python -m pytest python/tests/test_agents.py -q
"""
import base64
import json
import re
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import streamlit as st
from conftest import as_read, owned
from test_encrypt import (ACCOUNT, HUB, ME, MINE, OTHER, THEIRS, bucket, click, fill, fs, opened,  # noqa: F401
                          ran, setup, tab, titles, unlock_with)

import agent_format
import agents_browser
import agents_shared
import agents_store
import places
import schedules
import session_cache
import session_store
import unlock
import vault

nacl_public = pytest.importorskip("nacl.public", reason="pip install pynacl")
import fake_runner      # noqa: E402

PY = Path(__file__).resolve().parent.parent
AGENTS = str(PY / "agents" / "app_agents.py")
SECRET = "a fake agent key, for tests"
BRIEF = {"what": "A SECRETWORD graphics card\n16 GB", "target": 400, "multiple": 2, "city": "Montréal",
         "km": 50, "sources": ["web", "kijiji"]}
KEYS = agent_format.Keys(SECRET)


@pytest.fixture
def db(fs, monkeypatch):  # noqa: F811
    """The client the app uses; ME and OTHER have both unlocked once."""
    monkeypatch.setenv("AIUI_AGENT_KEY", SECRET)
    agents_store.forget_unread()
    client, _ = session_cache.fs_client(session_store.load_config(unlock._CHAT_DIR))
    client.private = {}
    for user in (ME, OTHER):
        client.private[user] = nacl_public.PrivateKey.generate()
        agents_store.unlocked(client, user, bytes(client.private[user].public_key))
    return client


def make(db, user=ME, name="A FANCYNAME", **more):
    return agents_store.create(db, user, KEYS, {**BRIEF, **more}, name)


def stored(fs):  # noqa: F811
    return fs.docs.get("aiui_agents", {})


# --- the limit -------------------------------------------------------------------------

def test_three_agents_and_no_more_whoever_asks(db, fs):
    for _ in range(3):
        make(db)
    with pytest.raises(agents_store.Refused, match="already have 3"):
        make(db)
    assert len(stored(fs)) == 3
    make(db, OTHER)                                     # theirs are counted apart
    agents_store.delete(db, ME, agents_store.list_agents(db, ME, KEYS)[0]["id"])
    make(db)
    assert agents_store.count(db, ME) == 3


def test_paused_ones_count_too(db):
    for _ in range(3):
        agents_store.pause(db, ME, make(db))
    with pytest.raises(agents_store.Refused, match="already have 3"):
        make(db)


def test_two_tabs_at_once_do_not_pass_the_limit(db, fs, monkeypatch):
    make(db), make(db)
    count, others = agents_store.count, []

    def slow(client, user):             # another tab makes one right after this one counted
        n = count(client, user)
        if not others:
            others.append(1)
            make(db)
        return n
    monkeypatch.setattr(agents_store, "count", slow)
    with pytest.raises(agents_store.Refused, match="already have 3"):
        make(db)
    assert len(stored(fs)) == 3


# --- whose they are ----------------------------------------------------------------------

def test_nobody_reaches_somebody_elses_agent(db, fs):
    mine = make(db)
    ids = fake_runner.run(db, KEYS, mine)
    before = repr(fs.docs)
    assert agents_store.list_agents(db, OTHER, KEYS) == [] and agents_store.count(db, OTHER) == 0
    assert agents_store.unread(db, OTHER) == 0
    calls = [lambda i: agents_store.results(db, OTHER, i),
             lambda i: agents_store.edit(db, OTHER, KEYS, i, BRIEF, "x"),
             lambda i: agents_store.pause(db, OTHER, i),
             lambda i: agents_store.request_run(db, OTHER, i),
             lambda i: agents_store.mark_read(db, OTHER, i, ids),
             lambda i: agents_store.delete(db, OTHER, i)]
    for call in calls:
        said = set()
        for agent_id in (mine, "f" * 32, "", None, "x/y", f"{mine}/results/{ids[0]}"):
            with pytest.raises(agents_store.NotFound) as e:
                call(agent_id)
            said.add(str(e.value))
        assert said == {"This agent was not found."}        # theirs or nobody's: the same
    assert agents_store.delete_all(db, OTHER) == (0, [])
    assert repr(fs.docs) == before


def test_the_page_of_somebody_else_shows_none_of_mine(db, fs, tab, monkeypatch):
    mine = make(db)
    fake_runner.run(db, KEYS, mine)
    monkeypatch.setenv("AIUI_DEV_EMAIL", OTHER)
    at = opened(AGENTS, agents_open=mine, agents_form=mine, agents_asked=mine)
    at.query_params["results"] = "open"
    setup(at)
    assert titles(at) == ["Agents"] and "You have no agents yet." in [m.value for m in at.markdown]
    assert not [b for b in at.button if mine in str(b.key)] and "SECRETWORD" not in str(at) and "FANCYNAME" not in str(at)


# --- the brief ------------------------------------------------------------------------------

def test_a_brief_is_stored_encrypted_and_without_the_address(db, fs):
    make(db)
    said = repr(stored(fs))
    assert "SECRETWORD" not in said and "FANCYNAME" not in said and "Montr" not in said and ME not in said
    (one,) = agents_store.list_agents(db, ME, KEYS)
    assert one["brief"] == {**BRIEF, "v": 2, "target": 400.0, "minimum": None, "multiple": 2.0,
                            "delivery": "both", "ships_from": "ca", "stretch": 20.0,
                            "sources": ["kijiji", "web"]}
    (other,) = agents_store.list_agents(db, ME, agent_format.Keys(SECRET + "2"))
    assert other["brief"] is None and other["id"] == one["id"]


@pytest.mark.parametrize("wrong", [
    {"what": " "}, {"what": "x" * 2001}, {"target": 0}, {"target": "a"}, {"target": float("nan")},
    {"target": float("inf")}, {"multiple": 0.5}, {"multiple": 11}, {"city": ""}, {"city": "x" * 101},
    {"stretch": -1}, {"stretch": 101}, {"stretch": "a"}, {"km": -1}, {"km": 501}, {"delivery": "drone"}, {"ships_from": "mars"}, {"delivery": "pickup", "sources": ["web"]},
    {"delivery": "shipped", "sources": ["kijiji"]}, {"delivery": "pickup", "city": ""}, {"sources": []}, {"sources": ["ebay"]}])
def test_the_server_checks_a_brief(db, fs, wrong):
    with pytest.raises(agents_store.Refused):
        make(db, **wrong)
    assert not stored(fs)
    agent = make(db)
    before = repr(stored(fs))
    with pytest.raises(agents_store.Refused):
        agents_store.edit(db, ME, KEYS, agent, {**BRIEF, **wrong}, "x")
    assert repr(stored(fs)) == before


@pytest.mark.parametrize("typed, stored_as", [("250", 250.0), ("250.50", 250.5), (" 250 ", 250.0), ("1250", 1250.0)])
def test_a_plain_amount_is_taken(typed, stored_as):
    said = agents_store.checked({**BRIEF, "target": typed, "minimum": typed})
    assert said["target"] == said["minimum"] == stored_as


@pytest.mark.parametrize("typed", ["250,100", "250 100", "1,250", "250$", "$250", "250.", "250.505", "2.5e2", "-250",
                                   "250-300", "abc", "\u0662\u0665\u0660"])
def test_anything_but_a_plain_amount_is_refused(typed):
    with pytest.raises(agents_store.Refused, match="The target price must be a plain amount, like 250 or 250.50"):
        agents_store.checked({**BRIEF, "target": typed})
    with pytest.raises(agents_store.Refused, match="The minimum price must be a plain amount"):
        agents_store.checked({**BRIEF, "minimum": typed})


def test_the_minimum_is_optional_and_not_above_the_target():
    for none in ("", "  ", None):
        assert agents_store.checked({**BRIEF, "minimum": none})["minimum"] is None
    with pytest.raises(agents_store.Refused, match="cannot be above the target"):
        agents_store.checked({**BRIEF, "minimum": "401"})
    with pytest.raises(agents_store.Refused, match="Give a target price"):
        agents_store.checked({**BRIEF, "target": ""})


def test_the_stretch_is_20_percent_unless_told_and_may_be_none():
    assert agents_store.checked(BRIEF)["stretch"] == 20.0
    assert agents_store.checked({**BRIEF, "stretch": 0})["stretch"] == 0.0


def test_the_ceiling_is_twice_the_target_unless_told():
    brief = {k: v for k, v in BRIEF.items() if k != "multiple"}
    assert agents_store.checked(brief)["multiple"] == 2.0
    assert "extra" not in agents_store.checked({**brief, "extra": 1})


def test_the_address_is_stored_encrypted_for_the_runner(db, fs, monkeypatch):
    agent = make(db, " Dev@Example.invalid ")
    assert "example.invalid" not in repr(stored(fs)).lower()
    enc = stored(fs)[agent]["account"]
    assert KEYS.open_account(MINE, agent, enc) == ME            # as the chats send it
    for keys, owner, where, box in ((KEYS, THEIRS, agent, enc), (KEYS, MINE, "f" * 32, enc),
                                    (agent_format.Keys(SECRET + "2"), MINE, agent, enc),
                                    (KEYS, MINE, agent, None),
                                    (KEYS, MINE, agent, stored(fs)[agent]["brief"])):
        with pytest.raises(agent_format.Unreadable):
            keys.open_account(owner, where, box)
    del stored(fs)[agent]["account"]
    agents_store.edit(db, ME, KEYS, agent, BRIEF, "x")               # and an edit puts it back
    assert KEYS.open_account(MINE, agent, stored(fs)[agent]["account"]) == ME


# --- names and kinds ------------------------------------------------------------------------------

@pytest.mark.parametrize("name, why", [("", "a name"), ("  ", "a name"), (None, "a name"), ("x" * 61, "60 characters")])
def test_a_name_is_required_and_not_too_long(db, fs, name, why):
    with pytest.raises(agents_store.Refused, match=why):
        make(db, name=name)
    assert not stored(fs)
    agent = make(db, name="x" * 60)
    with pytest.raises(agents_store.Refused, match=why):
        agents_store.edit(db, ME, KEYS, agent, BRIEF, name)
    assert agents_store.list_agents(db, ME, KEYS)[0]["name"] == "x" * 60


def test_only_a_known_kind_can_be_made(db, fs):
    with pytest.raises(agents_store.Refused, match="no such kind"):
        agents_store.create(db, ME, KEYS, BRIEF, "n", "house_hunter")
    assert not stored(fs)
    assert stored(fs) == {} and stored_kind(fs, make(db)) == "deal_finder"


def stored_kind(fs, agent):  # noqa: F811
    return stored(fs)[agent]["kind"]


def test_an_agent_without_kind_and_name_gets_them_at_the_first_read(db, fs):
    agent, theirs = make(db), make(db, OTHER)
    for one in (agent, theirs):
        del stored(fs)[one]["kind"], stored(fs)[one]["name"]
    (got,) = agents_store.list_agents(db, ME, KEYS)
    assert (got["kind"], got["name"]) == ("deal_finder", "A SECRETWORD graphics card")
    kept = stored(fs)[agent]
    assert kept["kind"] == "deal_finder" and KEYS.open_name(MINE, agent, kept["name"]) == got["name"]
    assert "SECRETWORD" not in repr(stored(fs))
    assert "kind" not in stored(fs)[theirs]                 # theirs is not touched
    before = len(fs.written)
    agents_store.list_agents(db, ME, KEYS)
    assert len(fs.written) == before                        # once
    assert agent_format.first_name("\n  " + "y" * 90) == "y" * 60


def test_a_brief_that_cannot_be_read_is_not_brought_up(db, fs):
    agent = make(db)
    del stored(fs)[agent]["name"]
    before = len(fs.written)
    (got,) = agents_store.list_agents(db, ME, agent_format.Keys(SECRET + "2"))
    assert got["name"] is None and len(fs.written) == before


def test_a_kind_from_a_later_version_is_shown_and_not_edited(db, fs, tab):
    agent = make(db)
    stored(fs)[agent].update(kind="house_hunter", brief=KEYS.seal_brief(MINE, agent, {"rooms": 3}))
    at = opened(AGENTS)
    setup(at)
    assert "Unknown kind" in [c.value for c in at.caption] and button(at, f"agents_edit_{agent}").disabled
    with pytest.raises(agents_store.Refused, match="no such kind"):
        agents_store.edit(db, ME, KEYS, agent, BRIEF, "x")


def as_of_v1_0_8(fs, agent, **more):  # noqa: F811
    """The document as v1.0.8 stored it."""
    doc = stored(fs)[agent]
    old = {k: v for k, v in agents_store.checked(BRIEF).items() if k not in ("delivery", "ships_from", "stretch", "v")}
    doc["brief"] = KEYS.seal_brief(doc["owner"], agent, {**old, **more})
    for name in ("schedule", "next_run_at"):
        del doc[name]
    return doc


def test_an_agent_of_v1_0_8_gets_the_new_settings_and_says_so_until_it_is_saved(db, fs, tab):
    agent = make(db)
    as_of_v1_0_8(fs, agent, city="montreal")["last_run_at"] = "2026-12-30T10:00:00+00:00"
    notice = "Settings updated: single items now up to 20% above target; see Delivery and Schedule"
    at = opened(AGENTS)
    setup(at)
    kept = stored(fs)[agent]
    brief = KEYS.open_brief(MINE, agent, kept["brief"])
    assert {k: brief[k] for k in ("delivery", "ships_from", "stretch", "city", "target", "km")} == {
        "delivery": "both", "ships_from": "ca", "stretch": 20.0, "city": "Montréal", "target": 400.0, "km": 50}
    assert kept["next_run_at"] == "2026-12-30T14:00:00+00:00"
    assert KEYS.open_schedule(MINE, agent, kept["schedule"]) == agents_store.schedules.DEFAULT
    assert [i.value for i in at.info] == [notice]
    before = len(fs.written)
    ran(at)
    assert [i.value for i in at.info] == [notice] and len(fs.written) == before        # brought up once
    click(at, f"agents_edit_{agent}")
    filled(at, agent, minimum="")
    assert said(at) == ["The brief was saved."] and not at.info
    assert not make(db) or not agents_store.list_agents(db, ME, KEYS)[1]["notice"]      # nor for a new one


def test_an_old_agent_with_an_unknown_city_keeps_it_for_the_card(db, fs):
    agent = make(db)
    as_of_v1_0_8(fs, agent, city="Atlantis")
    (got,) = agents_store.list_agents(db, ME, KEYS)
    assert got["brief"]["city"] == "Atlantis" and "Atlantis" in agents_store.city_problem(got["brief"])


# --- a run asked for by hand -----------------------------------------------------------------------

@pytest.fixture
def clock(monkeypatch):
    at = {"now": datetime(2026, 12, 30, 12, 0, tzinfo=timezone.utc)}
    monkeypatch.setattr(agents_store, "_now", lambda: at["now"].isoformat())

    def pass_(**time):
        at["now"] += timedelta(**time)
        return at["now"]
    return pass_


def finish(fs, agent, at):  # noqa: F811
    """As the runner leaves it."""
    stored(fs)[agent].update(last_run_at=at.isoformat(), run_started_at=at.isoformat(), run_requested_at=None)


def test_a_request_is_stored_and_not_doubled(db, fs, clock):
    agent = make(db)
    agents_store.request_run(db, ME, agent)
    assert stored(fs)[agent]["run_requested_at"] == clock().isoformat()
    with pytest.raises(agents_store.Refused, match="queued already"):
        agents_store.request_run(db, ME, agent)
    assert len(stored(fs)[agent]["run_requests"]) == 1


def allows(fs, **settings):  # noqa: F811
    """What the runner stored of its config at its last start."""
    fs.docs["aiui_runner"] = {"state": settings}


@pytest.mark.parametrize("stored_, gap", [(None, 5), ({"run_now_gap_minutes": 20.0}, 20), ({"run_now_gap_minutes": 1}, 1),
                                          ({"run_now_gap_minutes": "x", "run_now_per_day": -3}, 5), ({"busy": True}, 5)])
def test_no_run_by_hand_within_the_gap_of_the_last_one(db, fs, clock, stored_, gap):
    if stored_:
        allows(fs, **stored_)
    agent = make(db)
    finish(fs, agent, clock())
    clock(minutes=gap, seconds=-30)
    with pytest.raises(agents_store.Refused, match=f"again in 1 min: none within {gap} minutes? of its last run"):
        agents_store.request_run(db, ME, agent)
    clock(seconds=30)
    agents_store.request_run(db, ME, agent)
    # nor while one has begun and is not done
    stored(fs)[agent].update(run_requested_at=None, run_started_at=clock().isoformat())
    assert agents_store.list_agents(db, ME, KEYS)[0]["run"]["running"]
    with pytest.raises(agents_store.Refused, match="running now"):
        agents_store.request_run(db, ME, agent)


def test_a_double_click_queues_one_run_also_when_the_first_was_taken_at_once(db, fs, clock):
    agent = make(db)
    agents_store.request_run(db, ME, agent)
    clock(seconds=1)
    with pytest.raises(agents_store.Refused, match="queued already"):
        agents_store.request_run(db, ME, agent)
    stored(fs)[agent].update(run_requested_at=None, run_id=None)        # the runner had it, and it was over at once
    with pytest.raises(agents_store.Refused, match="again in 5 min"):
        agents_store.request_run(db, ME, agent)


@pytest.mark.parametrize("settings", [None, {"run_now_per_day": 0, "run_now_gap_minutes": 5.0}])
def test_0_a_day_is_no_limit_and_so_it_is_when_nothing_is_stored(db, fs, clock, settings):
    if settings:
        allows(fs, **settings)
    agent = make(db)
    for _ in range(12):
        agents_store.request_run(db, ME, agent)
        finish(fs, agent, clock())
        with pytest.raises(agents_store.Refused, match="again in 5 min"):       # the gap holds all the same
            agents_store.request_run(db, ME, agent)
        clock(minutes=5)
    assert agents_store.run_now_rule(agents_store.runner(db)) == "none within 5 minutes of its last run"


def test_the_runs_by_hand_a_day_are_what_the_runner_stored(db, fs, clock):
    allows(fs, run_now_per_day=3, run_now_gap_minutes=30.0)
    agent, other = make(db), make(db)
    for _ in range(3):
        agents_store.request_run(db, ME, agent)
        finish(fs, agent, clock())
        clock(hours=1)
    with pytest.raises(agents_store.Refused, match="again in 21 h: at most 3 runs a day by hand, and none within 30 minutes"):
        agents_store.request_run(db, ME, agent)
    agents_store.request_run(db, ME, other)                 # counted apart
    clock(hours=20, minutes=59)
    with pytest.raises(agents_store.Refused, match="again in 1 min"):
        agents_store.request_run(db, ME, agent)
    clock(minutes=1)
    agents_store.request_run(db, ME, agent)
    assert len(stored(fs)[agent]["run_requests"]) == 3      # the oldest is forgotten
    allows(fs, run_now_per_day=5, run_now_gap_minutes=0)    # another config, from the runner's next start on
    finish(fs, agent, clock())
    agents_store.request_run(db, ME, agent)


def test_two_tabs_do_not_ask_twice(db, fs, monkeypatch):
    agent = make(db)
    real, others = agents_store.run_state, []

    def slow(*args):
        got = real(*args)
        if not others:
            others.append(1)
            agents_store.request_run(db, ME, agent)
        return got
    monkeypatch.setattr(agents_store, "run_state", slow)
    with pytest.raises(agents_store.Refused, match="changed in that moment"):
        agents_store.request_run(db, ME, agent)
    assert len(stored(fs)[agent]["run_requests"]) == 1


@pytest.mark.parametrize("status", ["paused", "away", "deleting"])
def test_only_an_active_agent_can_be_run(db, fs, status):
    agent = make(db)
    stored(fs)[agent]["status"] = status
    with pytest.raises(agents_store.Refused, match="Only an active agent"):
        agents_store.request_run(db, ME, agent)
    assert not stored(fs)[agent].get("run_requested_at")


def test_a_pause_takes_the_request_back(db, fs):
    agent = make(db)
    agents_store.request_run(db, ME, agent)
    agents_store.pause(db, ME, agent)
    agents_store.pause(db, ME, agent, False)
    assert stored(fs)[agent]["run_requested_at"] is None


def test_run_now_on_the_page(db, fs, tab):
    agent = make(db)
    at = opened(AGENTS)
    setup(at)
    assert not button(at, f"agents_run_{agent}").disabled
    click(at, f"agents_run_{agent}")
    assert any(c.value.startswith("Queued: waiting for the runner (next check at ") for c in at.caption)
    assert button(at, f"agents_run_{agent}").disabled and stored(fs)[agent]["run_requested_at"]
    now = datetime.now(timezone.utc)
    stored(fs)[agent].update(run_requested_at=(now - timedelta(minutes=20)).isoformat())
    ran(at)
    assert any(c.value.startswith("Queued 20 minutes ago") for c in at.caption)
    fake_runner.run(db, KEYS, agent)
    ran(at)
    assert not any("Queued" in c.value for c in at.caption)
    again = button(at, f"agents_run_{agent}")
    assert again.disabled and again.label == "Run now (in 5 min)" and again.help == "None within 5 minutes of its last run."
    allows(fs, run_now_per_day=1, run_now_gap_minutes=0)
    again = button(ran(at), f"agents_run_{agent}")
    assert again.label.startswith("Run now (in 24 h") and again.help == "At most 1 run a day by hand."
    allows(fs, run_now_per_day=0, run_now_gap_minutes=0)
    assert not button(ran(at), f"agents_run_{agent}").disabled
    click(at, f"agents_pause_{agent}")
    assert button(at, f"agents_run_{agent}").disabled and button(at, f"agents_run_{agent}").label == "Run now" \
        and button(at, f"agents_run_{agent}").help == "A paused agent cannot be run."


def goes_on(fs, agent, seconds=0, **progress):  # noqa: F811
    """As the runner has it while the agent runs, begun so long ago."""
    began = datetime.now(timezone.utc) - timedelta(seconds=seconds)
    stored(fs)[agent].update(run_id="c" * 32, run_requested_at=None, run_started_at=began.isoformat(),
                             run_limit_at=(began + timedelta(minutes=12)).isoformat())
    fs.docs.setdefault(f"aiui_agents/{agent}/runs", {})["c" * 32] = {
        "owner": MINE, "created_at": began.isoformat(), "started_at": began.isoformat(),
        **({"progress": progress, "progress_at": datetime.now(timezone.utc).isoformat()} if progress else {})}


@pytest.mark.parametrize("seconds, progress, said", [
    (130, {"step": "search", "source": "facebook_marketplace", "n": 7, "of": 20}, "Searching 7 of 20 · Facebook Marketplace · 2 min 10 s"),
    (9, {"step": "plan"}, "Reading the brief · 9 s"), (200, {"step": "judge", "n": 2, "of": 4}, "Judging 2 of 4"),
    (300, {"step": "seal"}, "Saving results"), (1, {}, "Running now")])
def test_the_card_says_which_step_a_run_is_at(db, fs, tab, seconds, progress, said):
    agent = make(db)
    goes_on(fs, agent, seconds, **progress)
    at = opened(AGENTS)
    setup(at)
    shown = [c.value for c in at.caption]
    assert any(re.sub(r"\b(\d+) s$", lambda m: f"{int(m[1]) - late} s", c) == said for c in shown for late in range(8)), shown
    assert button(at, f"agents_run_{agent}").disabled
    with pytest.raises(agents_store.Refused, match="running now|again in"):
        agents_store.request_run(db, ME, agent)
    assert not agents_store.results(db, ME, agent)["runs"]          # it is none to open yet


NINE = datetime(2026, 12, 30, 14, 2, 30, tzinfo=timezone.utc)       # 9:02:30 in Montréal


@pytest.mark.parametrize("asked, runner, said", [
    (1, {"started_at": 2.5, "limit_at": -9.5, "busy": False}, "Queued: waiting for the runner (next check at 9:05)"),
    (1, {}, "Queued: waiting for the runner (next check at 9:05)"),
    (1, {"started_at": 12.5, "limit_at": -4, "busy": True}, "Queued: another run is in progress (since 8:50)"),
    (11, {"started_at": 12.5, "limit_at": -4, "busy": True}, "Queued: another run is in progress (since 8:50)"),
    # a runner that died at it, long over its limit
    (20, {"started_at": 32.5, "limit_at": 20.5, "busy": True}, "Queued 20 minutes ago: the runner has not looked since 8:30"),
    (20, {}, "Queued 20 minutes ago: the runner is busy, or it is not running")])
def test_what_a_queued_agent_waits_for_is_said(asked, runner, said):
    ago = lambda minutes: NINE - timedelta(minutes=minutes)         # noqa: E731
    db_ = SimpleNamespace(collection=lambda c: SimpleNamespace(document=lambda d: SimpleNamespace(get=lambda: SimpleNamespace(
        exists=bool(runner), to_dict=lambda: {k: v if k == "busy" else ago(v).isoformat() for k, v in runner.items()}))))
    with pytest.MonkeyPatch.context() as m:
        m.setattr(agents_store, "_now", NINE.isoformat)
        runner_ = agents_store.runner(db_)
    assert as_read(agents_shared.queue_in_words({"queued": ago(asked)}, runner_, NINE)) == said


@pytest.mark.parametrize("step, silent, limit, said", [
    ("search", 0, 9, "Searching 7 of 20 · Kijiji · 5 min 0 s"), ("search", 2.9, 9, "Searching 7 of 20 · Kijiji · 5 min 0 s"),
    ("search", 3, 9, "No progress for 3 min (step: searching)"), ("judge", 4.5, 9, "No progress for 4 min (step: judging)"),
    (None, 5, 9, "No progress for 5 min (step: starting)"), ("search", 0, -1, "Run over its time limit"),
    ("judge", 4, -1, "Run over its time limit"), ("seal", 0, None, "Saving results")])
def test_a_run_that_stands_still_or_is_over_its_time_says_so(step, silent, limit, said):
    run = {"started": NINE - timedelta(minutes=5), "limit": None if limit is None else NINE + timedelta(minutes=limit),
           "progress": {"step": step, "source": "kijiji", "n": 7, "of": 20} if step else {},
           "progress_at": NINE - timedelta(minutes=silent) if step else None}
    assert agents_shared.progress_in_words(run, NINE) == said


def test_an_agent_is_said_to_run_only_once_the_runner_began_it(db, fs, tab):
    """While the runner is at another agent, this one is queued; then the card changes by itself."""
    agent = make(db)
    now = datetime.now(timezone.utc)
    fs.docs["aiui_runner"] = {"state": {"started_at": now.isoformat(), "limit_at": (now + timedelta(minutes=12)).isoformat(), "busy": True}}
    agents_store.request_run(db, ME, agent)
    at = opened(AGENTS)
    setup(at)
    shown = [c.value for c in at.caption]
    assert any(c.startswith("Queued: another run is in progress (since ") for c in shown) and "Running now" not in shown
    goes_on(fs, agent, 1)
    assert "Running now" in [c.value for c in ran(at).caption]


def test_the_card_looks_again_every_5_seconds_until_the_run_ends(db, fs, tab, monkeypatch):
    every, drawn = [], []

    def fragment(run_every=None):
        def wrap(fn):
            def go(*args):
                drawn.append(run_every)
                return fn(*args)
            return go
        every.append(run_every)
        return wrap
    monkeypatch.setattr(st, "fragment", fragment)
    agent = make(db)
    at = opened(AGENTS)
    setup(at)
    assert set(every) == {5} and not drawn                          # nothing runs: nothing is looked at again
    goes_on(fs, agent, 5, step="seal")
    ran(at)
    assert drawn == [5] and "Saving results" in [c.value for c in at.caption]
    stored(fs)[agent]["run_id"] = None
    ran(at)
    assert drawn == [5] and "Saving results" not in [c.value for c in at.caption]


def test_the_page_is_drawn_again_when_the_run_has_ended(db, fs, tab, monkeypatch):
    agent = make(db)
    goes_on(fs, agent, 5, step="seal")
    real, looks = agents_store.run_of, []

    def run_of(*args):                      # it ends between the page and the look at it
        looks.append(1)
        stored(fs)[agent]["run_id"] = None
        return real(*args)
    monkeypatch.setattr(agents_store, "run_of", run_of)
    at = opened(AGENTS)
    setup(at)
    assert looks == [1] and "Saving results" not in [c.value for c in at.caption]


def test_a_store_that_cannot_be_read_does_not_draw_the_page_over_and_over(db, fs, tab, monkeypatch):
    goes_on(fs, make(db), 5, step="seal")
    looks = []

    def down(*args):
        looks.append(1)
        raise RuntimeError("down")
    monkeypatch.setattr(agents_store, "run_of", down)
    at = opened(AGENTS)
    setup(at)
    assert looks == [1] and "Running now" in [c.value for c in at.caption]


# --- the schedule -------------------------------------------------------------------------------------

DAILY = {"every": "day", "at": "09:00", "tz": "America/Toronto"}


def test_a_schedule_is_stored_encrypted_with_the_first_run(db, fs, clock):
    now = clock()                                           # 2026-12-30 12:00 UTC, 7:00 in Toronto
    first, second = make(db), agents_store.create(db, ME, KEYS, BRIEF, "x", schedule=DAILY)
    assert stored(fs)[first]["next_run_at"] == now.isoformat()                          # at once
    assert stored(fs)[second]["next_run_at"] == "2026-12-30T14:00:00+00:00"             # at nine
    assert KEYS.open_schedule(MINE, second, stored(fs)[second]["schedule"]) == DAILY
    assert "Toronto" not in repr(stored(fs)) and "09:00" not in repr(stored(fs)[second])
    for wrong in ({"every": "hours", "hours": 1}, {"every": "month", "at": "09:00", "day": 29}):
        with pytest.raises(agents_store.Refused, match="must be from"):
            agents_store.edit(db, ME, KEYS, first, BRIEF, "x", wrong)


def test_only_another_schedule_moves_the_next_run(db, fs, clock):
    agent = make(db)
    finish(fs, agent, clock())
    stored(fs)[agent]["next_run_at"] = kept = clock(hours=4).isoformat()
    clock(hours=-3)
    agents_store.edit(db, ME, KEYS, agent, {**BRIEF, "target": 1}, "x", {**agents_store.schedules.DEFAULT, "tz": "Europe/Paris"})
    assert stored(fs)[agent]["next_run_at"] == kept
    agents_store.edit(db, ME, KEYS, agent, BRIEF, "x", {"every": "hours", "hours": 6})
    assert stored(fs)[agent]["next_run_at"] == clock(hours=5).isoformat()               # from its last run
    agents_store.edit(db, ME, KEYS, agent, BRIEF, "x", DAILY)
    assert stored(fs)[agent]["next_run_at"] == "2026-12-31T14:00:00+00:00"


def test_a_paused_agent_has_no_next_run_and_a_resumed_one_misses_none(db, fs, clock):
    agent = agents_store.create(db, ME, KEYS, BRIEF, "x", schedule=DAILY)

    def coming():
        return agents_store.list_agents(db, ME, KEYS)[0]["run"]["next"]
    assert coming()
    agents_store.pause(db, ME, agent)
    assert coming() is None
    clock(days=5, hours=10)
    agents_store.pause(db, ME, agent, False, KEYS)
    assert coming().isoformat() == "2027-01-05T14:00:00+00:00"          # not at once, for the days it missed


def test_a_request_leaves_the_next_run(db, fs):
    agent = agents_store.create(db, ME, KEYS, BRIEF, "x", schedule=DAILY)
    before = stored(fs)[agent]["next_run_at"]
    agents_store.request_run(db, ME, agent)
    assert stored(fs)[agent]["next_run_at"] == before


def test_the_schedule_on_the_page(db, fs, tab):
    at = opened(AGENTS)
    setup(at)
    click(at, "agents_new")
    click(at, "agents_kind_go")
    assert any(c.value == "Deals often sell within days; daily or more often finds the most." for c in at.caption)
    hours = next(n for n in at.number_input if n.key == "agents_hours_new")
    assert (hours.value, hours.min, hours.max) == (4, 2, 24)
    chosen(at, "every", "month")
    assert next(n for n in at.number_input if n.key == "agents_day_new").max == 28
    chosen(at, "every", "week")
    # the day after tomorrow: on the day itself, after 9:00, the next run is a week away and has a date for its name
    day = (datetime.now(schedules.zone("America/Toronto")).weekday() + 2) % 7
    next(s for s in at.selectbox if s.key == "agents_weekday_new").set_value(day)
    filled(at)
    assert said(at) == ["The agent was created."]
    (agent,) = stored(fs)
    assert KEYS.open_schedule(MINE, agent, stored(fs)[agent]["schedule"]) == {
        "every": "week", "day": day, "at": "09:00", "tz": "America/Toronto"}
    captions = [as_read(c.value) for c in at.caption]
    assert any(f"every {schedules.DAYS[day]} at 9:00" in c for c in captions)
    assert any(c.startswith(f"Next run: {schedules.DAYS[day][:3]}") and c.endswith("9:00") for c in captions)
    click(at, f"agents_pause_{agent}")
    assert not any("Next run" in c.value for c in at.caption)
    click(at, f"agents_edit_{agent}")
    assert next(s for s in at.selectbox if s.key == f"agents_weekday_{agent}").value == day


# --- the plan on the card ---------------------------------------------------------------------------

def test_the_card_shows_the_caveat_of_an_item_beside_it(db, fs, tab, monkeypatch):
    agent, p40 = make(db), "Nvidia Tesla P40 24GB"
    monkeypatch.setattr(fake_runner, "PLAN", {**fake_runner.PLAN, "items": [p40, "RTX 3090"],
                                              "caveats": {p40: "no display output, passive cooling"}})
    fake_runner.run(db, KEYS, agent)
    at = opened(AGENTS)
    setup(at)
    assert any(t.value.startswith("Searching for: Nvidia Tesla P40 24GB (no display output, passive cooling), RTX 3090\n") for t in at.text)


def test_the_card_shows_the_plan_until_the_brief_is_edited(db, fs, tab):
    agent = make(db)
    at = opened(AGENTS)
    setup(at)
    soon = "Plan: made at the next run"
    assert soon in [t.value for t in at.text] and not any("Searching for" in t.value for t in at.text)
    fake_runner.run(db, KEYS, agent)
    ran(at)
    assert "\n".join(["Searching for: RTX 4060 Ti 16 GB, RTX 4070", "Must have: 16 GB", "Not: laptop",
                      "Counts as a bundle: a gaming PC that has the card"]) in [t.value for t in at.text]
    assert soon not in [t.value for t in at.text]
    assert "4070" not in repr(stored(fs))
    agents_store.edit(db, ME, KEYS, agent, {**BRIEF, "km": 70}, "x")            # another distance: the same plan
    assert agents_store.list_agents(db, ME, KEYS)[0]["plan"]
    agents_store.edit(db, ME, KEYS, agent, {**BRIEF, "what": "a bike"}, "x")
    assert agents_store.list_agents(db, ME, KEYS)[0]["plan"] is None
    ran(at)
    assert soon in [t.value for t in at.text] and not any("Searching for" in t.value for t in at.text)


@pytest.mark.parametrize("why, shown", [
    ("none running", "no model was running"), ("no models named", "no model was running"),
    ("unusable answer", "the model's plan could not be used"), ("daily limit of the owner", "daily limit of the owner")])
def test_the_card_says_when_matching_was_basic(db, fs, tab, why, shown):
    agent = make(db)
    stored(fs)[agent]["plan"] = KEYS.seal_plan(MINE, agent, {
        "of": KEYS.brief_mark(MINE, agent, agents_store.checked(BRIEF)), "plan": None, "basic": why, "turn": 0})
    at = opened(AGENTS)
    setup(at)
    assert f"Last run: basic matching ({shown})" in [c.value for c in at.caption]


# --- the secret ----------------------------------------------------------------------------------

def test_without_the_secret_the_page_says_so_and_nothing_is_made(db, fs, tab, monkeypatch):
    mine = make(db)
    for value in (None, "", "short"):
        if value is None:
            monkeypatch.delenv("AIUI_AGENT_KEY")
        else:
            monkeypatch.setenv("AIUI_AGENT_KEY", value)
        assert agents_store.keys({}) is None
    with pytest.raises(agents_store.Refused, match="not enabled yet"):
        agents_store.create(db, ME, agents_store.keys({}), BRIEF, "x")
    with pytest.raises(agents_store.Refused, match="not enabled yet"):
        agents_store.edit(db, ME, None, mine, BRIEF, "x")
    assert len(stored(fs)) == 1
    at = opened(AGENTS)
    setup(at)
    assert [i.value for i in at.info] == ["Agents are not enabled yet"]
    assert not [b for b in at.button if b.key == "agents_new"]
    click(at, f"agents_pause_{mine}")                   # what does not take it still works
    assert stored(fs)[mine]["status"] == "paused"


def test_the_cloud_reads_the_secret_and_never_the_variable(monkeypatch):
    asked = []

    def secret(project, name):
        asked.append((project, name))
        if len(asked) == 1:
            raise RuntimeError("NotFound")
        return SECRET + "\n"
    monkeypatch.delenv("AIUI_DEV_LOCAL", raising=False)
    monkeypatch.setenv("AIUI_AGENT_KEY", "a fake value that must not be used")
    monkeypatch.setattr(session_store, "_cached_secret", secret)
    monkeypatch.setattr(session_store, "_adc_project", lambda cfg: "p")
    assert agents_store.keys({}) is None
    assert agents_store.keys({}).kid == KEYS.kid
    assert agents_store.keys({"secret_agent_key": "another"}).kid == KEYS.kid
    assert asked == [("p", "aiui-agent-key")] * 2 + [("p", "another")]


# --- the owner's public key ---------------------------------------------------------------------------

def test_the_public_key_is_stored_at_an_unlock_and_replaced_by_another(db, fs):
    raw = bytes(db.private[ME].public_key)
    first = dict(fs.docs["users"][MINE])
    assert first["agent_results_key"]["key"] == raw
    assert not agents_store.unlocked(db, ME, raw)
    assert fs.docs["users"][MINE]["agent_results_key"] == first["agent_results_key"]
    assert fs.docs["users"][MINE]["agents_unlocked_at"] > first["agents_unlocked_at"]
    assert agents_store.unlocked(db, ME, b"\7" * 32)
    assert fs.docs["users"][MINE]["agent_results_key"]["key"] == b"\7" * 32
    with pytest.raises(ValueError):
        agents_store.unlocked(db, ME, b"short")


def test_no_agent_without_a_public_key(db, fs):
    del fs.docs["users"][MINE]["agent_results_key"]
    with pytest.raises(agents_store.Refused, match="your key for results"):
        make(db)
    assert not stored(fs)


def test_the_browser_is_asked_after_an_unlock_until_it_answers(db, fs, tab, monkeypatch):
    asked, answer = [], [None]

    def component():
        def mount(key, data, on_public_change, **kw):
            asked.append((key, data))
            if answer[0]:
                on_public_change()
        return mount
    monkeypatch.setattr(agents_browser, "_component", component)
    monkeypatch.setattr(agents_browser, "_said", lambda key, name: answer[0])
    del fs.docs["users"][MINE]["agent_results_key"]
    at = opened(HUB)
    assert not asked                                    # not while it is locked
    setup(at)
    assert asked and "agent_results_key" not in fs.docs["users"][MINE]
    for bad in ("", "not base64!", base64.b64encode(b"short").decode()):
        answer[0] = bad
        ran(at)
        assert "agent_results_key" not in fs.docs["users"][MINE]
    answer[0] = base64.b64encode(b"\5" * 32).decode()
    ran(at)
    assert fs.docs["users"][MINE]["agent_results_key"]["key"] == b"\5" * 32
    n = len(asked)
    ran(at)
    assert len(asked) == n
    given = json.dumps([d for _, d in asked])           # only what is stored, never a key
    assert set(asked[0][1]) == {"locked"} and tab.stored not in given
    dek = vault.unwrap(fs.docs["users"][MINE]["encryption_key"], vault.parse(tab.stored), MINE)
    assert agent_format.b64(dek) not in given


# --- results and the badge -----------------------------------------------------------------------------

def test_a_result_is_stored_sealed_and_the_page_gives_it_as_it_is(db, fs):
    agent = make(db)
    ids = fake_runner.run(db, KEYS, agent)
    said = repr({k: v for k, v in fs.docs.items() if k.startswith("aiui_agents/")})
    assert "RTX 4060" not in said and "example.com" not in said and "blocked" not in said
    got = agents_store.results(db, ME, agent)
    assert [r["id"] for r in got["results"]] == ids and len(got["runs"]) == 1
    box = nacl_public.SealedBox(db.private[ME])
    opened_ = json.loads(box.decrypt(base64.b64decode(got["results"][0]["sealed"])))
    assert opened_["content"]["title"] == fake_runner.FINDS[0]["title"]
    with pytest.raises(Exception):
        nacl_public.SealedBox(db.private[OTHER]).decrypt(base64.b64decode(got["results"][0]["sealed"]))


def test_the_badge_counts_what_is_unread_over_all_agents(db, fs, tab):
    def badge(at):
        return [p.label for p in at.sidebar.page_link if p.label.startswith("Agents")]
    one, two = make(db), make(db)
    theirs = make(db, OTHER)
    at = opened(HUB)
    setup(at)
    assert badge(at) == ["Agents"]
    ids = fake_runner.run(db, KEYS, one)
    fake_runner.run(db, KEYS, two, finds=fake_runner.FINDS[:1])
    others = fake_runner.run(db, KEYS, theirs)
    agents_store.forget_unread()
    assert badge(ran(at)) == ["Agents :primary-badge[5]"]
    agents_store.mark_read(db, ME, one, ids[:3] + others + ["nothing", 7, None])
    agents_store.forget_unread()
    assert badge(ran(at)) == ["Agents :primary-badge[2]"]
    assert all(d["unread"] for d in fs.docs[f"aiui_agents/{theirs}/results"].values())
    agents_store.mark_read(db, ME, one, ids)
    agents_store.delete(db, ME, two)
    agents_store.forget_unread()
    assert badge(ran(at)) == ["Agents"]


def test_a_badge_that_cannot_be_counted_is_no_badge(db, monkeypatch):
    def down(*a):
        raise RuntimeError("store is down")
    monkeypatch.setattr(agents_store, "_of", down)
    assert agents_store.unread(db, ME) == 0


# --- from the results to the list and back -------------------------------------------------------------------

LINK = "← All agents"


def lists(at):
    """The agents whose results are open, as the buttons and the links of the cards have it."""
    shut = [str(b.key).split("_")[-1] for b in at.button if b.label == "Hide results"]
    assert [str(b.key) for b in at.button if b.label == LINK] == [f"agents_all_{end}_{i}" for i in shut for end in ("top", "bottom")]
    assert ("results" in at.query_params) == bool(shut)
    return shut


@pytest.fixture
def two(db, tab, monkeypatch):
    """The page with two agents, and which results the browser is given to draw."""
    ids, drawn = [make(db), make(db)], []
    monkeypatch.setattr(agents_browser, "show_results", lambda client, user, agent, say, **more: (drawn.append(agent), st.markdown("RESULTS")))
    at = opened(AGENTS)
    setup(at)
    return at, ids, drawn


def test_the_link_of_the_sidebar_always_goes_to_the_list(two, db):
    at, (one, _), _ = two
    assert lists(click(at, f"agents_results_{one}")) == [one]
    at.query_params.clear()                     # what the browser asks for: the page, without what its address had
    assert lists(ran(at)) == [] and lists(ran(at)) == []
    assert {f"agents_results_{i}" for i in two[1]} <= {b.key for b in at.button}


@pytest.mark.parametrize("end", ["top", "bottom"])
def test_both_links_go_back_to_the_list(two, end):
    at, (one, _), _ = two
    click(at, f"agents_results_{one}")
    order = [e.key if e.type == "button" else e.value for e in at.main if e.type in ("button", "markdown")]
    assert order.index(f"agents_all_top_{one}") < order.index("RESULTS") < order.index(f"agents_all_bottom_{one}")
    assert lists(click(at, f"agents_all_{end}_{one}")) == []


def test_only_the_results_of_one_agent_are_open(two):
    at, (one, other), drawn = two
    click(at, f"agents_results_{one}")
    drawn.clear()
    before = dict(at.query_params)
    assert lists(click(at, f"agents_results_{other}")) == [other] and drawn == [other]
    assert dict(at.query_params) == before      # no new address: "back" goes to the list, and not to the first one
    assert lists(click(at, f"agents_results_{other}")) == []


def test_forward_opens_them_again_and_an_old_address_opens_nothing(two, db):
    at, (one, _), _ = two
    at.query_params["results"] = "open"         # a page that was loaded again, or a bookmark
    assert lists(ran(at)) == []
    click(at, f"agents_results_{one}")
    at.query_params.clear()                     # back
    assert lists(ran(at)) == []
    at.query_params["results"] = "open"         # and forward
    assert lists(ran(at)) == [one]
    agents_store.delete(db, ME, one)
    assert lists(ran(at)) == []


# --- the page ---------------------------------------------------------------------------------------------

def button(at, key):
    return next(b for b in at.button if b.key == key)


def said(at):
    return [m.value for kind in (at.success, at.error, at.warning, at.info) for m in kind]


def filled(at, agent="new", name=None, **more):
    brief = {**BRIEF, **more}
    next(t for t in at.text_area if t.key == f"agents_what_{agent}").set_value(brief["what"])
    if name is not None:
        fill(at, f"agents_name_{agent}", name)
    next(s for s in at.selectbox if s.key == f"agents_city_{agent}").set_value(brief["city"] or None)
    fill(at, f"agents_target_{agent}", str(brief["target"]))
    fill(at, f"agents_minimum_{agent}", str(brief.get("minimum") or ""))
    next(n for n in at.number_input if n.key == f"agents_km_{agent}").set_value(brief["km"])
    return click(at, f"agents_save_{agent}")


def test_create_edit_pause_resume_and_delete_on_the_page(db, fs, tab):
    at = opened(AGENTS)
    setup(at)
    assert [c.value for c in at.caption][0] == (
        "The brief is readable by the server so it can search; saved results open only with "
        "your key.")
    click(at, "agents_new")
    assert at.radio[0].options == ["Deal finder", "Grocery planner"] and not at.text_area      # the kind first
    click(at, "agents_kind_go")
    assert next(n for n in at.number_input if n.key == "agents_multiple_new").value == 2.0
    assert [c.label for c in at.checkbox] == ["Kijiji", "Facebook Marketplace", "Shopping search", "Web"]
    filled(at, city="")                                 # refused, and nothing typed is lost
    assert said(at)[-1].startswith("Give a city") and not stored(fs)
    assert at.text_area[0].value == BRIEF["what"]
    assert "For bundles only" in next(n for n in at.number_input if n.key == "agents_multiple_new").help
    assert any("A model on the rig reads the whole brief" in c.value and 'begin a line with "also"' in c.value for c in at.caption)
    name = next(t for t in at.text_input if t.key == "agents_name_new")
    assert name.value == "A SECRETWORD graphics card"               # from the first line of the brief
    filled(at, name=" ")
    assert said(at)[-1] == "Give the agent a name." and not stored(fs)
    filled(at, name="My cards", what="Another card", target="")     # and then it is the owner's
    assert next(t for t in at.text_input if t.key == "agents_name_new").value == "My cards"
    filled(at, target="250,100")
    assert said(at)[-1].startswith("The target price must be a plain amount") and not stored(fs)
    filled(at, target="250", minimum="50.5")
    assert said(at) == ["The agent was created."]
    (agent,) = stored(fs)
    assert "My cards" in [t.value for t in at.text] and "Deal finder" in [c.value for c in at.caption]
    assert any("Target: \\$250.00 · Minimum: \\$50.50 · single items up to \\$300.00 · bundles up to \\$500.00 · Montréal + 50 km · "
               "ships from Canada" in c.value for c in at.caption)

    click(at, f"agents_edit_{agent}")
    assert at.text_area[0].value == BRIEF["what"]
    assert [next(t for t in at.text_input if t.key == f"agents_{n}_{agent}").value
            for n in ("target", "minimum")] == ["250.00", "50.50"]
    filled(at, agent, target=350)
    assert any("Target: \\$350.00 · single items up to \\$420.00" in c.value for c in at.caption)      # and no minimum
    assert said(at) == ["The brief was saved."]
    assert agents_store.list_agents(db, ME, KEYS)[0]["brief"]["target"] == 350.0

    click(at, f"agents_pause_{agent}")
    assert stored(fs)[agent]["status"] == "paused" and said(at) == ["The agent is paused."]
    assert fake_runner.run(db, KEYS, agent) == "not active"
    click(at, f"agents_pause_{agent}")
    assert stored(fs)[agent]["status"] == "active"
    fake_runner.run(db, KEYS, agent)

    click(at, f"agents_delete_{agent}")
    assert stored(fs)                                   # it asks first
    click(at, f"agents_unsure_{agent}")
    assert stored(fs) and not at.warning
    click(at, f"agents_delete_{agent}")
    click(at, f"agents_sure_{agent}")
    assert said(at) == ["The agent was deleted."]
    assert not [c for c, docs in fs.docs.items() if c.startswith("aiui_agents") and docs]


def chosen(at, name, value, agent="new"):
    next(s for s in at.selectbox if s.key == f"agents_{name}_{agent}").set_value(value)
    return ran(at)


def form(at):
    """The headings and the fields of the form, in their order."""
    def walk(node):
        for child in getattr(node, "children", {}).values():
            yield child
            yield from walk(child)
    out = []
    for e in walk(at.main):
        if e.type == "markdown" and e.value in ("Prices", "Delivery", "Sources", "Schedule"):
            out.append(e.value)
        elif str(getattr(e, "key", None) or "").endswith("_new") and not e.key.startswith("aiui_"):
            out.append(e.key.removeprefix("agents_").removesuffix("_new"))
    return out


def new_form(db, tab):
    at = opened(AGENTS)
    setup(at)
    click(at, "agents_new")
    return click(at, "agents_kind_go")


PRICES = ["what", "name", "Prices", "target", "minimum", "stretch", "multiple", "Delivery", "delivery"]
REST = ["Schedule", "every", "hours", "save", "cancel"]


@pytest.mark.parametrize("delivery, fields", [
    ("both", ["ships_from", "city", "km", "Sources", "source_kijiji", "source_facebook", "source_shopping", "source_web"]),
    ("pickup", ["city", "km", "Sources", "source_kijiji", "source_facebook"]),
    ("shipped", ["ships_from", "Sources", "source_shopping", "source_web"])])
def test_the_groups_of_the_form_and_what_each_delivery_asks(db, tab, delivery, fields):
    at = new_form(db, tab)
    chosen(at, "delivery", delivery)
    assert form(at) == [*PRICES, *fields, *REST]


def test_what_the_delivery_hides_is_kept(db, fs, tab):
    at = new_form(db, tab)

    def box(source, agent="new"):
        return next(c for c in at.checkbox if c.key == f"agents_source_{source}_{agent}")
    next(t for t in at.text_area if t.key == "agents_what_new").set_value("a card")
    fill(at, "agents_target_new", "100")
    next(s for s in at.selectbox if s.key == "agents_city_new").set_value("Longueuil")
    next(n for n in at.number_input if n.key == "agents_km_new").set_value(35)
    box("facebook").uncheck()
    ran(at)
    chosen(at, "delivery", "shipped")
    next(s for s in at.selectbox if s.key == "agents_ships_from_new").set_value("us")
    box("web").uncheck()
    ran(at)
    chosen(at, "delivery", "pickup")                    # back, and nothing is lost
    assert next(s for s in at.selectbox if s.key == "agents_city_new").value == "Longueuil"
    assert next(n for n in at.number_input if n.key == "agents_km_new").value == 35 and not box("facebook").value
    chosen(at, "delivery", "shipped")
    assert next(s for s in at.selectbox if s.key == "agents_ships_from_new").value == "us" and not box("web").value
    click(at, "agents_save_new")
    assert said(at) == ["The agent was created."]
    (one,) = agents_store.list_agents(db, ME, KEYS)
    brief = one["brief"]
    assert (brief["delivery"], brief["city"], brief["km"], brief["ships_from"], brief["sources"]) == (
        "shipped", "Longueuil", 35, "us", ["kijiji", "shopping"])
    assert any(c.value.endswith("ships from Canada or US · Shopping search · every 4 hours") for c in at.caption)
    click(at, f"agents_edit_{one['id']}")               # and an edit begins with it
    chosen(at, "delivery", "both", one["id"])
    assert next(s for s in at.selectbox if s.key == f"agents_city_{one['id']}").value == "Longueuil"
    assert box("kijiji", one["id"]).value and not box("facebook", one["id"]).value
    next(n for n in at.number_input if n.key == f"agents_km_{one['id']}").set_value(99)
    click(at, f"agents_cancel_{one['id']}")             # but not with what was typed and cancelled
    click(at, f"agents_edit_{one['id']}")
    chosen(at, "delivery", "both", one["id"])
    assert next(n for n in at.number_input if n.key == f"agents_km_{one['id']}").value == 35


def test_a_hidden_source_alone_is_refused():
    for delivery, sources, names in (("shipped", ["kijiji", "facebook"], "Shopping search or Web"),
                                     ("pickup", ["shopping", "web"], "Kijiji or Facebook Marketplace")):
        with pytest.raises(agents_store.Refused, match=f"for {delivery} only: {names}"):
            agents_store.checked({**BRIEF, "delivery": delivery, "sources": sources})
    old = agents_store.checked({**BRIEF, "delivery": "shipped", "city": "Atlantis"})
    assert old["city"] == "Atlantis"                    # hidden, so kept as it was


@pytest.mark.parametrize("had, has", [
    (["shopping"], ["facebook", "shopping"]), (["kijiji", "web"], ["kijiji", "web"]),
    (["kijiji", "shopping", "web"], ["kijiji", "facebook", "shopping", "web"])])
def test_facebook_is_a_source_of_agents_that_had_shopping_search(db, fs, had, has):
    agent = make(db)
    old = {k: v for k, v in agents_store.checked({**BRIEF, "sources": had}).items() if k != "v"}
    stored(fs)[agent]["brief"] = KEYS.seal_brief(MINE, agent, old)
    (got,) = agents_store.list_agents(db, ME, KEYS)
    assert got["brief"]["sources"] == has == KEYS.open_brief(MINE, agent, stored(fs)[agent]["brief"])["sources"]
    assert not got["notice"]
    agents_store.edit(db, ME, KEYS, agent, {**got["brief"], "sources": ["shopping"]}, "x")
    assert agents_store.list_agents(db, ME, KEYS)[0]["brief"]["sources"] == ["shopping"]       # its owner's choice stays


def test_the_form_asks_only_what_the_delivery_needs(db, fs, tab):
    at = opened(AGENTS)
    setup(at)
    click(at, "agents_new")
    click(at, "agents_kind_go")

    def asked():
        return {f.key.removesuffix("_new").removeprefix("agents_") for f in (*at.number_input, *at.selectbox)
                } & {"city", "km", "ships_from"}
    assert at.selectbox[0].value == "both" and asked() == {"city", "km", "ships_from"}
    assert next(s for s in at.selectbox if s.key == "agents_ships_from_new").value == "ca"
    chosen(at, "delivery", "pickup")
    assert asked() == {"city", "km"}
    chosen(at, "delivery", "shipped")
    assert asked() == {"ships_from"}
    next(t for t in at.text_area if t.key == "agents_what_new").set_value("a card")
    next(s for s in at.selectbox if s.key == "agents_ships_from_new").set_value("us")
    fill(at, "agents_target_new", "100")
    click(at, "agents_save_new")
    assert said(at) == ["The agent was created."]
    (one,) = agents_store.list_agents(db, ME, KEYS)
    assert (one["brief"]["delivery"], one["brief"]["ships_from"]) == ("shipped", "us")
    assert any("ships from Canada or US" in c.value and "km" not in c.value for c in at.caption)


@pytest.mark.parametrize("typed, stored_as", [
    ("Longeuil", "Longueuil"), ("Montreal", "Montréal"), ("montréal, QC", "Montréal"), ("trois rivieres", "Trois-Rivières"),
    ("Missisauga", "Mississauga"), ("Quebec City", "Québec"), ("New York", None), ("Boston", None), ("Atlantis", None), ("", None)])
def test_a_city_is_known_however_it_is_written(typed, stored_as):
    assert places.city(typed) == stored_as


def test_a_city_that_cannot_be_used_is_refused(db, fs):
    with pytest.raises(agents_store.Refused, match='"Atlantis" is not a place that agents know'):
        make(db, city="Atlantis")
    for delivery in ("both", "pickup"):
        with pytest.raises(agents_store.Refused, match="^Pickup search isn't available near Vancouver yet; use Shipped only$"):
            make(db, city="vancouver", delivery=delivery)
    assert not stored(fs)
    make(db, city="vancouver", delivery="shipped")
    make(db, city="Longeuil")
    assert [a["brief"]["city"] for a in agents_store.list_agents(db, ME, KEYS)] == ["Vancouver", "Longueuil"]


def test_the_card_asks_to_fix_an_unknown_city(db, fs, tab):
    agent = make(db)
    old = {**agents_store.checked(BRIEF), "city": "Atlantis"}
    stored(fs)[agent]["brief"] = KEYS.seal_brief(MINE, agent, old)
    at = opened(AGENTS)
    setup(at)
    assert [m.value for m in at.warning] == [
        '"Atlantis" is not a place that agents know, so Kijiji and Facebook Marketplace are not searched. '
        "Edit the agent to choose a city."]
    click(at, f"agents_edit_{agent}")
    field = next(s for s in at.selectbox if s.key == f"agents_city_{agent}")
    assert field.value is None and "Longueuil" in field.options
    assert field.proto.accept_new_options       # "Longeuil" can be typed too; the test's page cannot
    filled(at, agent, city="Longueuil", minimum="")
    assert said(at) == ["The brief was saved."]
    assert any("Longueuil + 50 km" in c.value for c in at.caption)


def test_the_page_offers_no_fourth_agent(db, tab):
    for _ in range(3):
        make(db)
    at = opened(AGENTS, agents_form="new")
    setup(at)
    assert not [b for b in at.button if b.key in ("agents_new", "agents_save_new")]
    assert any("the most there can be" in c.value for c in at.caption)


def test_the_page_is_behind_the_unlock_screen(db, tab):
    make(db)
    setup(opened(AGENTS))
    tab.stored = None
    at = opened(AGENTS)
    assert titles(at) == ["Unlock your chats"] and "SECRETWORD" not in str(at)


def test_a_delete_that_stops_midway_can_be_done_again(db, fs, monkeypatch):
    agent = make(db)
    fake_runner.run(db, KEYS, agent)
    monkeypatch.setattr(agents_store, "PARTS", ("results", "a/b/c"))
    monkeypatch.setattr(type(db.collection("x").document("y")), "collection",
                        lambda self, name, real=type(db.collection("x").document("y")).collection:
                        real(self, name) if "/" not in name else 1 / 0)
    with pytest.raises(ZeroDivisionError):
        agents_store.delete(db, ME, agent)
    assert stored(fs)[agent]["status"] == "deleting"
    assert fake_runner.run(db, KEYS, agent) == "not active"
    with pytest.raises(agents_store.Refused, match="being deleted"):
        agents_store.pause(db, ME, agent, False)
    monkeypatch.setattr(agents_store, "PARTS", ("results", "runs", "memory", "hidden"))
    agents_store.delete(db, ME, agent)
    assert not [c for c, docs in fs.docs.items() if c.startswith("aiui_agents") and docs]


# --- a lost key, and an owner who is away -------------------------------------------------------------------

def test_starting_over_names_the_agents_and_deletes_them(db, fs, tab, bucket):
    setup(opened())
    tab.stored = None
    fake_runner.run(db, KEYS, make(db)), make(db)
    theirs = make(db, OTHER)
    at = click(opened(), "vault_lost")
    assert "saved chats and files, and your 2 agents with all results." in at.warning[0].value
    click(fill(at, "vault_typed", "DELETE"), "vault_start_over_go")
    assert "Deleted 2 agents." in at.success[0].value
    assert set(stored(fs)) == {theirs} and not [c for c, docs in fs.docs.items()
                                                if c.startswith("aiui_agents/") and docs]
    assert not {"agent_results_key", "agents_unlocked_at", "encryption_key"} & set(fs.docs["users"][MINE])
    assert fs.docs["users"][THEIRS]["agent_results_key"]


def test_deleting_all_chats_names_the_agents_too(db, fs, tab, bucket):
    at = opened(ACCOUNT)
    setup(at)
    assert not any("agent" in m.value for m in at.markdown)
    make(db)
    ran(at)
    assert any("attached files, and your 1 agent with all results." in m.value for m in at.markdown)
    click(fill(at, "account_typed", "DELETE"), "account_delete_all")
    assert not stored(fs)


def test_the_runner_needs_a_public_key_and_an_owner_who_comes_back(db, fs):
    agent, now = make(db), datetime.now(timezone.utc)
    assert fake_runner.run(db, KEYS, agent, now=now + timedelta(days=31)) == "away"
    assert stored(fs)[agent]["status"] == "away"
    agents_store.pause(db, ME, agent, False)
    del fs.docs["users"][MINE]["agent_results_key"]
    assert fake_runner.run(db, KEYS, agent) == "no public key"
    assert not fs.docs.get(f"aiui_agents/{agent}/results")


def test_the_newest_two_hundred_are_shown(db, fs):
    agent = make(db)
    find = fake_runner.FINDS[0]
    for n in range(205):
        fs.seed(f"aiui_agents/{agent}/results", f"{n:032x}", owner=MINE, kid="k", unread=False,
                created_at=f"2026-12-01T00:{n // 60:02d}:{n % 60:02d}", sealed=b"x")
    got = agents_store.results(db, ME, agent)["results"]
    assert len(got) == 200 and got[0]["id"] == f"{204:032x}"
    fake_runner.run(db, KEYS, agent, finds=[find])
    assert len(fs.docs[f"aiui_agents/{agent}/results"]) == 200


# --- what the browser draws -------------------------------------------------------------------------------------

def node(tmp_path, code):
    (tmp_path / "t.mjs").write_text((PY / "agents_browser.js").read_text() + code)
    done = subprocess.run(["node", str(tmp_path / "t.mjs")], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_every_failed_source_is_listed_first_and_none_is_left_out(tmp_path):
    runs = [{"at": "a", "content": {"sources": fake_runner.SOURCES}}, {"at": "b", "content": None},
            {"at": "c", "content": {"sources": [{"source": "new", "ok": "yes"}]}}]
    got = node(tmp_path, f"console.log(JSON.stringify(runLines({json.dumps(runs)}, "
                         f"{json.dumps(agent_format.SOURCES)})));")
    assert got == [
        {"at": "a", "bad": True, "parts": [{"bad": True, "text": "Web: failed, blocked by site"},
                                           {"bad": False, "text": "Kijiji: 2 found"},
                                           {"bad": False, "text": "Shopping search: 1 found"}]},
        {"at": "b", "bad": True, "parts": [{"bad": True, "text": "cannot be opened"}]},
        {"at": "c", "bad": True, "parts": [{"bad": True, "text": "new: failed"}]}]


def test_a_run_says_what_each_source_was_searched_for(tmp_path):
    runs = [{"at": "a", "content": {"sources": [], "searched": [
        {"source": "kijiji", "query": "RX 7600 XT", "item": "RX 7600 XT 16GB"}, {"source": "shopping", "query": "7600xt", "item": "RX 7600 XT 16GB"},
        {"source": "Amazon", "query": "RTX 3090", "item": None}]}}, {"at": "b", "content": {"sources": []}}]
    a, b = node(tmp_path, f"console.log(JSON.stringify(runLines({json.dumps(runs)}, {json.dumps(agent_format.SOURCES)})));")
    assert [p["text"] for p in a["parts"]] == ["Searched: RX 7600 XT 16GB (Kijiji, Shopping), RTX 3090 (Amazon)"] and not b["parts"]


def test_the_shopping_line_says_each_seller_and_where_its_offers_went(tmp_path):
    funnel = {"found": 26, "above": 720.0, "below": None, "counts": {"above": 23, "not_acceptable": 2, "match": 1}, "sellers": [
        {"seller": "Amazon CA", "found": 13, "counts": {"above": 13}},
        {"seller": "Newegg.ca", "found": 12, "counts": {"above": 9, "not_acceptable": 2, "match": 1}},
        {"seller": "A <b>Shop</b>", "found": 1, "counts": {"no_price": 1}}]}
    runs = [{"at": at, "content": {"sources": [], "funnel": f}} for at, f in (("a", funnel), ("b", {**funnel, "sellers": []}), ("c", {"found": 1, "counts": {}}))]
    got = node(tmp_path, f"console.log(JSON.stringify(runLines({json.dumps(runs)}, {{}}).map((r) => r.parts.map((p) => p.text).filter((t) => t.startsWith('Shopping')))));")
    assert got == [["Shopping: Amazon CA 13: 13 above $720; Newegg.ca 12: 9 above $720, 2 not acceptable, 1 kept; A <b>Shop</b> 1: 1 no price"], [], []]


def test_the_card_says_where_the_listings_went(tmp_path):
    funnel = {"found": 84, "above": 720.0, "below": 50.0, "counts": {
        "seen": 9, "no_price_amazon": 7, "no_price": 6, "above": 22, "below": 1, "not_acceptable": 31, "odd": 7, "match": 0, "partial": 1}}
    runs = [{"at": "a", "content": {"sources": fake_runner.SOURCES, "funnel": funnel}},
            {"at": "b", "content": {"sources": [], "funnel": {"found": 0, "counts": {}}}}, {"at": "c", "content": {"sources": []}}]
    a, b, c = node(tmp_path, f"console.log(JSON.stringify(runLines({json.dumps(runs)}, {{}})));")
    line = a["parts"][0]["text"]
    assert line == ("84 found · 31 not acceptable · 22 above $720 · 13 no price · 9 seen before · 7 odd · 1 below $50 · 1 kept")
    found, *rest = (int(part.split()[0]) for part in line.split(" · "))
    assert found == sum(rest) and [p["text"] for p in b["parts"]] == ["0 found · 0 kept"] and not c["parts"]
    known = node(tmp_path, "console.log(JSON.stringify([...Object.keys(WENT), ...GROUPS.map(([g]) => g)]));")
    assert set(known) == {"no_price" if why.startswith("no_price") else why for why in agent_format.FUNNEL}


def test_the_rate_of_the_us_dollar_is_said_and_shown_on_hover(tmp_path):
    bank, own = {"rate": 1.4394, "date": "2026-12-29"}, {"rate": 1.37, "date": None}
    runs = [{"at": "a", "content": {"sources": [], "usd": u}} for u in (bank, own, None)]
    said = ["US$1 = $1.4394 CAD, Bank of Canada, 2026-12-29", "US$1 = $1.37 CAD, the rate set in the runner's config"]
    got = node(tmp_path, f"console.log(JSON.stringify(runLines({json.dumps(runs)}, {{}}).map((r) => r.parts.map((p) => p.text))));")
    assert got == [[said[0]], [said[1]], []]
    # resultCard on a page of the least that it needs
    got = node(tmp_path, """
      globalThis.document = { createElement: (name) => ({ name, kids: [], append(...k) { this.kids.push(...k); } }) };
      const shown = (c) => resultCard({ content: { title: "x", price: 360, ...c } }).kids[0].kids[1];
      console.log(JSON.stringify([%s, {}, { approx: true }].map((c) => shown(c).title ?? null)));"""
               % json.dumps({"approx": True, "usd_rate": bank}))
    assert got == [said[0], None, None]


def test_a_result_shows_the_caveat_of_its_item_under_its_reasons(tmp_path):
    got = node(tmp_path, """
      globalThis.document = { createElement: (name) => ({ name, kids: [], append(...k) { this.kids.push(...k); } }) };
      const shown = (c) => resultCard({ content: { title: "x", price: 360, reasons: ["Near"], ...c } }).kids.slice(2).map((k) => [k.name, k.kids]);
      console.log(JSON.stringify([{ caveat: "no display output, <b>passive</b> cooling" }, {}, { caveat: "" }, { caveat: 7 }].map(shown)));""")
    assert [[name for name, _ in card] for card in got] == [["ul", "p"], ["ul"], ["ul"], ["ul"]]
    assert got[0][1][1] == ["Note: no display output, <b>passive</b> cooling"]         # as text


def test_the_card_says_that_paid_searches_are_paused(tmp_path):
    runs = [{"at": "a", "content": {"sources": [{"source": "shopping", "ok": False, "error": "paused: Serper credits", "found": 0}, {"source": "kijiji", "ok": True, "found": 3}],
                                    "notes": ["Paid searches paused: Serper credits"]}}]
    (a,) = node(tmp_path, f"console.log(JSON.stringify(runLines({json.dumps(runs)}, {json.dumps(agent_format.SOURCES)})));")
    assert a["parts"] == [{"bad": True, "text": "Paid searches paused: Serper credits"}, {"bad": False, "text": "Kijiji: 3 found"}]


def test_a_search_that_was_made_again_is_shown(tmp_path):
    runs = [{"at": "a", "content": {"sources": [], "searched": [
        {"source": "kijiji", "query": "Tesla P40 24GB", "item": "Nvidia Tesla P40 24GB"}, {"source": "web", "query": "GPU 16GB", "item": None},
        {"source": "kijiji", "query": "Tesla P40", "item": "Nvidia Tesla P40 24GB", "retry_of": "Tesla P40 24GB"},
        {"source": "web", "query": "GPU", "item": None, "retry_of": "GPU 16GB"}]}}]
    (a,) = node(tmp_path, f"console.log(JSON.stringify(runLines({json.dumps(runs)}, {json.dumps(agent_format.SOURCES)})));")
    assert [p["text"] for p in a["parts"]] == [
        "Searched: Nvidia Tesla P40 24GB (Kijiji, Kijiji again as “Tesla P40”), GPU 16GB (Web, Web again as “GPU”)"]


def test_a_run_says_its_model_and_its_notes(tmp_path):
    ok = [{"source": "eBay", "ok": True, "error": None, "found": 2}]
    runs = [{"at": "a", "content": {"sources": ok, "model": "R/one", "model_calls": 1, "notes": ["A limit."]}},
            {"at": "b", "content": {"sources": ok, "model": None, "model_calls": 0, "notes": []}}]
    a, b = node(tmp_path, f"console.log(JSON.stringify(runLines({json.dumps(runs)}, {{}})));")
    assert [p["text"] for p in a["parts"]] == ["eBay: 2 found", "Model: R/one, 1 call", "A limit."]
    assert [p["text"] for p in b["parts"]] == ["eBay: 2 found", "Model: none"] and not a["bad"]


def test_groups_links_and_prices(tmp_path):
    items = [{"content": {"group": g, "price": p}} for g, p in (
        ("bundle", 700), ("match", 380), ("odd", 1), ("match", 390), ("unpriced", None), ("partial", None))]
    got = node(tmp_path, f"""console.log(JSON.stringify([
      grouped({json.dumps(items)}).map(([t, l]) => [t, l.length]),
      unpriced({json.dumps(items)}).map((i) => i.content.group),
      ["https://a.example/x", "http://a.example/", "javascript:alert(1)", "data:text/html,x", "", null].map(webLink),
      [380, 395.5, 1234, null, "9"].map(money),
      [{{price: 411, approx: true}}, {{price: 411}}, {{price: null, approx: true}}].map(price)]));""")
    assert got == [[["Match", 2], ["Partial", 1], ["Bundle", 1]], ["unpriced", "partial"],      # the last as an earlier version stored it
                   ["https://a.example/x", "http://a.example/", None, None, None, None],
                   ["$380", "$395.50", "$1,234", "no price", "no price"],
                   ["≈ $411 CAD", "$411", "no price"]]


def test_what_was_found_is_never_drawn_as_html():
    js = (PY / "agents_browser.js").read_text()
    assert "innerHTML" not in js and "insertAdjacentHTML" not in js and "document.write" not in js
    assert "console.log" not in js and "localStorage" not in js and owned(ME) == MINE
