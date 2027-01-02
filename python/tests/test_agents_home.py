"""The agents on the Home page: a line for each, where its links go, and that nothing sealed is read for it.

    .venv/bin/python -m pytest python/tests/test_agents_home.py -q
"""
from datetime import datetime, timedelta, timezone

import pytest
import streamlit as st
from conftest import owned
from test_agents import KEYS, db, goes_on, make, stored  # noqa: F401
from test_encrypt import HUB, ME, OTHER, bucket, click, fs, opened, ran, setup, tab  # noqa: F401

import agent_format
import agents_browser
import agents_shared
import agents_store
import fake_runner


def home(at=None):
    if at is None:
        at = opened(HUB)
        setup(at)
    agents_store.forget_unread()
    return ran(at)


def lines(at):
    """{name: what is said of it}, as they are on the page."""
    main = [e for e in at.main if e.type in ("button", "caption")]
    return {e.label.replace("\\", ""): main[n + 1].value for n, e in enumerate(main)
            if str(e.key or "").startswith("agents_home_open_")}


def keys_of(at):
    return [str(b.key) for b in at.button]


def ago(**some):
    return (datetime.now(timezone.utc) - timedelta(**some)).isoformat()


def test_one_agent(db, fs, tab):  # noqa: F811
    agent = make(db, name="GPU: 16 GB_*new*")
    make(db, OTHER, name="THEIRS")
    at = home()
    (name, said), = lines(at).items()
    assert name == "GPU: 16 GB_*new*"
    assert said.startswith("Deal finder · active · no new results · not run yet · next run ")
    fake_runner.run(db, KEYS, agent)
    stored(fs)[agent].update(last_run_at=ago(days=1), last_run_kept=4)
    said = lines(home(at))[name]
    assert " · :primary-badge[4 new] · last run " in said and ", 4 kept · next run " in said
    stored(fs)[agent].update(last_run_kept=None)                # a runner from before v1.0.14, or a run that broke
    assert "kept" not in lines(home(at))[name]


def test_three_agents_each_with_its_own_count_and_status(db, fs, tab):  # noqa: F811
    one, two, three = make(db, name="ONE"), make(db, name="TWO"), make(db, name="THREE")
    for n, agent in enumerate((one, two, three)):
        stored(fs)[agent]["created_at"] = f"2026-12-0{n + 1}T00:00:00+00:00"
    ids = fake_runner.run(db, KEYS, one)
    fake_runner.run(db, KEYS, two, finds=fake_runner.FINDS[:1])
    agents_store.pause(db, ME, two)
    agents_store.request_run(db, ME, three)
    at = home()
    said = lines(at)
    assert list(said) == ["ONE", "TWO", "THREE"]
    assert "· active · :primary-badge[4 new] ·" in said["ONE"]
    assert "· paused · :primary-badge[1 new] ·" in said["TWO"] and "next run" not in said["TWO"]
    assert "· queued: waiting for the runner (next check at " in said["THREE"] and "no new results" in said["THREE"]
    assert "Agents :primary-badge[5]" in [p.label for p in at.sidebar.page_link]        # the same numbers
    agents_store.mark_read(db, ME, one, ids)                    # its owner opened them
    assert "no new results" in lines(home(at))["ONE"]


def test_no_agents_is_one_line_that_leads_to_the_form(db, tab):  # noqa: F811
    at = home()
    assert not lines(at) and "No agents yet." in [m.value for m in at.main.markdown]
    click(at, "Create one")
    assert at.title[0].value == "Agents" and "agents_kind_go" in keys_of(at)


def test_without_the_servers_key_no_agent_is_offered(db, tab, monkeypatch):  # noqa: F811
    monkeypatch.delenv("AIUI_AGENT_KEY")
    at = home()
    assert "Agents are not enabled yet" in [c.value for c in at.caption] and "agents_home_new" not in keys_of(at)


@pytest.mark.parametrize("seconds, silent, progress, said", [
    (130, 0, {"step": "search", "source": "kijiji", "n": 7, "of": 20}, "running: searching 7 of 20 · Kijiji · 2 min "),
    (200, 0, {"step": "judge", "n": 2, "of": 4}, "running: judging 2 of 4 ·"), (1, 0, {}, "running ·"),
    (400, 4, {"step": "judge", "n": 2, "of": 4}, "stalled: no progress for 4 min (step: judging) ·"),
    (13 * 60, 0, {"step": "seal"}, "stalled: run over its time limit ·")])
def test_a_running_and_a_stalled_agent(db, fs, tab, seconds, silent, progress, said):  # noqa: F811
    agent = make(db, name="ONE")
    goes_on(fs, agent, seconds, **progress)
    if silent:
        fs.docs[f"aiui_agents/{agent}/runs"]["c" * 32]["progress_at"] = ago(minutes=silent, seconds=5)
    assert f"Deal finder · {said}" in lines(home())["ONE"]


def test_only_an_agent_that_runs_is_looked_at_again_until_it_ends(db, fs, tab, monkeypatch):  # noqa: F811
    drawn, real = [], st.fragment

    def fragment(fn=None, *, run_every=None):
        if getattr(fn, "__name__", "") == "_follow":
            return lambda *args: (drawn.append(run_every), fn(*args))
        return real(fn, run_every=run_every)
    monkeypatch.setattr(st, "fragment", fragment)
    agent = make(db, name="ONE")
    make(db, name="TWO")
    at = home()
    assert not drawn
    goes_on(fs, agent, 5, step="seal")
    home(at)
    assert drawn == [agents_shared.REFRESH_S] == [5]
    looked = agents_store.run_of

    def ends(*args):                        # between the page and the look at it: the page is drawn again, with what it found
        stored(fs)[agent].update(run_id=None, last_run_at=ago(seconds=1), last_run_kept=4)
        return looked(*args)
    monkeypatch.setattr(agents_store, "run_of", ends)
    ran(at)
    assert "· active ·" in lines(at)["ONE"] and ", 4 kept" in lines(at)["ONE"] and drawn == [5, 5]


def test_a_connection_that_is_lost_does_not_take_home_with_it(db, fs, tab, monkeypatch):  # noqa: F811
    goes_on(fs, make(db, name="ONE"), 5, step="seal")
    at = home()

    def down(*args):
        raise RuntimeError("down")
    monkeypatch.setattr(agents_store, "run_of", down)
    assert "running: saving results" in lines(ran(at))["ONE"]
    monkeypatch.setattr(agents_store, "overview", down)
    assert "Your agents could not be read. Try again in a moment." in [c.value for c in ran(at).caption]
    assert any(p.label == "Open Chat" for p in at.main.page_link)


def test_a_line_opens_the_results_of_its_agent_and_see_all_the_list(db, tab):  # noqa: F811
    make(db, name="ONE")
    two = make(db, name="TWO")
    at = home()
    link, = [p for p in at.main.page_link if p.label == "See all"]
    assert link.page == "agents" and not link.proto.query_string
    at.session_state[agents_shared.FORM_KEY] = two              # left open there: it would hide them
    click(at, f"agents_home_open_{two}")
    assert at.title[0].value == "Agents"
    assert [k for k in keys_of(at) if k.startswith("agents_all_top_")] == [f"agents_all_top_{two}"]
    assert f"agents_results_{two}" in keys_of(at) and dict(at.query_params) in ({"results": "open"}, {"results": ["open"]})


def test_the_card_is_brought_into_view_once(db, tab, monkeypatch):  # noqa: F811
    given = []
    monkeypatch.setattr(agents_browser, "_component", lambda: lambda **k: given.append(k["data"].get("goto")))
    make(db, name="ONE")
    two = make(db, name="TWO")
    at = home()
    given.clear()
    click(at, f"agents_home_open_{two}")
    assert True in given and given.count(True) == 1
    given.clear()
    ran(at)
    assert True not in given


def test_nothing_sealed_is_read_for_home_nor_the_brief_and_the_plan(db, fs, tab, monkeypatch):  # noqa: F811
    one, two = make(db, name="ONE"), make(db, name="TWO")
    fake_runner.run(db, KEYS, one)
    goes_on(fs, two, 5, step="seal")
    at = home()
    seen = []
    fs.watch = lambda op, path, doc_id=None, filters=(), **_: seen.append(
        (op, path, doc_id, *((f.field, f.op, f.value) for f in filters)))

    def never(*args):
        raise AssertionError("opened")
    for name in ("open_brief", "open_plan"):
        monkeypatch.setattr(agent_format.Keys, name, never)
    for name in ("results", "_newest"):
        monkeypatch.setattr(agents_store, name, never)
    assert set(lines(home(at))) == {"ONE", "TWO"}
    under = {s for s in seen if s[0] != "call" and s[1].startswith("aiui_agents/")}
    assert under == {("query", f"aiui_agents/{one}/results", None, ("unread", "==", True)),     # both counted, no more
                     ("query", f"aiui_agents/{two}/results", None, ("unread", "==", True)),
                     ("get", f"aiui_agents/{two}/runs", "c" * 32)}                              # its progress, in clear
    assert all(("owner", "==", owned(ME)) in s for s in seen if s[:2] == ("query", "aiui_agents"))
    text = " ".join(str(getattr(e, "value", "")) for e in at.main)
    assert "SECRETWORD" not in text and "Kijiji" not in text and "found" not in text
