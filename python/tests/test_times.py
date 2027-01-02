"""Every time on a page is in the time zone of its user: whose zone that is, how a time is said, and that no page says "UTC".

    .venv/bin/python -m pytest python/tests/test_times.py -q
"""
import json
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
import streamlit as st
from conftest import owned
from test_agents import KEYS, db, make, node, stored  # noqa: F401
from test_encrypt import ACCOUNT, CHAT, HUB, ME, MINE, OTHER, THEIRS, bucket, click, fs, opened, ran, setup, tab  # noqa: F401
from test_keys_page import STORE, admin, store  # noqa: F401

import agents_browser
import agents_store
import export_chats
import fake_runner
import gateway_admin
import rig_gateway
import session_store
import times
import tool_loop

AGENTS = ACCOUNT.replace("account/app_account.py", "agents/app_agents.py")
WINTER, SUMMER = datetime(2026, 1, 7, 14, 50, tzinfo=timezone.utc), datetime(2026, 7, 8, 14, 50, tzinfo=timezone.utc)


@pytest.fixture
def browser(monkeypatch):
    """What the browser says its zone is: `browser("Europe/Paris")`."""
    said = {"zone": None}
    monkeypatch.setattr(type(st.context), "timezone", property(lambda self: said["zone"]))
    return lambda zone: said.update(zone=zone)


def at_time(monkeypatch, now):
    monkeypatch.setattr(times, "now", lambda: now)


def zone_of(fs, who=MINE):  # noqa: F811
    return (fs.docs["users"][who].get("prefs") or {}).get("time_zone")


def everything(at):
    """All that a page holds, as it is sent to the browser: texts, tables, labels, helps, HTML and data."""
    return "\n".join(str(getattr(e, "proto", "")) for part in (at.main, at.sidebar) for e in part)


# --- how a time is said -------------------------------------------------------------------------------

def test_a_time_of_this_week_and_an_older_one(monkeypatch):
    at_time(monkeypatch, datetime(2026, 12, 30, 15, tzinfo=timezone.utc))
    assert times.shown("2026-12-30T14:50:00+00:00") == "Wed 9:50"
    assert times.shown("2026-12-25T14:05:00") == "Fri 9:05"                 # stored without a zone: UTC
    assert times.shown("2026-12-24T15:00:01+00:00") == "Thu 10:00"
    assert times.shown("2026-12-23T19:44:00Z") == "Dec 23, 14:44"           # a Wednesday, as today
    assert times.shown("2026-02-03T14:00:00+00:00") == "Feb 3, 9:00"
    assert times.shown("2025-12-28T19:44:00+00:00") == "Dec 28 2025, 14:44"
    assert times.shown("2027-01-01T04:59:00+00:00") == "Thu 23:59"          # to come, and still Thursday here
    assert times.shown("2027-01-28T14:00:00+00:00") == "Jan 28, 9:00"
    assert times.day("2026-12-24T03:00:00+00:00") == "Dec 23, 2026"
    for nothing in (None, "", "soon", 1e300, True, {}):
        assert (times.shown(nothing), times.tagged(nothing), times.clock(nothing), times.zone_of(nothing)) == ("—", "—", "", "")


def test_the_same_hour_stored_is_another_in_winter_and_in_summer(monkeypatch):
    for when, said, zone in ((WINTER, "Wed 9:50", "EST"), (SUMMER, "Wed 10:50", "EDT")):
        at_time(monkeypatch, when + timedelta(days=2))
        assert times.tagged(when.isoformat()) == f'<span title="{zone}">{said}</span>' == times.tagged(when.timestamp())


def test_no_zone_to_choose_calls_itself_utc():
    assert times.TZ in times.names() and "America/Montreal" in times.names() and len(times.names()) > 300
    assert not [n for n in times.names() for at in (WINTER, SUMMER) if "UTC" in n + at.astimezone(ZoneInfo(n)).tzname()]


# --- whose zone it is -----------------------------------------------------------------------------------

@pytest.mark.parametrize("zone, kept", [("Europe/Paris", "Europe/Paris"), (None, None), ("UTC", None), ("Etc/UTC", None), ("<b>", None)])
def test_the_zone_is_the_browsers_or_else_torontos(db, fs, tab, browser, zone, kept):  # noqa: F811
    browser(zone)
    at = opened(HUB)
    setup(at)
    assert at.session_state[times._KEY]["name"] == (kept or "America/Toronto")
    assert zone_of(fs) == ({"name": kept, "chosen": False} if kept else None)
    assert "prefs" not in fs.docs["users"][THEIRS]


def test_what_was_kept_is_for_a_browser_that_does_not_say_and_a_new_one_replaces_it(db, fs, tab, browser):  # noqa: F811
    setup(opened(HUB))                      # the tab has the key from here on
    session_store.save_zone(db, ME, "Asia/Tokyo", False)
    assert opened(HUB).session_state[times._KEY]["name"] == "Asia/Tokyo"
    browser("Europe/Paris")
    assert opened(HUB).session_state[times._KEY]["name"] == "Europe/Paris" == zone_of(fs)["name"]
    session_store.save_zone(db, ME, "Asia/Tokyo", True)         # chosen: a browser elsewhere does not change it
    assert opened(HUB).session_state[times._KEY]["name"] == "Asia/Tokyo" == zone_of(fs)["name"]


def test_a_store_that_fails_leaves_the_browsers_zone(db, tab, browser, monkeypatch, capsys):  # noqa: F811
    setup(opened(HUB))
    browser("Europe/Paris")
    monkeypatch.setattr(session_store, "load_zone", lambda *a: 1 / 0)
    assert opened(HUB).session_state[times._KEY]["name"] == "Europe/Paris"
    assert "[aiui:times] zone: ZeroDivisionError" in capsys.readouterr().out


def zone_box(at):
    return next(s for s in at.selectbox if s.key == "account_zone")


def test_the_zone_is_chosen_on_account_and_the_agents_follow(db, fs, tab, browser):  # noqa: F811
    browser("America/Toronto")
    daily, hours = make(db, name="DAILY"), make(db, name="HOURS")
    plan = {"every": "day", "at": "09:00", "tz": "America/Toronto"}
    agents_store.edit(db, ME, KEYS, daily, agents_store.list_agents(db, ME, KEYS)[0]["brief"], "DAILY", plan)
    theirs = make(db, OTHER)
    before = {a: dict(d) for a, d in stored(fs).items()}
    at = opened(ACCOUNT)
    setup(at)
    assert zone_box(at).value == "browser" and "This browser's zone (America/Toronto)" in zone_box(at).options
    zone_box(at).set_value("America/Vancouver")
    ran(at)
    assert [s.value for s in at.success] == ["Times are now shown in America/Vancouver. The schedule of 1 agent follows it."]
    assert zone_of(fs) == {"name": "America/Vancouver", "chosen": True}
    now = stored(fs)
    assert KEYS.open_schedule(MINE, daily, now[daily]["schedule"]) == {**plan, "tz": "America/Vancouver"}
    assert datetime.fromisoformat(now[daily]["next_run_at"]).astimezone(ZoneInfo("America/Vancouver")).hour == 9
    assert KEYS.open_schedule(MINE, hours, now[hours]["schedule"])["tz"] == "America/Vancouver"
    assert now[hours]["next_run_at"] == before[hours]["next_run_at"] and "zone_notice" not in now[hours]
    assert now[theirs] == before[theirs]

    at = opened(AGENTS)
    note = "This agent's schedule follows your new time zone, Vancouver: it runs every day at 9:00 there."
    assert [i.value for i in at.info] == [note]
    click(at, f"agents_zone_seen_{daily}")
    assert not at.info and not at.success and not stored(fs)[daily]["zone_notice"]


def test_a_choice_that_could_not_be_kept_changes_nothing(db, fs, tab, monkeypatch):  # noqa: F811
    agent = make(db)
    was = dict(stored(fs)[agent])
    at = opened(ACCOUNT)
    setup(at)
    monkeypatch.setattr(session_store, "save_zone", lambda *a: 1 / 0)
    zone_box(at).set_value("Asia/Tokyo")
    ran(at)
    assert at.error[0].value.startswith("Your time zone could not be saved") and zone_box(at).value == "browser"
    assert stored(fs)[agent] == was and at.session_state[times._KEY]["name"] == "America/Toronto"


def test_an_agent_that_could_not_follow_does_when_the_zone_is_chosen_again(db, fs, monkeypatch, capsys):  # noqa: F811
    agent = make(db)
    real = agents_store._mine
    monkeypatch.setattr(agents_store, "_mine", lambda *a: 1 / 0)
    assert agents_store.follow_zone(db, ME, KEYS, "Asia/Tokyo") == (0, 1)
    monkeypatch.setattr(agents_store, "_mine", real)
    agents_store.follow_zone(db, ME, KEYS, "Asia/Tokyo")
    assert KEYS.open_schedule(MINE, agent, stored(fs)[agent]["schedule"])["tz"] == "Asia/Tokyo"
    assert agents_store.follow_zone(db, ME, KEYS, "Asia/Tokyo") == (0, 0)
    assert agents_store.follow_zone(db, ME, None, "Asia/Tokyo") == (0, 0)


# --- every page that has a time ----------------------------------------------------------------------------

@pytest.fixture
def full(admin, db, fs, tab, monkeypatch):  # noqa: F811
    """A user with agents, chats, API keys and people who ask, all with the one time `when`."""
    sent = []
    monkeypatch.setenv("AIUI_GATEWAY_URL", "http://127.0.0.1:9/v1")          # `fs` took it away
    monkeypatch.setattr(agents_browser, "_component", lambda: lambda **k: sent.append(k["data"]))

    def fill(when):
        said = when.isoformat()
        at_time(monkeypatch, when + timedelta(days=2))
        for name in ("ONE", None):
            agent = make(db)
            if not name:                    # one from before agents had names
                stored(fs)[agent].pop("name")
            fake_runner.run(db, KEYS, agent, now=when)
            stored(fs)[agent].update(created_at=said, last_run_at=said, last_run_kept=4,
                                     next_run_at=(when + timedelta(days=3)).isoformat())
        fs.seed_chat("chat", "c1", ME, "Title", messages=[{"role": "user", "content": "x"}], updated_at=said)
        fs.seed("access", owned(OTHER), email=OTHER, name="Ann", reason="to try", status="pending", requested_at=said, decided_at=None)
        for key in STORE["keys"].values():
            key.update(created=int(when.timestamp()), last_used=int(when.timestamp()))
        monkeypatch.setattr(gateway_admin, "person_usage", lambda who, **k: (None, None))
        return agent
    fill.sent = sent
    return fill


@pytest.mark.parametrize("when, this_day, other_day, zone", [(WINTER, "Wed 9:50", "Sat 9:50", "EST"), (SUMMER, "Wed 10:50", "Sat 10:50", "EDT")])
def test_every_page_with_a_time_says_it_in_torontos_and_none_says_utc(full, fs, when, this_day, other_day, zone):  # noqa: F811
    full(when)
    last = f'<span title="{zone}">{this_day}</span>'
    at = opened(HUB)
    setup(at)
    fs.docs["users"][MINE]["encryption_key"]["created_at"] = when.isoformat()
    pages = {"home": ran(at)}
    pages["home, admin"] = opened(HUB, ui_mode=True)
    for name, path in (("agents", AGENTS), ("account", ACCOUNT), ("chat", CHAT)):
        pages[name] = opened(path, ui_mode=True)
    text = {name: everything(page).replace('\\"', '"') for name, page in pages.items()}

    assert f"last run {last}, 4 kept · next run <span title=\"{zone}\">{other_day}</span>" in text["home"]
    assert f"Asked {last}" in text["home, admin"]
    assert f'Next run: <span title="{zone}">{other_day}</span>' in text["agents"]
    assert any(b.label == f"Agent of {when:%b} {when.day}, 2026" for b in pages["home"].button)
    account = text["account"]
    assert f"| {last} | {last} | active |" in account and f"Your key was made {last}." in account
    assert [m.value for m in pages["account"].markdown].count(last) == 1        # the chat's row
    assert re.search(r"A day of the count ends at \d\d:00", account)
    for name, said in text.items():
        assert len(said) > 500 and "UTC" not in said and not re.search(r"\d{4}-\d\d-\d\dT", said), name


@pytest.mark.parametrize("when, said, zone", [(WINTER, "Wed 9:50", "EST"), (SUMMER, "Wed 10:50", "EDT")])
def test_what_the_browser_draws_has_the_users_time(full, tmp_path, when, said, zone):
    agent = full(when)
    at = opened(AGENTS)
    setup(at)
    click(at, f"agents_results_{agent}")
    data = full.sent[-1]
    assert data["results"] and data["runs"]
    assert data["results"][0]["when"] == data["runs"][0]["when"] == [said, zone]
    got = node(tmp_path, SCRIPT.replace("WHEN", json.dumps([said, zone])))
    assert got == [[f"first seen {said}", zone], [said, zone]]


SCRIPT = """
  globalThis.document = { createElement: (name) => ({ name, kids: [], append(...k) { this.kids.push(...k); } }) };
  const flat = (e) => [e, ...(e.kids ?? []).flatMap((k) => k && typeof k === "object" ? flat(k) : [])];
  const text = (e) => e.kids?.length === 1 && typeof e.kids[0] === "string" ? e.kids[0] : e.textContent ?? "";
  const seen = flat(resultCard({ content: { title: "x", price: 1, first_seen: "2026-01-07" }, when: WHEN })).find((e) => text(e).startsWith("first seen"));
  const run = moment("", "", runLines([{ at: "a", when: WHEN, content: { sources: [] } }], {})[0].when);
  console.log(JSON.stringify([[text(seen), seen.title], [text(run), run.title]]));"""


def test_no_source_of_a_page_has_the_word():
    """What a page may say only at times, as an error: nothing that is written out in the code says "UTC"."""
    import ast
    from pathlib import Path
    found = []
    for path in Path(times.__file__).parent.rglob("*.py"):
        if "tests" in path.parts or path.name in ("schedules.py",):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docs = {id(n.body[0].value) for n in ast.walk(tree) if isinstance(n, (ast.Module, ast.FunctionDef, ast.ClassDef))
                and n.body and isinstance(n.body[0], ast.Expr)}
        found += [f"{path.name}:{n.lineno}" for n in ast.walk(tree)
                  if isinstance(n, ast.Constant) and isinstance(n.value, str) and "UTC" in n.value and id(n) not in docs]
    assert not found
    js = (Path(times.__file__).parent / "agents_browser.js").read_text(encoding="utf-8")
    assert "UTC" not in re.sub(r"//.*", "", js)


# --- what is no page, but is read ---------------------------------------------------------------------------------

def test_the_limit_the_hold_the_day_and_a_file(monkeypatch):
    for now, ends, held, day in ((datetime(2026, 1, 8, 2, tzinfo=timezone.utc), "19:00", "Wed 22:00", "2026-01-07"),
                                 (datetime(2026, 7, 9, 2, tzinfo=timezone.utc), "20:00", "Wed 23:00", "2026-07-08")):
        at_time(monkeypatch, now)
        monkeypatch.setattr(rig_gateway.time, "time", now.timestamp)
        assert times.day_ends() == ends
        assert f"Today's date is {day}." in tool_loop.system_prompt("x", True)
        ref = rig_gateway.Refused(409, {"message": "no", "hold_until": now.timestamp() + 3600})
        assert rig_gateway.refusal_lines(ref)[-1] == f"Held until {held}."
    assert export_chats._when(WINTER.isoformat()) == "2026-01-07 09:50 EST"
    assert export_chats._when(SUMMER) == "2026-07-08 10:50 EDT"


def test_a_label_in_a_table_is_text():
    _, body = gateway_admin.keys_table([{"key_id": "a", "label": "<img src=x>", "created": 0}])
    assert body[0][1] == "&lt;img src=x&gt;"
    _, body = gateway_admin.usage_table([{"key_id": "a", "label": "<b>", "days": []}])
    assert "<b>" not in str(body)
