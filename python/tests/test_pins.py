"""Pinned chats: the action in the sidebar and on the Account page, the "PINNED"
section, the ten there may be, and what is stored of it. In-memory fakes.

    .venv/bin/python -m pytest python/tests/test_pins.py -q
"""
import json
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest
from test_account import ME, OTHER, account, click, fs, ran, seed, shown  # noqa: F401
from test_encrypt import CHAT
from test_footer import mock_backend  # noqa: F401
from test_session_cache import CFG

import attachments
import export_chats
import session_cache
import session_store

CHATS = "aiui_chat_sessions"


@pytest.fixture
def pages(account, unlocked, mock_backend):  # noqa: F811
    """`pages()` opens Chat; `.fs` is the store, `.client` one of it."""
    def open_():
        session_cache.invalidate()
        at = AppTest.from_file(CHAT, default_timeout=60)
        at.session_state["ui_mode"] = True
        return ran(at)
    open_.fs, open_.account = account.fs, account
    open_.client, _ = session_store.get_client({})
    return open_


def pin(store, sid, at, app="chat"):
    store.docs[f"aiui_{app}_sessions"][sid]["pinned_at"] = f"2026-12-22T10:00:{at:02d}+00:00"


def listed(at, app="chat"):
    """The sidebar's list, its captions among the ids."""
    names = ("PINNED", "RECENT")
    out = []
    for block in at.sidebar:
        if block.type == "caption" and block.value in names:
            out.append(block.value)
        elif block.type == "button" and str(block.key).startswith(f"{app}_open_"):
            out.append(block.key.removeprefix(f"{app}_open_"))
    return out


def button(at, key):
    return next(b for b in at.button if b.key == key)


def test_pin_and_unpin_in_the_sidebar(pages, app="chat"):
    for sid, day in (("new", 20), ("mid", 10), ("old", 1)):
        seed(pages.fs, app, sid, day=day)
    docs = pages.fs.docs[f"aiui_{app}_sessions"]
    before = {k: dict(d) for k, d in docs.items()}
    at = pages()
    assert listed(at, app) == ["RECENT", "new", "mid", "old"]     # no empty section
    assert button(at, f"{app}_pin_old").help == "Pin this chat"
    click(at, f"{app}_pin_old")
    assert listed(at, app) == ["PINNED", "old", "RECENT", "new", "mid"]
    click(at, f"{app}_pin_mid")
    assert listed(at, app) == ["PINNED", "mid", "old", "RECENT", "new"]    # last pinned first
    # only that is new in the store, and in clear nothing but the time
    when = docs["old"]["pinned_at"]
    assert docs["old"] == {**before["old"], "pinned_at": when} and when[:4].isdigit()
    assert docs["new"] == before["new"]
    assert button(at, f"{app}_pin_old").help == "Unpin this chat"
    click(at, f"{app}_pin_old")
    assert docs["old"] == before["old"]                 # absent, not empty
    assert listed(at, app) == ["PINNED", "mid", "RECENT", "new", "old"]


def test_when_all_are_pinned_there_is_no_empty_section(pages):
    seed(pages.fs, "chat", "c1")
    pin(pages.fs, "c1", 1)
    assert listed(pages()) == ["PINNED", "c1"]


def test_an_old_pinned_chat_is_listed_beyond_the_fifty(pages):
    for i in range(230):
        seed(pages.fs, "chat", f"c{i:03d}", day=20)
    seed(pages.fs, "chat", "ancient", day=1)
    pin(pages.fs, "ancient", 1)
    found, err = session_cache.session_list(CFG, "chat", ME)
    assert err is None and len(found) == 51
    assert [c["id"] for c in session_cache.by_pin(found)[0]] == ["ancient"]


def test_the_list_reads_the_pinned_and_the_recent_only(pages, app="chat"):
    for i in range(230):
        seed(pages.fs, app, f"c{i:03d}", day=1 + i // 10)
        seed(pages.fs, app, f"o{i:03d}", user=OTHER, day=24)
    for n, sid in enumerate(("c000", "c001", "c229")):      # two old ones, one recent
        pin(pages.fs, sid, n, app)
    pages.fs.read = pages.fs.queries = 0
    found = session_store.list_sessions(pages.client, app, ME)
    assert (pages.fs.queries, pages.fs.read) == (2, 53)     # of 230
    ids = [s["id"] for s in found]
    assert len(ids) == len(set(ids)) == 52 and {"c000", "c001", "c229"} <= set(ids)
    dates = [s["updated_at"] for s in found]
    assert dates == sorted(dates, reverse=True)
    assert not any(i.startswith("o") for i in ids)


def test_without_the_index_the_list_is_the_same_and_the_log_says_so(pages, capsys):
    for i in range(70):
        seed(pages.fs, "chat", f"c{i:03d}", day=1 + i // 5)
    pin(pages.fs, "c000", 1)
    key = lambda s: s["id"]                                 # noqa: E731
    with_it = session_store.list_sessions(pages.client, "chat", ME)
    assert "no index" not in capsys.readouterr().out
    pages.fs.indexes = []
    without = session_store.list_sessions(pages.client, "chat", ME)
    assert sorted(without, key=key) == sorted(with_it, key=key) and len(without) == 51
    said = capsys.readouterr().out
    assert "no index for aiui_chat_sessions" in said and ME not in said


def test_another_failure_is_not_taken_for_a_missing_index(pages, monkeypatch):
    from google.api_core.exceptions import FailedPrecondition, ServiceUnavailable
    query = type(pages.client.collection(CHATS))
    for error in (ServiceUnavailable("down"), FailedPrecondition("the database is disabled")):
        def down(self, error=error):
            raise error
        monkeypatch.setattr(query, "stream", down)
        with pytest.raises(type(error)):
            session_store.list_sessions(pages.client, "chat", ME)


def test_the_commands_in_setup_make_the_indexes_of_the_file():
    import re
    from test_session_cache import index_file
    path = Path(__file__).resolve().parents[2] / "SETUP.md"
    if not path.exists():
        pytest.skip("SETUP.md is not in this repository")
    setup = path.read_text()
    block = setup.split("<!-- session indexes -->")[1].split("```")[1]
    group = re.search(r"for c in (.+?);", block).group(1).split()
    field = re.search(r"for f in (.+?);", block).group(1).split()
    assert sorted((c, [("owner", "ASCENDING"), (f, "DESCENDING")])
                  for c in group for f in field) == sorted(index_file())


def test_pin_and_unpin_on_the_account_page(pages):
    seed(pages.fs, "chat", "c1", day=1)
    at = pages.account()
    assert button(at, "account_pin_chat_c1").label == "Pin"
    click(at, "account_pin_chat_c1")
    assert pages.fs.docs[CHATS]["c1"]["pinned_at"] and "Pinned." in shown(at)
    assert button(at, "account_pin_chat_c1").label == "Unpin"
    click(at, "account_pin_chat_c1")
    assert "pinned_at" not in pages.fs.docs[CHATS]["c1"] and "Unpinned." in shown(at)


def test_the_account_page_lists_the_pinned_ones_first(pages):
    for i in range(60):
        seed(pages.fs, "chat", f"c{i:02d}", day=10)
    seed(pages.fs, "chat", "newest", day=24)
    seed(pages.fs, "chat", "older", day=2)
    seed(pages.fs, "chat", "oldest", day=1)
    seed(pages.fs, "search_ui", "s1", day=3)
    for n, (sid, app) in enumerate((("oldest", "chat"), ("s1", "search_ui"), ("older", "chat"))):
        pin(pages.fs, sid, n, app)
    at = pages.account()
    rows = [b.key.removeprefix("account_open_") for b in at.button
            if str(b.key).startswith("account_open_")]
    # the last pinned first, however old; then by last update; still fifty a page
    assert rows[:3] == ["chat_older", "chat_oldest", "chat_newest"]
    assert rows[50:] == ["search_ui_s1"] and len(set(rows)) == 51       # under its own heading
    click(at, "account_pin_chat_older")
    rows = [b.key for b in at.button if str(b.key).startswith("account_open_")]
    assert rows[:2] == ["account_open_chat_oldest", "account_open_chat_newest"]


def test_the_eleventh_asks_to_unpin_one(pages):
    for i in range(12):
        seed(pages.fs, "chat", f"c{i:02d}")
        seed(pages.fs, "chat", f"o{i:02d}", user=OTHER)
        pin(pages.fs, f"o{i:02d}", i)                   # somebody else's do not count
    seed(pages.fs, "search_ui", "s1")
    pin(pages.fs, "s1", 1, "search_ui")
    for i in range(8):
        pin(pages.fs, f"c{i:02d}", i)
    at = click(pages(), "chat_pin_c08")                 # the tenth
    assert not at.error
    click(at, "chat_pin_c09")
    said, = [e.value for e in at.error]
    assert said == ("You already have 10 pinned chats (the Account page lists them all). "
                    "Unpin one to pin this one.")
    assert "pinned_at" not in pages.fs.docs[CHATS]["c09"]
    click(pages.account(), "account_pin_chat_c09")
    assert "pinned_at" not in pages.fs.docs[CHATS]["c09"]
    click(click(at, "chat_pin_c00"), "chat_pin_c09")    # one unpinned: there is room
    assert not at.error and pages.fs.docs[CHATS]["c09"]["pinned_at"]


def test_deleting_a_pinned_chat_makes_room(pages):
    for i in range(11):
        seed(pages.fs, "chat", f"c{i:02d}")
        if i < 10:
            pin(pages.fs, f"c{i:02d}", i)
    with pytest.raises(session_store.TooManyPins):
        session_store.pin_session(pages.client, "chat", ME, "c10")
    at = click(click(pages(), "chat_del_c00"), "chat_del_yes_c00")
    assert "c00" not in listed(at) and "c00" not in pages.fs.docs[CHATS]
    assert not pages.fs.docs[f"{CHATS}/c00/messages"]
    click(at, "chat_pin_c10")
    assert not at.error and listed(at)[:2] == ["PINNED", "c10"]


def test_a_pin_survives_a_save_and_a_rename(pages):
    seed(pages.fs, "chat", "c1")
    session_store.pin_session(pages.client, "chat", ME, "c1")
    when = pages.fs.docs[CHATS]["c1"]["pinned_at"]
    session_store.save_session(pages.client, "chat", ME, "c1", "t", [
        {"role": "user", "content": "more"}] * 3)
    session_store.rename_session(pages.client, "chat", ME, "c1", "Renamed")
    assert session_store.pin_session(pages.client, "chat", ME, "c1")    # pinned already
    assert pages.fs.docs[CHATS]["c1"]["pinned_at"] == when
    assert session_store.load_session(pages.client, "chat", ME, "c1")["title"] == "Renamed"


def test_a_save_in_the_same_moment_is_not_lost(pages, monkeypatch):
    seed(pages.fs, "chat", "c1")
    real, once = session_store._own_sessions, []

    def slow(*args):
        if not once:
            once.append(1)
            session_store.save_session(pages.client, "chat", ME, "c1", "t", [
                {"role": "user", "content": "x"}] * 5)
        return real(*args)
    monkeypatch.setattr(session_store, "_own_sessions", slow)
    assert session_store.pin_session(pages.client, "chat", ME, "c1")
    doc = pages.fs.docs[CHATS]["c1"]
    assert doc["count"] == 5 and doc["pinned_at"]


def test_somebody_elses_chat_and_a_deleted_one_are_not_pinned(pages):
    seed(pages.fs, "chat", "theirs", user=OTHER)
    before = repr(pages.fs.docs)
    for sid in ("theirs", "gone"):
        for on in (True, False):
            assert session_store.pin_session(pages.client, "chat", ME, sid, on) is False
    assert repr(pages.fs.docs) == before
    seed(pages.fs, "chat", "c1")
    at = pages()
    del pages.fs.docs[CHATS]["c1"]
    assert [e.value for e in click(at, "chat_pin_c1").error] == ["That chat no longer exists."]


def test_a_store_that_fails_is_said(pages, monkeypatch):
    seed(pages.fs, "chat", "c1")
    at = pages()

    def down(*args):
        raise RuntimeError("store is down")
    monkeypatch.setattr(session_store, "pin_session", down)
    assert [e.value for e in click(at, "chat_pin_c1").error] == [
        "Could not pin the chat: store is down"]


def test_a_chat_that_cannot_be_read_can_only_be_unpinned():
    for pinned_at, off in (("", True), ("2026-12-22", False)):
        assert session_cache.pin_look({"pinned_at": pinned_at, "readable": False})[
            "disabled"] is off


def test_the_export_says_which_are_pinned(pages, monkeypatch):
    import io
    import zipfile
    monkeypatch.setattr(attachments, "bucket_for", lambda cfg: (None, ""))
    seed(pages.fs, "chat", "c1", title="One")
    seed(pages.fs, "chat", "c2", title="Two")
    pin(pages.fs, "c1", 1)
    z = zipfile.ZipFile(io.BytesIO(export_chats.build({}, pages.client, ME).parts[0].data))
    whole = [json.loads(z.read(n)) for n in z.namelist() if n.endswith("chat.json")]
    assert {w["id"]: w["pinned"] for w in whole} == {"c1": True, "c2": False}


def test_delete_asks_once_and_keep_keeps(pages, app="chat"):
    for sid in ("one", "two"):
        seed(pages.fs, app, sid)
    docs = pages.fs.docs[f"aiui_{app}_sessions"]
    keys = lambda at: {b.key for b in at.button}            # noqa: E731
    at = click(pages(), f"{app}_del_one")
    assert "one" in docs and any(m.value == "Delete?" for m in at.sidebar.markdown)
    assert f"{app}_open_one" not in keys(at) and f"{app}_open_two" in keys(at)
    at = click(at, f"{app}_del_no_one")
    assert "one" in docs and f"{app}_del_yes_one" not in keys(at)
    # asking about another chat, or opening one, drops the question
    at = click(click(at, f"{app}_del_one"), f"{app}_del_two")
    assert f"{app}_del_yes_one" not in keys(at) and f"{app}_del_yes_two" in keys(at)
    at = click(at, f"{app}_open_one")
    assert not [k for k in keys(at) if k and "_del_yes_" in k]
    at = click(click(at, f"{app}_del_one"), f"{app}_del_yes_one")
    assert "one" not in docs and "two" in docs
    assert not at.session_state[f"{app}_messages"]          # it was the chat shown
