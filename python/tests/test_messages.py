"""A chat in the store: its document, and one document per message under it.

What a save writes, what a reader gets back, and that nothing is left behind by a
delete (chats from before are test_owner.py's). The Firestore is
test_session_cache.py's fake: it refuses a document over 1 MiB and a commit over
10 MiB or 500 writes, and does not delete messages with their chat.

    .venv/bin/python -m pytest python/tests/test_messages.py -q
"""
import copy

import pytest
from conftest import owned
from google.api_core.exceptions import InvalidArgument, ServiceUnavailable
from test_account import FakeBucket
from test_encrypt import BEFORE, ME, OTHER, TURNS, fs, mine  # noqa: F401

import attachments
import export_chats
import session_cache
import session_store
import vault

CHATS = "aiui_chat_sessions"
UNDER = f"{CHATS}/c1/messages"


@pytest.fixture(autouse=True)
def bucket(monkeypatch):
    made = FakeBucket()
    monkeypatch.setattr(attachments, "bucket_for", lambda cfg: (made, None))
    return made


def turns(n, size=10, tag="m"):
    return [{"role": "user" if i % 2 == 0 else "assistant", "content": f"{tag}{i} " + "x" * size}
            for i in range(n)]


def save(mine, messages, sid="c1", title="t"):  # noqa: F811
    session_store.save_session(mine.client, "chat", ME, sid, title, messages)


def load(mine, sid="c1"):  # noqa: F811
    return session_store.load_session(mine.client, "chat", ME, sid)


def forget():
    """As a browser session that has not had this chat open."""
    session_store.st.session_state.pop("_stored_chat", None)


# --- saving --------------------------------------------------------------------------

def test_a_save_writes_only_what_is_new_or_changed(fs, mine):  # noqa: F811
    chat = turns(6)
    save(mine, chat)
    assert fs.written[-7:] == [*((UNDER, f"{n:06d}") for n in range(6)), (CHATS, "c1")]
    for known in (True, False):                 # also in a tab that has only read it
        chat += turns(2, tag="new")
        chat[1]["content"] += " edited"
        if not known:
            forget()
        del fs.written[:]
        queries = fs.queries
        save(mine, chat)
        assert fs.written == [(UNDER, "000001"), (UNDER, f"{len(chat) - 2:06d}"),
                              (UNDER, f"{len(chat) - 1:06d}"), (CHATS, "c1")]
        assert fs.queries - queries == (0 if known else 1)
        assert load(mine)["messages"] == chat
    del fs.written[:]
    save(mine, chat, title="another name")
    assert fs.written == [(CHATS, "c1")] and load(mine)["title"] == "another name"


def test_a_message_is_tied_to_its_place_chat_app_and_owner(mine):  # noqa: F811
    enc = vault.seal(mine.dek, "chat", "c1", ME, {"role": "user"}, 3)
    assert vault.unseal(mine.dek, "chat", "c1", ME, enc, 3) == {"role": "user"}
    for where in (("search_ui", "c1", ME, enc, 3), ("chat", "c2", ME, enc, 3),
                  ("chat", "c1", OTHER, enc, 3), ("chat", "c1", ME, enc, 2),
                  ("chat", "c1", ME, enc, "title"), ("chat", "c1", ME, enc)):
        with pytest.raises(vault.Unreadable):
            vault.unseal(mine.dek, *where)


def test_swapped_or_missing_messages_are_not_passed_off_as_the_chat(fs, mine):  # noqa: F811
    save(mine, turns(3))
    docs = fs.docs[UNDER]
    docs["000000"], docs["000001"] = docs["000001"], docs["000000"]
    with pytest.raises(vault.Unreadable):
        load(mine)
    forget()
    save(mine, turns(3))                        # and a save puts them right
    assert load(mine)["messages"] == turns(3)
    del docs["000001"]
    with pytest.raises(vault.Unreadable):
        load(mine)


def test_a_chat_over_a_mebibyte(fs, mine):  # noqa: F811
    """Far over what one document may hold, and over what one commit may."""
    chat = turns(150, size=100_000)
    with pytest.raises(InvalidArgument):        # what it was stored as before
        mine.client.collection(CHATS).document("old").set(
            {"enc": vault.seal(mine.dek, "chat", "old", ME, {"title": "t", "messages": chat})})
    save(mine, chat)
    assert fs.commits > 1 and load(mine) == {"title": "t", "messages": chat}
    commits = fs.commits
    chat += turns(1, size=100_000, tag="more")
    save(mine, chat)
    assert fs.commits == commits + 1 and load(mine)["messages"] == chat
    session_store.save_session(mine.client, "chat", ME, "many", "t", turns(1100))
    assert load(mine, "many")["messages"] == turns(1100)
    assert session_store.delete_all_sessions(mine.client, ME) == (2, [])
    assert not any(fs.docs[c] for c in fs.docs if c.startswith("aiui_"))


def fail_commit(monkeypatch, client, nth):
    """The nth commit from here on, and all after it, do not arrive."""
    made = type(client.batch())
    real, seen = made.commit, []

    def commit(self):
        seen.append(1)
        if len(seen) >= nth:
            raise ServiceUnavailable("store is down")
        real(self)
    monkeypatch.setattr(made, "commit", commit)
    return lambda: monkeypatch.setattr(made, "commit", real)


def test_a_save_that_breaks_off_loses_nothing(fs, mine, monkeypatch):  # noqa: F811
    old = turns(4)
    save(mine, old)
    repair = fail_commit(monkeypatch, mine.client, 2)
    longer = old + turns(120, size=100_000, tag="n")
    with pytest.raises(ServiceUnavailable):
        save(mine, longer)
    assert load(mine)["messages"] == old        # what did arrive is not part of it
    repair()
    save(mine, longer)
    assert load(mine)["messages"] == longer


def test_a_first_save_that_breaks_off_can_still_be_deleted(fs, mine, monkeypatch):  # noqa: F811
    repair = fail_commit(monkeypatch, mine.client, 2)
    with pytest.raises(ServiceUnavailable):
        save(mine, turns(120, size=100_000))
    repair()
    assert fs.docs[UNDER] and session_store.delete_all_sessions(mine.client, ME) == (1, [])
    assert not fs.docs[UNDER] and not fs.docs[CHATS]


def test_two_tabs_with_one_chat(fs, mine):  # noqa: F811
    """The last to save has its chat stored whole, never a mix of both."""
    start = turns(2)
    save(mine, start)
    state = session_store.st.session_state
    tab_a = copy.deepcopy(state["_stored_chat"])
    save(mine, start + turns(6, tag="b"))       # another tab, longer
    state["_stored_chat"] = tab_a
    save(mine, start + turns(2, tag="a"))
    assert load(mine)["messages"] == start + turns(2, tag="a")
    assert len(fs.docs[UNDER]) == 4             # nothing of the longer one is left


def test_a_chat_of_somebody_else_is_not_saved_over(fs, mine):  # noqa: F811
    fs.seed(CHATS, "c1", app="chat", owner=owned(OTHER), count=0, updated_at=BEFORE)
    before = repr(fs.docs)
    with pytest.raises(PermissionError):
        save(mine, TURNS)
    assert repr(fs.docs) == before


# --- deleting --------------------------------------------------------------------------

@pytest.mark.parametrize("how", ["one", "all", "lost key"])
def test_deleting_leaves_no_message_behind(fs, mine, how):  # noqa: F811
    for sid in ("c1", "c2"):
        save(mine, TURNS, sid)
    session_store.save_session(mine.client, "search_ui", ME, "s1", "t", TURNS)
    theirs = f"{CHATS}/theirs/messages"
    fs.seed(CHATS, "theirs", app="chat", owner=owned(OTHER), count=1, updated_at=BEFORE)
    fs.seed(theirs, "000000", owner=owned(OTHER), enc={})
    before = repr((fs.docs[theirs], fs.docs[CHATS]["theirs"]))
    if how == "one":
        assert attachments.delete_chat({}, mine.client, "chat", ME, "c1").chat
        assert len(fs.docs[f"{CHATS}/c2/messages"]) == 2 and "c2" in fs.docs[CHATS]
        assert not fs.docs[UNDER] and "c1" not in fs.docs[CHATS]
    else:
        if how == "lost key":
            session_store.delete_key_record(mine.client, ME)
        ok, said = attachments.delete_all_chats({}, mine.client, ME)
        assert ok and said.startswith("Deleted 3 chats")
        assert {c: list(d) for c, d in fs.docs.items() if d and c != "users"} == \
            {CHATS: ["theirs"], theirs: ["000000"]}
    assert repr((fs.docs[theirs], fs.docs[CHATS]["theirs"])) == before


def test_the_messages_go_first(fs, mine, monkeypatch):  # noqa: F811
    save(mine, TURNS)
    repair = fail_commit(monkeypatch, mine.client, 1)
    gone, errors = session_store.delete_all_sessions(mine.client, ME)
    assert gone == 0 and "store is down" in errors[0] and "c1" in fs.docs[CHATS]
    repair()
    assert session_store.delete_session(mine.client, "chat", ME, "c1")
    assert not fs.docs[UNDER]


def test_a_chat_saved_while_it_is_deleted_leaves_nothing(fs, mine, monkeypatch):  # noqa: F811
    save(mine, TURNS)
    real, once = session_store._delete_messages, []

    def slow(client, ref, ids):
        real(client, ref, ids)
        if not once:                            # the other tab's reply arrives now
            once.append(1)
            forget()
            save(mine, TURNS + turns(2))
    monkeypatch.setattr(session_store, "_delete_messages", slow)
    assert session_store.delete_session(mine.client, "chat", ME, "c1")
    assert not fs.docs[UNDER] and not fs.docs[CHATS]


# --- reading on the pages ----------------------------------------------------------------------

def test_the_list_reads_no_message_and_the_export_all(fs, mine):  # noqa: F811
    save(mine, turns(4), "c1", "First")
    save(mine, turns(2), "c2", "Second")
    seen = session_store.chat_summaries(mine.client, ME)
    assert {(s["id"], s["count"]) for s in seen} == {("c1", 4), ("c2", 2)}
    del fs.docs[f"{CHATS}/c2/messages"]["000001"]
    made = export_chats.build({}, mine.client, ME)
    assert made.chats == 1 and any(p.startswith("Chat c2 ") for p in made.problems)


def test_a_chat_that_cannot_be_opened_is_a_sentence(fs, mine, monkeypatch):  # noqa: F811
    monkeypatch.setattr(session_store, "open_in_page", lambda *a: None)
    save(mine, TURNS)
    assert session_cache.open_chat(mine.client, "chat", ME, "c1") is None
    assert session_cache.open_chat(mine.client, "chat", ME, "no") == "That chat no longer exists."
    del fs.docs[UNDER]["000000"]
    assert session_cache.open_chat(mine.client, "chat", ME, "c1") == \
        "Could not open the chat: Cannot be read with this key"
