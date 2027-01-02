"""The Account page — who is signed in, their chats, and
deleting them. Firestore and the bucket are in-memory fakes.

    .venv/bin/python -m pytest python/tests/test_account.py -q
"""
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

PY = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PY))

import attachments          # noqa: E402
from conftest import as_read, form_of, plain      # noqa: E402
import session_cache        # noqa: E402
import session_store        # noqa: E402
import times        # noqa: E402
from test_footer import mock_backend     # noqa: E402,F401  (fixture re-export)
from test_keys_page import DEV_USER, admin, store     # noqa: E402,F401  (fixture re-export)
from test_session_cache import fs      # noqa: E402,F401  (fixture re-export)

ACCOUNT = str(PY / "account" / "app_account.py")
ME = "dev@example.invalid"
OTHER = "other@example.invalid"


@pytest.fixture
def account(fs, monkeypatch):  # noqa: F811
    """`account()` opens the page as ME; `.fs` is the store."""
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", "127.0.0.1")
    for var in ("K_SERVICE", "K_REVISION", "AIUI_OWNERS", "GCS_BUCKET", "AIUI_GATEWAY_URL"):
        monkeypatch.delenv(var, raising=False)

    def open_(**state):
        at = AppTest.from_file(ACCOUNT, default_timeout=60)
        for key, value in state.items():
            at.session_state[key] = value
        return ran(at)
    open_.fs = fs
    return open_


def ran(at):
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def click(at, key):
    next(b for b in at.button if b.key == key).click()
    return ran(at)


def shown(at):
    return "\n".join(str(e.value) for kind in
                     (at.title, at.subheader, at.markdown, at.text, at.caption, at.success,
                      at.error, at.warning, at.info) for e in kind)


# --- A1: who is signed in ---------------------------------------------------------

def test_the_page_says_who_is_signed_in_and_what_is_stored(account):
    text = shown(account())
    assert ME in text
    assert ("Your chats are saved in Google Cloud. The administrator can "
            "technically read them until encryption is enabled.") in text


def test_the_place_the_chats_are_saved_in_is_a_setting(account, monkeypatch):
    monkeypatch.setenv("AIUI_STORED_IN", "Example Cloud (Paris)")
    assert "Your chats are saved in Example Cloud (Paris). The administrator" in shown(account())


def test_sign_out_logs_out(account, monkeypatch):
    import streamlit as st
    out = []
    monkeypatch.setattr(st, "logout", lambda: out.append(1))
    # dev mode has no Google session to leave
    assert next(b for b in account().button if b.key == "account_sign_out").disabled
    monkeypatch.delenv("AIUI_DEV_LOCAL")
    monkeypatch.setattr(session_store, "require_login", lambda cfg: ME)
    click(account(), "account_sign_out")
    assert out == [1]


def test_the_page_is_closed_to_a_visitor_who_is_not_signed_in(account, monkeypatch):
    import streamlit as st

    def gate(cfg, title=None):
        st.stop()
    monkeypatch.setattr(session_store, "require_login", gate)
    assert shown(account()) == ""


@pytest.mark.parametrize("admin", [False, True])
def test_the_hub_lists_the_page_in_both_modes(account, monkeypatch, admin):
    import streamlit as st
    pages = []
    real = st.navigation
    monkeypatch.setattr(st, "navigation", lambda p, **kw: pages.extend(p) or real(p, **kw))
    at = AppTest.from_file(str(PY / "hub.py"), default_timeout=60)
    at.session_state["ui_mode"] = admin
    ran(at)
    assert [p.title for p in pages if p.visibility == "visible"][-1] == "Account"
    assert {"account", "keys"} <= {p.url_path for p in pages}


# --- A5: API keys are a section here -----------------------------------------------

def test_the_sections_are_in_order(admin):  # noqa: F811
    at = ran(AppTest.from_file(ACCOUNT, default_timeout=60))
    assert [s.value for s in at.subheader] == ["Time zone", "API keys", "Your chats", "Delete all my chats"]
    order = [e.value for e in at.main if e.type in ("markdown", "subheader")]
    assert order.index(f"Signed in as **{DEV_USER}**") < order.index("API keys")


def test_the_sidebar_has_no_api_keys_page_and_the_old_address_leads_here(admin, monkeypatch):  # noqa: F811
    import streamlit as st
    pages, went = [], []
    real = st.navigation
    monkeypatch.setattr(st, "navigation", lambda p, **kw: pages.extend(p) or real(p, **kw))
    monkeypatch.setattr(st, "switch_page", lambda page, query_params=None: went.append((page, query_params)))
    ran(AppTest.from_file(str(PY / "hub.py"), default_timeout=60))
    assert "API keys" not in [p.title for p in pages if p.visibility == "visible"]
    old = next(p for p in pages if p.url_path == "keys")
    assert old.visibility == "hidden"
    old._page()
    assert went == [("account/app_account.py", {"section": "api-keys"})]


class FakeBucket:
    """The attachment bucket: `.files` is the set of object names; a name in
    `.stuck` cannot be deleted."""

    def __init__(self, files=()):
        self.files, self.stuck, self.asked = set(files), set(), []
        self.watch = lambda op, name: None      # told of every call
        self.data, self.sizes, self.read = {}, {}, []

    def blob(self, name):
        return FakeBlob(self, name)

    def put(self, name, data, size=None):
        self.files.add(name)
        self.data[name], self.sizes[name] = data, size or len(data)

    def list_blobs(self, prefix=None):
        self.asked.append(prefix)
        self.watch("list", prefix)
        return [FakeBlob(self, n) for n in sorted(self.files) if n.startswith(prefix or "")]


class FakeBlob:
    def __init__(self, bucket, name):
        self.bucket, self.name = bucket, name
        self.size = bucket.sizes.get(name)

    def exists(self):
        self.bucket.watch("exists", self.name)
        return self.name in self.bucket.files

    def upload_from_string(self, data, content_type=None):
        self.bucket.watch("write", self.name)
        self.bucket.put(self.name, data)

    def download_as_bytes(self):
        self.bucket.watch("read", self.name)
        self.bucket.read.append(self.name)
        if self.name in self.bucket.stuck:
            raise RuntimeError("bucket is down")
        return self.bucket.data[self.name]

    def delete(self):
        self.bucket.watch("delete", self.name)
        if self.name in self.bucket.stuck:
            raise RuntimeError("bucket is down")
        self.bucket.files.remove(self.name)


# --- A2: your chats ---------------------------------------------------------------

def seed(fs, app, sid, user=ME, title=None, n=2, day=1, messages=None):  # noqa: F811
    fs.seed_chat(app, sid, user, title or f"Title {sid}",
                 messages=messages or [{"role": "user", "content": f"secret of {sid}"}] * n,
            updated_at=f"2026-12-{day:02d}T10:30:00+00:00")


def ids(fs, app="chat"):  # noqa: F811
    return sorted(fs.docs.get(f"aiui_{app}_sessions", {}))


@pytest.fixture
def three(account):
    """Three chats of mine, one of somebody else."""
    seed(account.fs, "chat", "old", day=1, n=2)
    seed(account.fs, "chat", "new", day=20, n=6)
    seed(account.fs, "chat", "mid", day=10, n=4)
    seed(account.fs, "chat", "theirs", user=OTHER, day=21)
    return account


def test_my_chats_are_listed_newest_first(three, monkeypatch):
    monkeypatch.setattr(times, "now", lambda: datetime(2026, 12, 24, 12, tzinfo=timezone.utc))
    at = three()
    assert [t.value for t in at.text] == ["Title new", "6", "Title mid", "4", "Title old", "2"]
    assert [as_read(m.value) for m in at.markdown if "<span title=\"EST\">Dec" in m.value or "EST\">Sun" in m.value] == [
        "Sun 5:30", "Dec 10, 5:30", "Dec 1, 5:30"]
    assert "theirs" not in shown(at) and "secret" not in shown(at)


def lines_of_buttons(block):
    """The labels in each horizontal container under this block."""
    found = []
    for child in getattr(block, "children", {}).values():
        flex = getattr(getattr(child, "proto", None), "flex_container", None)
        if flex is not None and flex.direction == flex.HORIZONTAL and hasattr(child, "children"):
            labels = [b.label for b in child.children.values() if b.type == "button"]
            found += [labels] if labels else []
        found += lines_of_buttons(child)
    return found


def test_what_can_be_done_with_a_chat_is_together_at_the_end_of_its_row(three):
    at = three()
    rows = [c for c in at.columns if c.button]
    assert [[b.label for b in c.button] for c in rows] == [["Open", "Rename", "Pin", "Delete"]] * 3
    assert [lines_of_buttons(c) for c in rows] == [[["Open", "Rename", "Pin", "Delete"]]] * 3


def test_a_long_list_is_shown_in_parts_and_none_is_left_out(account):
    for i in range(230):
        seed(account.fs, "chat", f"c{i:03d}")
    at = account()
    assert "230 chats" in shown(at)
    assert len([b for b in at.button if b.label == "Open"]) == 50
    click(at, "account_more")
    assert len([b for b in at.button if b.label == "Open"]) == 100


def test_open_goes_to_the_chat(three, monkeypatch):
    import streamlit as st
    went = []
    monkeypatch.setattr(st, "switch_page", lambda page, query_params=None: went.append((page, query_params)))
    at = click(three(), "account_open_chat_mid")
    assert went == [("chat/app_chat.py", None)]
    assert at.session_state["chat_session_id"] == "mid"
    assert len(at.session_state["chat_messages"]) == 4
    assert at.session_state["chat_name"] == "Title mid"


def test_rename_in_the_row(three):
    at = click(three(), "account_rename_chat_mid")
    box = next(t for t in at.text_input if t.key == "account_title_chat_mid")
    assert box.value == "Title mid"
    box.set_value("  A better name ")
    click(at, "account_save_chat_mid")
    doc = three.fs.docs["aiui_chat_sessions"]["mid"]
    assert plain(three.fs.docs, "chat", "mid")["title"] == "A better name"
    assert len(plain(three.fs.docs, "chat", "mid")["messages"]) == 4 and doc["updated_at"].startswith("2026-12-10")
    assert "A better name" in shown(at)
    assert not [t for t in at.text_input if t.key.startswith("account_title")]


def test_cancel_is_beside_save_and_changes_nothing(three):
    at = click(three(), "account_rename_chat_mid")
    assert form_of(at, "account_save_chat_mid") == (
        [("Save", "primary", ""), ("Cancel", "secondary", "escape")], False)
    assert next(b for b in at.button if b.key == "account_rename_chat_mid").disabled
    before = repr(three.fs.docs)
    at.text_input[0].set_value("Draft")
    click(at, "account_cancel_chat_mid")
    assert repr(three.fs.docs) == before and "Title mid" in [t.value for t in at.text]
    assert not [t for t in at.text_input if t.key.startswith("account_title")]
    click(at, "account_rename_chat_mid")
    assert at.text_input[0].value == "Title mid"


def test_an_empty_name_changes_nothing(three):
    at = click(three(), "account_rename_chat_mid")
    at.text_input[0].set_value("   ")
    click(at, "account_save_chat_mid")
    assert plain(three.fs.docs, "chat", "mid")["title"] == "Title mid"
    assert "needs a name" in shown(at)


def test_renaming_the_open_chat_renames_it_there_too(three):
    at = three(chat_session_id="mid", chat_name="Title mid",
               chat_messages=[{"role": "user", "content": "x"}])
    click(at, "account_rename_chat_mid")
    at.text_input[0].set_value("Now this")
    click(at, "account_save_chat_mid")
    assert at.session_state["chat_name"] == "Now this"


def test_delete_one(three):
    at = click(three(), "account_delete_chat_mid")
    assert ids(three.fs) == ["new", "old", "theirs"]
    assert "Title mid" not in [t.value for t in at.text]
    assert "Deleted 1 chat and 0 attached files." in shown(at)


def select(at, *refs):
    for ref in refs:
        next(c for c in at.checkbox if c.key == f"account_select_{ref}").check()
    return ran(at)


def delete_selected(at):
    """Ask, then say yes."""
    return click(click(at, "account_delete_selected"), "account_confirm_yes")


def keys_of(at):
    return [b.key for b in at.button]


def test_delete_selected_asks_first_with_the_number(three):
    at = click(select(three(), "chat_new", "chat_old"), "account_delete_selected")
    assert any("Delete 2 chats" in w.value for w in at.warning)
    assert "Yes, delete 2 chats" in [b.label for b in at.button]
    assert ids(three.fs) == ["mid", "new", "old", "theirs"]          # nothing yet
    click(at, "account_confirm_no")
    assert not at.warning and "account_confirm_yes" not in keys_of(at)
    assert ids(three.fs) == ["mid", "new", "old", "theirs"]


def test_another_selection_is_another_question(three):
    at = click(select(three(), "chat_new"), "account_delete_selected")
    assert any("Delete 1 chat and the files attached to it?" in w.value for w in at.warning)
    select(at, "chat_old")
    assert not at.warning and "account_confirm_yes" not in keys_of(at)
    click(at, "account_delete_selected")
    assert any("Delete 2 chats" in w.value for w in at.warning)
    assert ids(three.fs) == ["mid", "new", "old", "theirs"]


def test_delete_selected(three):
    at = three()
    assert next(b for b in at.button if b.key == "account_delete_selected").disabled
    delete_selected(select(at, "chat_new", "chat_old"))
    assert ids(three.fs) == ["mid", "theirs"]
    assert "Deleted 2 chats and 0 attached files." in shown(at)


def test_deleting_the_open_chat_closes_it(three):
    at = three(chat_session_id="mid", chat_name="Title mid", compact={"cut": 1, "summary": "s"},
               chat_messages=[{"role": "user", "content": "x"}])
    click(at, "account_delete_chat_mid")
    assert at.session_state["chat_messages"] == []
    assert at.session_state["chat_session_id"] is None
    assert at.session_state["chat_name"] is None
    assert "compact" not in at.session_state


def test_deleting_another_chat_leaves_the_open_one(three):
    at = three(chat_session_id="mid", chat_messages=[{"role": "user", "content": "x"}])
    click(at, "account_delete_chat_old")
    assert at.session_state["chat_session_id"] == "mid"
    assert len(at.session_state["chat_messages"]) == 1


def test_the_store_refuses_somebody_elses_chat(three):
    client, _ = session_store.get_client({})
    assert session_store.rename_session(client, "chat", ME, "theirs", "Mine now") is False
    assert session_store.delete_session(client, "chat", ME, "theirs") is False
    assert session_store.load_session(client, "chat", ME, "theirs") is None
    assert plain(three.fs.docs, "chat", "theirs")["title"] == "Title theirs"


# --- the chats of the Search Bot page, which is gone -----------------------------------

def buttons(at, ref):
    return [b.label for b in at.button if str(b.key).startswith("account_")
            and str(b.key).endswith(f"_{ref}")]


def test_search_bot_chats_have_their_own_section(three):
    assert "Search Bot (archived)" not in shown(three())
    seed(three.fs, "search_ui", "s1", title="A search", day=25)
    seed(three.fs, "search_ui", "theirs2", user=OTHER)
    session_cache.invalidate()
    at = three()                                        # in user mode
    assert [s.value for s in at.subheader] == ["Time zone", "Your chats", "Search Bot (archived)",
                                               "Delete all my chats"]
    assert "3 chats. Deleting" in shown(at) and "1 chat of a page that is gone" in shown(at)
    assert [b.key for b in at.button if b.label == "Open"][-1] == "account_open_search_ui_s1"
    assert buttons(at, "search_ui_s1") == ["Open", "Download", "Delete"]
    assert buttons(at, "chat_mid") == ["Open", "Rename", "Pin", "Delete"]
    click(at, "account_delete_search_ui_s1")
    assert ids(three.fs, "search_ui") == ["theirs2"] and "Deleted 1 chat" in shown(at)
    assert "Search Bot (archived)" not in shown(at)


def test_one_pinned_before_can_be_unpinned(account):
    seed(account.fs, "search_ui", "s1")
    client, _ = session_store.get_client({})
    session_store.pin_session(client, "search_ui", ME, "s1")
    at = account()
    assert buttons(at, "search_ui_s1") == ["Open", "Download", "Unpin", "Delete"]
    click(at, "account_pin_search_ui_s1")
    assert buttons(at, "search_ui_s1") == ["Open", "Download", "Delete"]


def test_an_archived_chat_is_read_on_the_page_and_changes_nothing(account, monkeypatch):
    import streamlit as st
    monkeypatch.setattr(st, "switch_page", lambda p: pytest.fail(f"went to {p}"))
    for sid in ("s1", "s2"):
        seed(account.fs, "search_ui", sid, messages=[
            {"role": "user", "content": f"who is {sid}?"},
            {"role": "assistant", "content": "nobody", "warning": "Web search unavailable: 403"}])
    before = repr(account.fs.docs)
    at = account()
    assert "who is" not in shown(at)
    click(at, "account_open_search_ui_s1")
    assert "Read-only" in shown(at) and "who is s1?" in shown(at) and "403" in shown(at)
    assert not at.chat_input and repr(account.fs.docs) == before
    click(at, "account_open_search_ui_s2")              # one at a time, whichever is above
    assert "who is s2?" in shown(at) and "who is s1?" not in shown(at)
    click(at, "account_open_search_ui_s1")
    assert "who is s1?" in shown(at) and "who is s2?" not in shown(at)
    click(at, "account_read_close")
    assert "who is" not in shown(at)


def test_an_archived_chat_of_somebody_else_is_not_read(account):
    seed(account.fs, "search_ui", "s1")
    seed(account.fs, "search_ui", "theirs2", user=OTHER)
    at = account(account_reading="search_ui_theirs2")
    assert "secret of theirs2" not in shown(at) and "Read-only" not in shown(at)


@pytest.mark.parametrize("key, name", [("account_delete_chat_mid", "delete_session"),
                                       ("account_open_chat_mid", "load_session")])
def test_a_store_that_fails_says_so(three, monkeypatch, key, name):
    def down(*a, **k):
        raise RuntimeError("store is down")
    at = three()
    monkeypatch.setattr(session_store, name, down)
    click(at, key)
    assert any("store is down" in e.value for e in at.error)
    assert "mid" in ids(three.fs)


def test_a_list_that_cannot_be_read_says_so(account, monkeypatch):
    def down(*a, **k):
        raise RuntimeError("store is down")
    monkeypatch.setattr(session_store, "chat_summaries", down)
    assert any("store is down" in e.value for e in account().error)


def test_no_store_at_all_says_so(account, monkeypatch):
    monkeypatch.setattr(session_store, "firestore", None)
    assert any("google-cloud-firestore not installed" in e.value for e in account().error)


# --- A3: delete all my chats --------------------------------------------------------

@pytest.fixture
def full(three, monkeypatch):
    """Three chats and a search of mine with pictures, one of them left behind
    by a chat deleted long ago; a chat and a picture of somebody else."""
    seed(three.fs, "search_ui", "s1")
    seed(three.fs, "search_ui", "theirs2", user=OTHER)
    bucket = FakeBucket([attachments._path(ME, "mid", "a"), attachments._path(ME, "s1", "b"),
                         attachments._path(ME, "long-gone", "c"),
                         attachments._path(OTHER, "theirs", "d"), "something/else.png"])
    monkeypatch.setenv("GCS_BUCKET", "a-bucket")
    monkeypatch.setattr(attachments, "bucket_for", lambda cfg: (bucket, None))
    three.bucket = bucket
    return three


def delete_all(at, typed):
    next(t for t in at.text_input if t.key == "account_typed").set_value(typed)
    return click(at, "account_delete_all")


def test_delete_all_takes_everything_of_mine_and_nothing_else(full):
    at = full(chat_session_id="mid", chat_messages=[{"role": "user", "content": "x"}])
    assert ("This permanently deletes all your chats and attached files. Usage counts used "
            "for limits are kept, without any message content.") in shown(at)
    delete_all(at, "DELETE")
    assert "Deleted 4 chats and 3 attached files." in shown(at)
    assert (ids(full.fs), ids(full.fs, "search_ui")) == (["theirs"], ["theirs2"])
    assert full.bucket.files == {attachments._path(OTHER, "theirs", "d"), "something/else.png"}
    assert "chat_messages" not in at.session_state      # nothing of the open chat …
    assert "chat_session_id" not in at.session_state
    assert ME in shown(at)                              # … and still signed in


@pytest.mark.parametrize("typed", ["", "delete", "DELETE ALL", "yes"])
def test_nothing_goes_without_the_typed_word(full, typed):
    at = delete_all(full(), typed)
    assert ids(full.fs) == ["mid", "new", "old", "theirs"]
    assert len(full.bucket.files) == 5
    assert "Nothing was deleted" in shown(at)


def test_delete_all_twice_is_harmless(full):
    at = delete_all(full(), "DELETE")
    delete_all(at, "DELETE")
    assert "Deleted 0 chats and 0 attached files." in shown(at)
    assert ids(full.fs) == ["theirs"]


def test_more_chats_than_a_page_or_a_query_limit(account, monkeypatch):
    monkeypatch.setattr(attachments, "bucket_for", lambda cfg: (None, ""))
    for i in range(230):
        seed(account.fs, "chat", f"c{i}")
    assert "Deleted 230 chats and 0 attached files." in shown(delete_all(account(), "DELETE"))
    assert ids(account.fs) == []


def test_what_could_not_be_deleted_is_said_with_the_counts(full, monkeypatch):
    full.bucket.stuck = {attachments._path(ME, "mid", "a")}
    at = delete_all(full(), "DELETE")
    error = " ".join(e.value for e in at.error)
    assert "Deleted 4 chats and 2 attached files." in error and "bucket is down" in error
    # trying again finishes the job
    full.bucket.stuck = set()
    assert "Deleted 0 chats and 1 attached file." in shown(delete_all(at, "DELETE"))


def test_a_bucket_that_cannot_be_reached_is_an_error(full, monkeypatch):
    monkeypatch.setattr(attachments, "bucket_for", lambda cfg: (None, "no access"))
    at = delete_all(full(), "DELETE")
    assert any("no access" in e.value and "Deleted 4 chats" in e.value for e in at.error)


def test_a_store_that_fails_keeps_going_and_says_so(full, monkeypatch):
    real = session_store._own_sessions

    def half(client, app, user):
        if app == "chat":
            raise RuntimeError("store is down")
        return real(client, app, user)
    at = full()
    monkeypatch.setattr(session_store, "_own_sessions", half)
    delete_all(at, "DELETE")
    assert any("store is down" in e.value and "Deleted 1 chat " in e.value for e in at.error)


@pytest.mark.parametrize("user", [None, "", "unknown"])
def test_no_owner_no_deletion(full, user):
    """require_login() says "unknown" when Google sent no address: that is
    nobody's, or several people's."""
    client, _ = session_store.get_client({})
    count, errors = session_store.delete_all_sessions(client, user)
    assert count == 0 and errors
    count, errors = attachments.delete_all({"gcs_bucket": "a-bucket"}, user)
    assert count == 0 and errors
    assert len(full.bucket.files) == 5 and full.bucket.asked == []


# --- a chat goes with its attachments -----------------------------------------------

def picture(path):
    return [{"role": "user", "content": "look", "attachments": [
        {"name": "p.png", "sha": "a", "kind": "image", "gcs_path": path}]}]


def test_deleting_a_chat_takes_its_files_and_no_others(full):
    before = set(full.bucket.files)
    at = click(full(), "account_delete_chat_mid")
    assert before - full.bucket.files == {attachments._path(ME, "mid", "a")}
    assert "Deleted 1 chat and 1 attached file." in shown(at)
    assert not at.error


def test_delete_selected_takes_the_files_of_each(full):
    full.bucket.files.add(attachments._path(ME, "new", "z"))
    at = select(full(), "chat_new", "chat_mid", "search_ui_s1")
    delete_selected(at)
    assert "Deleted 3 chats and 3 attached files." in shown(at)
    assert full.bucket.files == {attachments._path(ME, "long-gone", "c"),
                                 attachments._path(OTHER, "theirs", "d"), "something/else.png"}


@pytest.mark.parametrize("path", [attachments._path(OTHER, "theirs", "d"),
                                  attachments._path(ME, "long-gone", "c"),
                                  "something/else.png"])
def test_a_file_that_is_not_in_the_chats_own_folder_is_left_and_said(full, path):
    seed(full.fs, "chat", "odd", messages=picture(path))
    before = set(full.bucket.files)
    at = click(full(), "account_delete_chat_odd")
    assert "odd" not in ids(full.fs)
    assert full.bucket.files == before
    assert any("1 attached file could not be tied to its chat" in e.value for e in at.error)


def test_files_that_cannot_be_deleted_keep_the_chat_so_it_can_be_tried_again(full):
    full.bucket.stuck = {attachments._path(ME, "mid", "a")}
    at = click(full(), "account_delete_chat_mid")
    assert "mid" in ids(full.fs)
    assert any("bucket is down" in e.value and "Deleted 0 chats" in e.value for e in at.error)
    full.bucket.stuck = set()
    click(at, "account_delete_chat_mid")
    assert "mid" not in ids(full.fs)


@pytest.mark.parametrize("sid", ["", None, "a/b", "theirs"])
def test_no_chat_of_mine_no_file_deleted(full, sid):
    client, _ = session_store.get_client({})
    gone = attachments.delete_chat({"gcs_bucket": "a-bucket"}, client, "chat", ME, sid)
    assert (gone.chat, gone.files) == (False, 0)
    assert len(full.bucket.files) == 5 and "theirs" in ids(full.fs)


def test_the_sidebar_delete_takes_the_files_too(full, mock_backend):  # noqa: F811
    import session_cache
    session_cache.invalidate()
    app, mine, sha = "chat", "mid", "a"
    at = AppTest.from_file(str(PY / "chat" / "app_chat.py"), default_timeout=60)
    at.session_state["ui_mode"] = True
    ran(at)
    full.bucket.stuck = {attachments._path(ME, mine, sha)}
    click(at, f"{app}_del_{mine}")
    click(at, f"{app}_del_yes_{mine}")
    assert mine in ids(full.fs, app)
    assert any("bucket is down" in e.value for e in at.error)      # said, not swallowed
    full.bucket.stuck = set()
    click(at, f"{app}_del_{mine}")
    click(at, f"{app}_del_yes_{mine}")
    assert mine not in ids(full.fs, app)
    assert attachments._path(ME, mine, sha) not in full.bucket.files
    assert not any("bucket is down" in e.value for e in at.error)


# --- A4: the cases the tests above leave open ------------------------------------------

def test_a_planted_selection_or_question_does_not_reach_somebody_elses_chat(three):
    """What the session holds names chats; the store's owner check decides."""
    at = select(three(account_select_chat_theirs=True,
                      account_confirm=[("chat", "theirs")]), "chat_mid")
    delete_selected(at)
    assert ids(three.fs) == ["new", "old", "theirs"]


def test_a_rename_that_fails_says_so(three, monkeypatch):
    def down(*a, **k):
        raise RuntimeError("store is down")
    at = click(three(), "account_rename_chat_mid")
    monkeypatch.setattr(session_store, "rename_session", down)
    at.text_input[0].set_value("Another")
    click(at, "account_save_chat_mid")
    assert any("store is down" in e.value for e in at.error)
    assert plain(three.fs.docs, "chat", "mid")["title"] == "Title mid"


def test_one_failure_among_the_selected_is_counted_and_said(three, monkeypatch):
    real = session_store.delete_session

    def some(client, app, user, sid):
        if sid == "old":
            raise RuntimeError("store is down")
        return real(client, app, user, sid)
    monkeypatch.setattr(session_store, "delete_session", some)
    at = delete_selected(select(three(), "chat_new", "chat_old", "chat_mid"))
    assert ids(three.fs) == ["old", "theirs"]
    assert any("Deleted 2 chats" in e.value and "Could not delete 1: Title old: store is down"
               in e.value for e in at.error)


def test_every_action_leaves_somebody_elses_chat_as_it_was(full):
    theirs = {app: dict(full.fs.docs[f"aiui_{app}_sessions"][sid])
              for app, sid in (("chat", "theirs"), ("search_ui", "theirs2"))}
    at = click(full(), "account_rename_chat_mid")
    at.text_input[0].set_value("Renamed")
    click(at, "account_save_chat_mid")
    click(at, "account_delete_chat_mid")
    delete_selected(select(at, "chat_new"))
    delete_all(at, "DELETE")
    assert full.fs.docs["aiui_chat_sessions"] == {"theirs": theirs["chat"]}
    assert full.fs.docs["aiui_search_ui_sessions"] == {"theirs2": theirs["search_ui"]}
    assert attachments._path(OTHER, "theirs", "d") in full.bucket.files
