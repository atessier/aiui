"""What is stored can be read only with a key its owner holds.

Firestore and the bucket are in-memory fakes; the crypto is real.

    .venv/bin/python -m pytest python/tests/test_encrypt.py -q
"""
import base64
import io
import json
import re
import subprocess
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import name_backend, owned
from google.api_core.exceptions import FailedPrecondition
from streamlit.testing.v1 import AppTest

import attachments
import session_cache
import session_store
import tab_key
import unlock
import vault
from test_account import FakeBucket
from test_session_cache import Backend

PY = Path(__file__).resolve().parent.parent
HUB, CHAT = str(PY / "hub.py"), str(PY / "chat" / "app_chat.py")
ACCOUNT = str(PY / "account" / "app_account.py")
ME, OTHER = "dev@example.invalid", "other@example.invalid"
MINE, THEIRS = owned(ME), owned(OTHER)


@pytest.fixture
def fs(locked_fs, no_live_rigs, monkeypatch):
    engine = ThreadingHTTPServer(("127.0.0.1", 0), Backend)
    threading.Thread(target=engine.serve_forever, args=(0.02,), daemon=True).start()
    name_backend(monkeypatch, f"http://127.0.0.1:{engine.server_address[1]}/v1", "mock")
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", "127.0.0.1")
    monkeypatch.setenv("AIUI_MCP_URL", "http://127.0.0.1:9")
    for var in ("K_SERVICE", "K_REVISION", "AIUI_OWNERS", "GCS_BUCKET", "AIUI_GATEWAY_URL",
                "RIG_SWITCHES"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(unlock, "WRONG_KEY_WAIT_S", 0)
    yield locked_fs
    engine.shutdown()
    engine.server_close()


class Tab:
    """The browser tab: `.stored` is its sessionStorage entry, and it answers as
    tab_key.js does. `.sent` is every request."""

    def __init__(self):
        self.stored, self.sent = None, []

    def mount(self, **data):
        self.sent.append(data)
        found = kept = None
        if data.get("clear"):
            self.stored = None
        elif data.get("keep"):
            self.stored, kept = data["keep"], True
        elif data.get("ask"):
            found = self.stored
        return SimpleNamespace(found=found, kept=kept)


@pytest.fixture
def tab(monkeypatch):
    t = Tab()
    monkeypatch.setattr(tab_key, "mount", t.mount)
    return t


@pytest.fixture
def bucket(monkeypatch):
    b = FakeBucket()
    monkeypatch.setattr(attachments, "bucket_for", lambda cfg: (b, None))
    return b


def ran(at):
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def opened(path=HUB, **state):
    at = AppTest.from_file(path, default_timeout=60)
    for key, value in state.items():
        at.session_state[key] = value
    return ran(at)


def click(at, match):
    next(b for b in at.button if match in (b.key, b.label)).click()
    return ran(at)


def fill(at, key, text):
    next(t for t in at.text_input if t.key == key).set_value(text)
    return at


def setup(at):
    """Through the setup screen; the key, as the user saved it."""
    key = at.code[0].value
    click(fill(at, "vault_last_group", key.rsplit("-", 1)[1]), "vault_saved")
    return key


def unlock_with(at, typed):
    return click(fill(at, "vault_key", typed), "vault_unlock_go")


def held(at):
    """All this session has in the server's memory."""
    return repr({k: at.session_state[k] for k in at.session_state._state.filtered_state})


def titles(at):
    return [t.value for t in at.title]


LOCKED = ["Unlock your chats"]


def record(fs, user=ME):  # noqa: F811
    return fs.docs["users"][owned(user)]["encryption_key"]


def readable(fs):  # noqa: F811
    """Everything the store holds, as somebody reading it would see it."""
    return repr(fs.docs)


# --- K1: the key ---------------------------------------------------------------------

def test_a_user_key_reads_back_however_it_is_typed():
    for _ in range(50):
        key = vault.new_user_key()
        text = vault.shown(key)
        assert [len(g) for g in text.split("-")] == [4, 4, 4, 4, 4, 6]
        for typed in (text, text.lower(), text.replace("-", " "), f"  {text}\n",
                      text.replace("O", "0").replace("B", "8")):
            assert vault.parse(typed) == key


@pytest.mark.parametrize("typed", ["", None, "ABCD", "A" * 25, "A" * 27, "é" * 26, "9" * 26])
def test_what_is_no_key_is_a_wrong_key(typed):
    with pytest.raises(vault.WrongKey) as e:
        vault.parse(typed)
    assert not typed or typed not in str(e.value)
    assert e.value.__cause__ is None


def test_wrap_and_unwrap():
    key, dek = vault.new_user_key(), vault.new_dek()
    rec = vault.wrap(dek, key, ME)
    assert (len(key), len(dek), len(rec["salt"]), rec["version"]) == (16, 32, 16, 1)
    assert vault.unwrap(rec, key, ME) == dek
    assert dek not in rec["wrapped"] and key not in rec["wrapped"]
    again = vault.wrap(dek, key, ME)
    assert again["salt"] != rec["salt"] and again["wrapped"] != rec["wrapped"]
    for wrong in ((rec, vault.new_user_key(), ME), (rec, key, OTHER),
                  ({**rec, "version": 2}, key, ME), ({**rec, "salt": b"0" * 16}, key, ME),
                  ({}, key, ME)):
        with pytest.raises(vault.WrongKey):
            vault.unwrap(*wrong)


@pytest.mark.parametrize("path", [HUB, CHAT, ACCOUNT])
def test_a_new_user_gets_a_key_before_anything_else(fs, path):
    at = opened(path, ui_mode=True)
    assert [t.value for t in at.title] == ["Your encryption key"]
    assert "aiui-brand" in at.main.get("html")[-1].proto.body
    assert len(at.code) == 1 and not at.chat_input and not at.page_link
    assert "users" not in fs.docs or "encryption_key" not in fs.docs["users"].get(MINE, {})


def test_setup_stores_the_wrapped_key_and_opens_the_app(fs):
    fs.seed("users", ME, email=ME, prefs={"web_access": False})
    at = opened()
    shown = at.code[0].value
    assert ran(at).code[0].value == shown                   # the same one until it is saved
    click(fill(at, "vault_last_group", "WRONG2"), "vault_saved")
    assert "not the last group" in at.error[0].value and MINE not in fs.docs["users"]
    key = setup(at)
    assert key == shown and at.page_link and not at.code    # the hub; the key is gone
    assert set(record(fs)) == {"version", "salt", "wrapped", "created_at"}
    assert fs.docs["users"][MINE]["prefs"] == {"web_access": False}
    assert len(vault.unwrap(record(fs), vault.parse(key), MINE)) == 32


def test_the_user_key_is_nowhere_after_setup(fs, capfd):
    at = opened()
    key = setup(at)
    raw = vault.parse(key)
    dek = vault.unwrap(record(fs), raw, MINE)
    logged = "".join(capfd.readouterr())
    for secret in (key, key.replace("-", ""), repr(raw)[2:-1], raw.hex()):
        assert secret not in readable(fs) and secret not in logged
    assert repr(dek)[2:-1] not in readable(fs) and dek.hex() not in logged


def test_two_tabs_setting_up_at_once_keep_the_first_key(fs):
    one, two = opened(), opened()
    key = setup(one)
    before = dict(record(fs))
    setup(two)
    assert record(fs) == before
    assert vault.unwrap(record(fs), vault.parse(key), MINE)
    assert "another tab" in two.error[0].value and not two.page_link and not two.code
    unlock_with(two, key)
    assert two.page_link


def test_a_profile_written_meanwhile_costs_a_retry_not_the_key(fs, monkeypatch):
    fs.seed("users", MINE, last_login="x")
    client, _ = session_store.get_client({})
    real, calls = client.write_option, []

    def busy(last_update_time):
        calls.append(1)
        if len(calls) == 1:
            client.collection("users").document(MINE).set({"name": "x"}, merge=True)
        return real(last_update_time)
    client.write_option = busy
    rec = vault.wrap(vault.new_dek(), vault.new_user_key(), MINE)
    assert session_store.create_key_record(client, ME, rec) is True
    assert fs.docs["users"][MINE] == {"last_login": "x", "name": "x", "encryption_key": rec}
    assert session_store.create_key_record(client, ME, {**rec, "version": 9}) is False
    assert record(fs) == rec


def test_a_profile_that_cannot_be_read_is_not_a_new_user(fs, monkeypatch):
    def down(*a):
        raise RuntimeError("store is down")
    monkeypatch.setattr(session_store, "load_key_record", down)
    at = opened()
    assert "store is down" in at.error[0].value
    assert not at.code and not at.page_link


def test_without_a_store_the_app_opens_and_saves_nothing(fs, monkeypatch):
    monkeypatch.setattr(session_store, "firestore", None)
    assert opened().page_link


def test_an_account_without_an_address_gets_no_shared_key(fs, monkeypatch):
    monkeypatch.setattr(session_store, "require_login", lambda cfg, **kw: "unknown")
    at = opened()
    assert at.error and not at.code and not at.page_link and "users" not in fs.docs


# --- K2: unlock ----------------------------------------------------------------------

@pytest.mark.parametrize("path", [HUB, CHAT, ACCOUNT])
def test_a_user_with_a_key_must_give_it(fs, tab, path):
    key = setup(opened())
    tab.stored = None                                       # another browser
    fs.seed("aiui_chat_sessions", "c1", app="chat", user=ME, title="Secret title",
            messages=[], updated_at="2026-12-01T00:00:00+00:00")
    at = opened(path, ui_mode=True)
    assert titles(at) == LOCKED
    assert not at.chat_input and not at.page_link and "Secret title" not in str(at)
    assert next(t for t in at.text_input if t.key == "vault_key").proto.type == 1   # password
    unlock_with(at, key.lower().replace("-", " "))
    assert titles(at) != LOCKED and not at.exception


def test_a_wrong_key_is_refused_after_a_wait(fs, tab, monkeypatch):
    setup(opened())
    tab.stored = None
    at = opened()
    slept = []
    monkeypatch.setattr(unlock, "WRONG_KEY_WAIT_S", 1.0)
    monkeypatch.setattr(unlock.time, "sleep", lambda s: slept.append(s))
    wrong = vault.shown(vault.new_user_key())
    for typed in (wrong, "nonsense"):
        unlock_with(at, typed)
        assert "does not open your chats" in at.error[0].value
        assert typed not in str([e.value for e in at.error])
        assert titles(at) == LOCKED
    assert slept.count(1.0) == 2


def test_somebody_elses_record_does_not_open_with_my_key(fs, tab):
    key = setup(opened())
    fs.docs["users"][MINE]["encryption_key"] = vault.wrap(
        vault.new_dek(), vault.parse(key), THEIRS)
    tab.stored = None
    assert titles(unlock_with(opened(), key)) == LOCKED


def test_a_resumed_tab_unlocks_by_itself(fs, tab):
    at = opened()
    key = setup(at)
    assert tab.stored == key                                # handed over …
    assert key not in held(at)    # … and dropped here
    assert opened().page_link                               # a new session, the same tab
    assert not opened().code


def test_a_key_in_the_tab_that_does_not_fit_is_removed(fs, tab):
    setup(opened())
    tab.stored = vault.shown(vault.new_user_key())
    at = opened()
    assert titles(at) == LOCKED and tab.stored is None


def test_a_tab_that_never_answers_does_not_keep_the_key_on_the_server(fs, monkeypatch):
    monkeypatch.setattr(tab_key, "mount", lambda **d: SimpleNamespace(found=None, kept=None))
    at = opened()
    key = setup(at)
    assert key in held(at)                                  # still waiting for the tab
    for _ in range(unlock._SENDS):
        ran(at)
    assert key not in held(at) and at.page_link


def test_lock_and_change_key_are_side_by_side(fs, tab):
    from test_account import lines_of_buttons
    at = opened(ACCOUNT)
    setup(at)
    assert ["Lock", "Change key"] in lines_of_buttons(at.main)


def test_lock_leaves_nothing_in_the_session_or_the_tab(fs, tab):
    at = opened(ACCOUNT)
    key = setup(at)
    at.session_state["chat_messages"] = [{"role": "user", "content": "a secret"}]
    at.session_state["chat_session_id"] = "c1"
    at.session_state["compact"] = {"sid": "c1", "summary": "a secret"}
    at.session_state["_attachment_blobs"] = {"x": b"a secret"}
    at.session_state["keys_unsaved"] = [{"id": "k", "key": "v", "subject": ME}]
    click(at, "account_lock")
    assert titles(at) == LOCKED and tab.stored is None
    state = held(at)
    assert "secret" not in state and "_vault_open" not in at.session_state
    assert at.session_state["keys_unsaved"]                 # not a chat, and not to be lost
    assert titles(ran(at)) == LOCKED
    assert titles(unlock_with(at, key)) == ["Account"]


def test_the_sign_in_screen_clears_the_tab(tab, monkeypatch):
    monkeypatch.delenv("AIUI_DEV_LOCAL", raising=False)
    monkeypatch.setattr(session_store, "_configure_auth", lambda cfg: False)
    at = AppTest.from_string("import session_store\nsession_store.require_login({})").run()
    assert not at.exception and tab.sent == [{"clear": True}]
    assert not at.title and "aiui-brand" in at.main.get("html")[0].proto.body      # P8: the logo


def test_the_browser_half(tmp_path):
    """tab_key.js: sessionStorage alone, and each request does one thing."""
    js = (PY / "tab_key.js").read_text()
    code = js[:js.index("export default")]
    assert "localStorage." not in js and "document.cookie" not in js
    (tmp_path / "t.mjs").write_text(code + """
const s = { m: {}, getItem(k) { return this.m[k] ?? null; },
            setItem(k, v) { this.m[k] = v; }, removeItem(k) { delete this.m[k]; } };
const out = [], send = (k, v) => out.push([k, v]);
act({ ask: true }, s, send); act({ keep: "K" }, s, send); act({ ask: true }, s, send);
act({}, s, send); act({ clear: true }, s, send); act({ ask: true }, s, send);
console.log(JSON.stringify([out, s.m]));
""")
    done = subprocess.run(["node", str(tmp_path / "t.mjs")], capture_output=True, text=True,
                          timeout=30)
    assert json.loads(done.stdout) == [[["kept", True], ["found", "K"]], {}], done.stderr


# --- K2: "I lost my key" ----------------------------------------------------------------

@pytest.fixture
def lost(fs, tab, bucket):
    """ME with a key, chats in both apps and files, before the unlock screen;
    OTHER with the same."""
    setup(opened())
    tab.stored = None
    fs.docs["users"][THEIRS] = {"encryption_key": {"version": 1}}
    for user, tag in ((ME, "mine"), (OTHER, "theirs")):
        for app in ("chat", "search_ui"):
            fs.seed(f"aiui_{app}_sessions", f"{tag}_{app}", app=app, user=user, title="t",
                    messages=[], updated_at="2026-12-01T00:00:00+00:00")
        bucket.files.add(attachments._path(user, f"{tag}_chat", "a"))
    return click(opened(), "vault_lost")


def everything(fs, bucket):  # noqa: F811
    return repr((fs.docs, sorted(bucket.files)))


@pytest.mark.parametrize("typed", ["", "delete", "yes", "DELETE all"])
def test_starting_over_needs_the_typed_word(lost, fs, bucket, typed):
    assert "Nobody can recover" in lost.warning[0].value
    before = everything(fs, bucket)
    click(fill(lost, "vault_typed", typed), "vault_start_over_go")
    assert "Nothing was deleted" in lost.warning[1].value
    assert everything(fs, bucket) == before and titles(lost) == LOCKED


def test_starting_over_deletes_mine_only_and_makes_a_new_key(lost, fs, bucket):
    old = dict(record(fs))
    theirs = dict(fs.docs["users"][THEIRS])
    click(fill(lost, "vault_typed", "DELETE"), "vault_start_over_go")
    assert titles(lost) == ["Your encryption key"]
    assert "Deleted 2 chats and 1 attached file." in lost.success[0].value
    assert list(fs.docs["aiui_chat_sessions"]) == ["theirs_chat"]
    assert list(fs.docs["aiui_search_ui_sessions"]) == ["theirs_search_ui"]
    assert bucket.files == {attachments._path(OTHER, "theirs_chat", "a")}
    assert fs.docs["users"][THEIRS] == theirs
    assert "encryption_key" not in fs.docs["users"][MINE]
    setup(lost)
    assert lost.page_link and record(fs) != old


def test_the_wrapped_key_goes_first(lost, fs, bucket, monkeypatch):
    seen = []
    real = attachments.delete_all_chats
    monkeypatch.setattr(attachments, "delete_all_chats", lambda *a: seen.append(
        ("encryption_key" in fs.docs["users"][MINE], len(fs.docs["aiui_chat_sessions"])))
        or real(*a))
    click(fill(lost, "vault_typed", "DELETE"), "vault_start_over_go")
    assert seen == [(False, 2)]


def test_if_the_wrapped_key_cannot_be_deleted_nothing_is(lost, fs, bucket, monkeypatch):
    def down(*a):
        raise RuntimeError("store is down")
    monkeypatch.setattr(session_store, "delete_key_record", down)
    before = everything(fs, bucket)
    click(fill(lost, "vault_typed", "DELETE"), "vault_start_over_go")
    assert "Nothing was deleted: store is down" in lost.error[0].value
    assert everything(fs, bucket) == before


def test_what_starting_over_could_not_delete_is_said(lost, fs, bucket):
    bucket.stuck = {attachments._path(ME, "mine_chat", "a")}
    click(fill(lost, "vault_typed", "DELETE"), "vault_start_over_go")
    assert titles(lost) == ["Your encryption key"]
    assert "bucket is down" in lost.error[0].value and "Account page" in lost.error[0].value


# --- K3: what is stored -------------------------------------------------------------------

TURNS = [{"role": "user", "content": "MARKER question é 🦊"},
         {"role": "assistant", "content": "MARKER answer", "reasoning": "MARKER thinking",
          "usage": {"out": 3}, "steps": [{"tool": "x", "result": "MARKER step"}]}]


@pytest.fixture
def mine(fs, monkeypatch):
    """A client, and this process's session open for ME with a real key."""
    client, _ = session_store.get_client({})
    dek = vault.new_dek()
    rec = vault.wrap(dek, vault.new_user_key(), MINE)
    session_store.create_key_record(client, ME, rec)
    state = {"user": ME, "dek": dek, "record": rec}
    monkeypatch.setattr(vault, "st", SimpleNamespace(session_state={vault._OPEN_KEY: state}))
    return SimpleNamespace(client=client, dek=dek, state=state)


def doc_of(fs, sid="c1", app="chat"):  # noqa: F811
    return fs.docs[f"aiui_{app}_sessions"][sid]


def messages_of(fs, sid="c1", app="chat"):  # noqa: F811
    """The message documents of a chat, as stored, in order."""
    kept = fs.docs.get(f"aiui_{app}_sessions/{sid}/messages", {})
    return [kept[k] for k in sorted(kept)]


def test_a_chat_round_trips_and_only_ciphertext_is_stored(fs, mine):
    session_store.save_session(mine.client, "chat", ME, "c1", "MARKER title", TURNS)
    assert session_store.load_session(mine.client, "chat", ME, "c1") == \
        {"title": "MARKER title", "messages": TURNS}
    assert set(doc_of(fs)) == {"app", "owner", "updated_at", "count", "enc_title"}
    stored = [doc_of(fs)["enc_title"], *(m["enc"] for m in messages_of(fs))]
    assert len(stored) == 3 and all(set(enc) == {"v", "data"} for enc in stored)
    assert "MARKER" not in readable(fs) and not any(mine.dek in e["data"] for e in stored)


def test_a_nonce_is_never_used_twice(fs, mine):
    seen = set()
    for i in range(300):
        session_store.save_session(mine.client, "chat", ME, "c1", "t",
                                   [{"role": "user", "content": f"{i}"}])
        seen |= {doc_of(fs)["enc_title"]["data"][:12], messages_of(fs)[0]["enc"]["data"][:12]}
        if i % 3 == 0:
            session_store.rename_session(mine.client, "chat", ME, "c1", "u")
            seen.add(doc_of(fs)["enc_title"]["data"][:12])
    assert len(seen) == 700


def test_a_blob_is_tied_to_its_document_app_and_owner(mine):
    enc = vault.seal(mine.dek, "chat", "c1", ME, {"title": "t", "messages": []})
    assert vault.unseal(mine.dek, "chat", "c1", ME, enc)["title"] == "t"
    flipped = enc["data"][:-1] + bytes([enc["data"][-1] ^ 1])
    for args in ((vault.new_dek(), "chat", "c1", ME, enc), (mine.dek, "search_ui", "c1", ME, enc),
                 (mine.dek, "chat", "c2", ME, enc), (mine.dek, "chat", "c1", OTHER, enc),
                 (mine.dek, "chat", "c1", ME, {**enc, "data": flipped}),
                 (mine.dek, "chat", "c1", ME, {**enc, "v": 2}),
                 (mine.dek, "chat", "c1", ME, {}), (mine.dek, "chat", "c1", ME, None),
                 (mine.dek, "chat", "c1", ME, {"v": 1, "data": "text"})):
        with pytest.raises(vault.Unreadable):
            vault.unseal(*args)


def test_half_an_emoji_does_not_cost_the_chat(mine):
    broken = [{"role": "assistant", "content": "cut \ud83e"}]
    session_store.save_session(mine.client, "chat", ME, "c1", "t", broken)
    assert session_store.load_session(mine.client, "chat", ME, "c1")["messages"] == broken


def test_a_rename_keeps_the_date_and_the_messages(fs, mine):
    fs.seed_chat("chat", "c1", ME, "MARKER old", TURNS, BEFORE, mine.dek)
    messages = repr(messages_of(fs))
    assert session_store.rename_session(mine.client, "chat", ME, "c1", "MARKER new")
    assert doc_of(fs)["updated_at"] == BEFORE and repr(messages_of(fs)) == messages
    assert session_store.load_session(mine.client, "chat", ME, "c1") == \
        {"title": "MARKER new", "messages": TURNS}


def test_a_rename_never_overwrites_a_reply_saved_meanwhile(fs, mine, monkeypatch):
    session_store.save_session(mine.client, "chat", ME, "c1", "t", TURNS[:1])
    real = session_store._data_key

    def slow(client, user):
        monkeypatch.setattr(session_store, "_data_key", real)
        session_store.save_session(client, "chat", ME, "c1", "t", TURNS)
        return real(client, user)
    monkeypatch.setattr(session_store, "_data_key", slow)
    with pytest.raises(FailedPrecondition, match="changed meanwhile"):
        session_store.rename_session(mine.client, "chat", ME, "c1", "new")
    assert session_store.load_session(mine.client, "chat", ME, "c1")["messages"] == TURNS


def test_locked_saves_and_reads_nothing(fs, mine):
    session_store.save_session(mine.client, "chat", ME, "c1", "t", TURNS)
    before = readable(fs)
    vault.close()
    for call in (lambda: session_store.save_session(mine.client, "chat", ME, "c2", "t", TURNS),
                 lambda: session_store.rename_session(mine.client, "chat", ME, "c1", "x"),
                 lambda: session_store.load_session(mine.client, "chat", ME, "c1")):
        with pytest.raises(vault.Locked):
            call()
    assert readable(fs) == before


def test_a_tab_with_a_replaced_key_saves_nothing(fs, mine):
    """Another tab started over: this one's data key could never be had again."""
    session_store.delete_key_record(mine.client, ME)
    with pytest.raises(vault.Locked, match="another tab"):
        session_store.save_session(mine.client, "chat", ME, "c1", "t", TURNS)
    session_store.create_key_record(mine.client, ME,
                                    vault.wrap(vault.new_dek(), vault.new_user_key(), MINE))
    with pytest.raises(vault.Locked, match="another tab"):
        session_store.save_session(mine.client, "chat", ME, "c1", "t", TURNS)
    assert "aiui_chat_sessions" not in fs.docs


def test_my_key_neither_reads_nor_changes_somebody_elses(fs, mine):
    fs.seed_chat("chat", "theirs", OTHER, "t", [], "x", vault.new_dek())
    before = dict(doc_of(fs, "theirs"))
    assert session_store.load_session(mine.client, "chat", ME, "theirs") is None
    assert session_store.rename_session(mine.client, "chat", ME, "theirs", "x") is False
    with pytest.raises(vault.Locked):
        session_store.load_session(mine.client, "chat", OTHER, "theirs")
    assert doc_of(fs, "theirs") == before


def test_the_page_from_question_to_reopened_chat(fs, tab, path=CHAT, sid="chat"):
    """On the pages: the list and the reopened chat are readable, the store is
    not, and no other session's cache helps."""
    at = opened(path, ui_mode=True)
    key = setup(at)
    client, _ = session_store.get_client({})
    dek = vault.unwrap(record(fs), vault.parse(key), MINE)
    fs.seed_chat(sid, "c1", ME, "MARKER title", TURNS, "2026-12-01T00:00:00+00:00", dek)
    fs.seed_chat(sid, "bad", ME, "x", [], "2026-11-01T00:00:00+00:00", vault.new_dek())
    session_cache.invalidate()
    ran(at)
    bad = next(b for b in at.button if b.key == f"{sid}_open_bad")
    assert bad.label == "Cannot be read with this key" and bad.disabled
    click(at, "MARKER title")
    assert at.session_state[f"{sid}_messages"] == TURNS
    assert at.session_state[f"{sid}_session_id"] == "c1"
    assert "bad" in fs.docs[f"aiui_{sid}_sessions"]
    assert "MARKER" not in readable(fs)
    # the process-wide cache holds ciphertext only
    stored, _ = session_cache._stored_list(
        session_store.load_config(str(Path(path).parent)), sid, ME, 50)
    assert stored and "MARKER" not in repr(stored)


def test_a_sent_message_is_stored_encrypted(fs, tab, capfd):
    at = opened(CHAT)
    key = setup(at)
    at.chat_input[0].set_value("MARKER hello")
    ran(at)
    (sid, doc), = fs.docs["aiui_chat_sessions"].items()
    dek = vault.unwrap(record(fs), vault.parse(key), MINE)
    assert vault.unseal(dek, "chat", sid, MINE, doc["enc_title"], "title") == "MARKER hello"
    logged = "".join(capfd.readouterr())
    assert "MARKER" not in readable(fs) and "MARKER" not in logged and key not in logged


def test_the_account_page_reads_titles_and_leaves_unreadable_chats(fs, tab, bucket):
    at = opened(ACCOUNT)
    key = setup(at)
    dek = vault.unwrap(record(fs), vault.parse(key), MINE)
    for sid, k in (("good", dek), ("bad", vault.new_dek())):
        fs.seed_chat("chat", sid, ME, "MARKER t", TURNS, "2026-12-01T10:00:00+00:00", k)
    session_cache.invalidate()
    ran(at)
    texts = [t.value for t in at.text]
    assert {"MARKER t", "2", "Cannot be read with this key", "—"} <= set(texts)
    off = {b.key: b.disabled for b in at.button}
    assert off["account_open_chat_bad"] and off["account_rename_chat_bad"]
    assert not off["account_open_chat_good"] and not off["account_delete_chat_bad"]
    assert "administrator cannot read" in " ".join(m.value for m in at.markdown)
    click(at, "account_delete_chat_bad")                    # only when its owner says so
    assert list(fs.docs["aiui_chat_sessions"]) == ["good"]


def test_the_user_key_never_goes_to_the_gateway(fs, tab, monkeypatch):
    """Every byte this process sends while a key is made and a message answered."""
    import socket
    sent = []
    for name in ("send", "sendall"):
        real = getattr(socket.socket, name)
        monkeypatch.setattr(socket.socket, name, lambda self, data, *a, _real=real:
                            sent.append(bytes(data)) or _real(self, data, *a))
    at = opened(CHAT)
    key = setup(at)
    at.chat_input[0].set_value("hello")
    ran(at)
    wire = b"".join(sent)
    assert b"hello" in wire
    raw = vault.parse(key)
    dek = vault.unwrap(record(fs), raw, MINE)
    for secret in (key.encode(), key.replace("-", "").encode(), raw, raw.hex().encode(),
                   dek, dek.hex().encode()):
        assert secret not in wire


# --- K4: attachments ------------------------------------------------------------------------

CFG = {"gcs_bucket": "a-bucket"}


@pytest.fixture
def store_of(mine, bucket, monkeypatch):
    """`mine`, with a bucket reachable both ways, and nothing cached."""
    monkeypatch.setattr(attachments, "_bucket", lambda key: (bucket, None))
    monkeypatch.setattr(attachments, "st", SimpleNamespace(session_state={}))
    attachments._download.clear()
    yield SimpleNamespace(bucket=bucket, dek=mine.dek, client=mine.client,
                          cache=attachments.st.session_state)
    attachments._download.clear()


def picture(colour="red"):
    from PIL import Image
    out = io.BytesIO()
    Image.new("RGB", (8, 8), colour).save(out, "PNG")
    return SimpleNamespace(name="MARKER photo.png", read=out.getvalue)


def attach(sid="c1", user=ME, colour="red"):
    records, err = attachments.prepare([picture(colour)], CFG, user, sid)
    assert err is None
    return records[0]


def test_an_image_round_trips_and_only_ciphertext_is_in_the_bucket(store_of):
    r = attach()
    plain = r["image_bytes"]
    (path, stored), = store_of.bucket.data.items()
    assert path == r["gcs_path"] and path.startswith(attachments._owner_prefix(ME) + "c1/")
    assert b"PNG" not in stored and plain not in stored and store_of.dek not in stored
    assert r["sha"] not in path                 # the name does not identify the image
    saved = attachments.persistable([r])[0]
    store_of.cache.clear()                      # another session of the same user
    assert attachments.load_image(CFG, saved) == plain
    sent = attachments.openai_messages(CFG, [{"role": "user", "content": "?",
                                              "attachments": [saved]}])
    assert sent[0]["content"][1]["image_url"]["url"].split(",")[1] == \
        base64.b64encode(plain).decode()        # the model still gets the picture
    assert attachments.data_urls(CFG, [saved])[0].endswith(base64.b64encode(plain).decode())


def test_the_process_wide_cache_holds_ciphertext(store_of):
    r = attach()
    store_of.cache.clear()
    attachments.load_image(CFG, r)
    kept = attachments._download(attachments._bucket_key(CFG), r["gcs_path"])
    assert kept == store_of.bucket.data[r["gcs_path"]] and b"PNG" not in kept


def test_pasting_again_reuses_the_object_and_nonces_never_repeat(store_of):
    first = attach()
    assert attach()["gcs_path"] == first["gcs_path"] and len(store_of.bucket.files) == 1
    assert attach(sid="c2")["gcs_path"] != first["gcs_path"]
    nonces = {vault.seal_file(store_of.dek, "p", b"x")[1:13] for _ in range(300)}
    assert len(nonces) == 300


def test_a_file_is_tied_to_its_path_and_key(store_of):
    sealed = vault.seal_file(store_of.dek, "a/b", b"data")
    assert vault.unseal_file(store_of.dek, "a/b", sealed) == b"data"
    for args in ((vault.new_dek(), "a/b", sealed), (store_of.dek, "a/c", sealed),
                 (store_of.dek, "a/b", sealed[:-1]), (store_of.dek, "a/b", b""),
                 (store_of.dek, "a/b", b"\x02" + sealed[1:]), (store_of.dek, "a/b", b"\x89PNG")):
        with pytest.raises(vault.Unreadable):
            vault.unseal_file(*args)


def test_locked_uploads_and_shows_nothing(store_of):
    r = attach()
    store_of.cache.clear()
    vault.close()
    assert attachments.load_image(CFG, r) is None
    fresh = attach(sid="c9", colour="blue")
    assert "gcs_path" not in fresh and len(store_of.bucket.files) == 1


def test_an_older_image_still_opens_and_the_new_copy_is_encrypted(store_of):
    from_before = attachments.extract("p.png", picture().read())
    old = attachments._path(ME, "c1", from_before["sha"])
    store_of.bucket.put(old, from_before["image_bytes"])
    assert attachments.load_image(CFG, {"sha": "x", "gcs_path": old}) == \
        from_before["image_bytes"]
    assert attach()["gcs_path"] != old          # never taken for the encrypted one


def test_an_image_of_another_key_is_said_to_be_unreadable(store_of, monkeypatch):
    r = attachments.persistable([attach()])[0]
    store_of.cache.clear()
    store_of.bucket.data[r["gcs_path"]] = vault.seal_file(vault.new_dek(), r["gcs_path"], b"x")
    said = []
    attachments.st.caption = said.append
    attachments.render(CFG, [r])
    assert "cannot be read with this key" in said[0]
    assert attachments.images(CFG, [r]) == []


def test_deleting_and_exporting_an_encrypted_attachment(store_of, fs):
    import zipfile

    import export_chats
    r = attach()
    theirs = attachments._path(OTHER, "x", "a")
    store_of.bucket.put(theirs, b"theirs")
    session_store.save_session(store_of.client, "chat", ME, "c1", "T", [
        {"role": "user", "content": "look", "attachments": attachments.persistable([r])}])
    made = export_chats.build(CFG, store_of.client, ME)
    z = zipfile.ZipFile(io.BytesIO(made.parts[0].data))
    name, = [n for n in z.namelist() if "/attachments/" in n]
    assert name.endswith("/MARKER photo.png") and z.read(name) == r["image_bytes"]
    assert made.problems == []
    gone = attachments.delete_chat(CFG, store_of.client, "chat", ME, "c1")
    assert (gone.chat, gone.files, gone.untied, gone.errors) == (True, 1, 0, [])
    assert store_of.bucket.files == {theirs}


# --- K5: what was stored before ---------------------------------------------------------------

BEFORE = "2026-12-01T00:00:00+00:00"


def older(fs, bucket, user, tag):  # noqa: F811
    """Two chats and three images from before, one image's chat long gone."""
    named = attachments._path(user, f"{tag}1", "aaa")
    fs.seed("aiui_chat_sessions", f"{tag}1", app="chat", user=user, title="MARKER title",
            messages=[{"role": "user", "content": "MARKER text", "attachments": [
                {"name": "p.png", "kind": "image", "sha": "aaa", "gcs_path": named}]}],
            updated_at=BEFORE)
    fs.seed("aiui_search_ui_sessions", f"{tag}2", app="search_ui", user=user,
            title="MARKER search", messages=[], updated_at=BEFORE)
    for path in (named, attachments._path(user, f"{tag}1", "bbb"),
                 attachments._path(user, "gone", "ccc")):
        bucket.put(path, b"MARKER " + path.encode())
    return named


def toasts(at):
    return [t.value for t in at.toast]


def test_the_first_unlock_encrypts_what_is_older_and_says_so_once(fs, tab, bucket, monkeypatch,
                                                                  capfd):
    mine_path, _ = older(fs, bucket, ME, "m"), older(fs, bucket, OTHER, "o")
    theirs = {p: bucket.data[p] for p in bucket.files if p.startswith(
        attachments._older_prefix(OTHER))}
    their_docs = repr([fs.docs[c][d] for c, d in (("aiui_chat_sessions", "o1"),
                                                   ("aiui_search_ui_sessions", "o2"))])
    at = opened()
    assert "enc" not in fs.docs["aiui_chat_sessions"]["m1"]     # not without the key
    setup(at)
    assert toasts(at) == ["Your older chats are now encrypted: 2 chats and 3 images."]
    for coll, sid in (("aiui_chat_sessions", "m1"), ("aiui_search_ui_sessions", "m2")):
        doc = fs.docs[coll][sid]
        assert set(doc) == {"app", "owner", "updated_at", "count", "enc_title"}
        assert doc["updated_at"] == BEFORE and doc["count"] == len(messages_of(
            fs, sid, coll[5:-9]))
    assert "MARKER" not in repr([v for k, v in fs.docs.items() if "/m" in k])
    own = [p for p in bucket.files if p.startswith(attachments._owner_prefix(ME))]
    assert len(own) == 3 and all(p.endswith(".enc") and b"MARKER" not in bucket.data[p]
                                 for p in own)
    assert {p: bucket.data[p] for p in theirs} == theirs
    assert repr([fs.docs["aiui_chat_sessions"]["o1"],
                 fs.docs["aiui_search_ui_sessions"]["o2"]]) == their_docs
    assert fs.docs["users"][MINE]["files_moved_at"]
    out = "".join(capfd.readouterr())
    assert "MARKER" not in out and tab.stored not in out
    # said once, and the next unlock looks for nothing
    assert toasts(ran(at)) == []
    asked = len(bucket.asked)
    assert toasts(opened()) == [] and len(bucket.asked) == asked
    # and the chat's image, which it still names by its old path, opens
    dek = at.session_state[vault._OPEN_KEY]["dek"]
    monkeypatch.setattr(vault, "dek_for", lambda user=None: dek)
    monkeypatch.setattr(vault, "opened_for", lambda: ME)
    monkeypatch.setattr(attachments, "_bucket", lambda key: (bucket, None))
    monkeypatch.setattr(attachments, "st", SimpleNamespace(session_state={}))
    attachments._download.clear()
    assert attachments.load_image(CFG, {"sha": "aaa", "gcs_path": mine_path}) == \
        b"MARKER " + mine_path.encode()
    attachments._download.clear()


def test_encrypting_twice_changes_nothing_more(fs, store_of, monkeypatch):
    monkeypatch.setattr(attachments, "bucket_for", lambda cfg: (store_of.bucket, None))
    older(fs, store_of.bucket, ME, "m")
    assert session_store.update_older(store_of.client, ME) == (2, 0, 0, [])
    assert attachments.update_older(CFG, ME) == (3, 0, [])
    before = readable(fs), dict(store_of.bucket.data), set(store_of.bucket.files)
    assert session_store.update_older(store_of.client, ME) == (0, 0, 0, [])
    assert attachments.update_older(CFG, ME) == (0, 0, [])
    assert (readable(fs), store_of.bucket.data, store_of.bucket.files) == before


def test_an_image_whose_plaintext_stayed_is_finished_next_time(fs, store_of):
    named = older(fs, store_of.bucket, ME, "m")
    store_of.bucket.stuck = {named}         # neither read nor deleted
    done, _, errors = attachments.update_older(CFG, ME)
    assert done == 2 and len(errors) == 1 and named in store_of.bucket.files
    assert store_of.bucket.data[named].startswith(b"MARKER")    # never lost
    store_of.bucket.stuck = set()
    assert attachments.update_older(CFG, ME) == (1, 0, [])
    assert not [p for p in store_of.bucket.files if p.endswith(".png")]


def test_what_fails_is_said_and_tried_again_at_the_next_unlock(fs, tab, bucket):
    named = older(fs, bucket, ME, "m")
    bucket.stuck = {named}
    at = opened()
    key = setup(at)
    assert toasts(at)[0] == "Your older chats are now encrypted: 2 chats and 2 images."
    assert "1 of your older chats or images could not be updated" in toasts(at)[1]
    assert "files_moved_at" not in fs.docs["users"][MINE]
    assert "may not be encrypted yet" in " ".join(m.value for m in ran(
        at.switch_page("account/app_account.py")).markdown)
    bucket.stuck, tab.stored = set(), None
    at = unlock_with(opened(), key)
    assert toasts(at) == ["Your older chats are now encrypted: 0 chats and 1 image."]
    assert named not in bucket.files and fs.docs["users"][MINE]["files_moved_at"]


def test_without_a_bucket_the_images_are_not_taken_for_done(fs, tab, monkeypatch):
    monkeypatch.setattr(attachments, "bucket_for", lambda cfg: (None, ""))
    fs.seed("aiui_chat_sessions", "c1", app="chat", user=ME, title="t", messages=[],
            updated_at=BEFORE)
    at = opened()
    setup(at)
    assert toasts(at) == ["Your older chats are now encrypted: 1 chat and 0 images."]
    assert "files_moved_at" not in fs.docs["users"][MINE]


def test_an_export_after_the_migration_has_the_image_under_its_name(fs, store_of):
    import zipfile

    import export_chats
    named = older(fs, store_of.bucket, ME, "m")
    session_store.update_older(store_of.client, ME)
    attachments.update_older(CFG, ME)
    made = export_chats.build(CFG, store_of.client, ME)
    z = zipfile.ZipFile(io.BytesIO(made.parts[0].data))
    path, = [n for n in z.namelist() if n.endswith("/p.png")]
    assert z.read(path) == b"MARKER " + named.encode()
    assert not any("not in storage" in p for p in made.problems)


# --- K6: the key on the Account page --------------------------------------------------------------

@pytest.fixture
def own_page(fs, tab, bucket):
    """The Account page, unlocked, with an encrypted chat and an image of ME, and
    OTHER's things. `.key` is ME's key."""
    at = opened(ACCOUNT)
    key = setup(at)
    client, _ = session_store.get_client({})
    dek = at.session_state[vault._OPEN_KEY]["dek"]
    fs.seed_chat("chat", "c1", ME, "MARKER", TURNS, BEFORE, dek)
    fs.docs["users"][THEIRS] = {"encryption_key": {"version": 1}}
    older(fs, bucket, OTHER, "o")
    path = f"{attachments._owner_prefix(ME)}c1/x.enc"
    bucket.put(path, vault.seal_file(dek, path, b"image"))
    session_cache.invalidate()
    return SimpleNamespace(at=ran(at), key=key, client=client, dek=dek, path=path)


def change(page):
    """ "Change key", up to the new key on screen."""
    click(page.at, "account_change_key")
    return click(fill(page.at, "vault_current", page.key), "vault_change_go")


@pytest.mark.parametrize("typed", ["", "nonsense", vault.shown(b"0" * 16)])
def test_the_key_is_not_changed_without_the_current_one(own_page, fs, tab, monkeypatch, typed):
    waited = []
    monkeypatch.setattr(unlock, "WRONG_KEY_WAIT_S", 1.0)
    monkeypatch.setattr(unlock, "time", SimpleNamespace(sleep=waited.append))
    at, old = own_page.at, dict(record(fs))
    click(at, "account_change_key")
    field = next(t for t in at.text_input if t.key == "vault_current")
    assert field.proto.type == field.proto.PASSWORD and not at.code
    click(fill(at, "vault_current", typed), "vault_change_go")
    assert waited == [1.0] and "Your key was not changed" in at.error[0].value
    assert not at.code and unlock._CHANGING_KEY not in at.session_state
    assert record(fs) == old and tab.stored == own_page.key
    assert not typed or typed not in at.error[0].value
    # the right key goes on from here
    click(fill(at, "vault_current", own_page.key), "vault_change_go")
    assert at.code[0].value != own_page.key and own_page.key not in held(at)
    assert waited == [1.0]


def test_asking_for_the_current_key_can_be_cancelled(own_page, fs):
    old = dict(record(fs))
    click(own_page.at, "account_change_key")
    click(own_page.at, "vault_change_cancel")
    assert "account_change_key" in [b.key for b in own_page.at.button]
    assert record(fs) == old and not own_page.at.code


def test_the_section_says_the_state_and_locks(own_page, tab):
    at = own_page.at
    assert "Encryption key" in [s.value for s in at.subheader]
    assert any("encrypted and unlocked" in m.value and re.search(r"Your key was made <span title=.*>\w{3} \d+:\d\d</span>\.", m.value)
               for m in at.markdown)
    assert own_page.key not in held(at)
    click(at, "account_lock")
    assert titles(at) == LOCKED and tab.stored is None


def test_changing_the_key_keeps_the_data_and_ends_the_old_key(own_page, fs, tab, bucket, capfd):
    at, old = own_page.at, dict(record(fs))
    chats, objects = repr(fs.docs["aiui_chat_sessions"]), dict(bucket.data)
    change(own_page)
    new = at.code[0].value
    assert new != own_page.key and record(fs) == old            # not before it is saved
    click(fill(at, "vault_last_group", "AAAAAA"), "vault_saved")
    assert record(fs) == old and "not the last group" in at.error[0].value
    click(fill(at, "vault_last_group", new[-6:]), "vault_saved")
    assert "Your key was changed" in at.success[0].value and not at.code
    assert record(fs) != old and vault.unwrap(record(fs), vault.parse(new), MINE) == own_page.dek
    with pytest.raises(vault.WrongKey):
        vault.unwrap(record(fs), vault.parse(own_page.key), MINE)
    assert repr(fs.docs["aiui_chat_sessions"]) == chats and bucket.data == objects
    assert tab.stored == new and new not in held(ran(at))
    said = "".join(capfd.readouterr()) + readable(fs)
    assert new not in said and new.replace("-", "") not in said
    # this session still saves, and another one opens the chats with the new key only
    tab.stored = None
    other = unlock_with(opened(ACCOUNT), own_page.key)
    assert titles(other) == LOCKED
    unlock_with(other, new)
    assert "MARKER" in [t.value for t in other.text]


def test_a_cancelled_change_changes_nothing(own_page, fs):
    old = dict(record(fs))
    change(own_page)
    new = own_page.at.code[0].value
    click(own_page.at, "vault_change_cancel")
    assert record(fs) == old and not own_page.at.code and new not in held(own_page.at)


def test_a_key_changed_in_two_tabs_at_once_is_the_first_ones(own_page, fs, tab):
    at = change(own_page)
    group = at.code[0].value[-6:]
    theirs = vault.wrap(own_page.dek, vault.new_user_key(), MINE)
    assert session_store.replace_key_record(own_page.client, ME, record(fs), theirs)
    click(fill(at, "vault_last_group", group), "vault_saved")
    assert titles(at) == LOCKED and record(fs) == theirs
    assert "was not used" in at.error[0].value


def test_a_change_the_store_refuses_keeps_the_new_key_on_screen(own_page, fs, monkeypatch):
    at, real = change(own_page), session_store.replace_key_record
    new, old = at.code[0].value, dict(record(fs))

    def down(*a):
        raise RuntimeError("store is down")
    monkeypatch.setattr(session_store, "replace_key_record", down)
    click(fill(at, "vault_last_group", new[-6:]), "vault_saved")
    assert "keep both keys" in at.error[0].value and at.code[0].value == new
    assert record(fs) == old
    # it had arrived after all: confirming again is no conflict
    fs.docs["users"][MINE]["encryption_key"] = at.session_state[unlock._CHANGING_KEY]["record"]
    monkeypatch.setattr(session_store, "replace_key_record", real)
    click(fill(at, "vault_last_group", new[-6:]), "vault_saved")
    assert "Your key was changed" in at.success[0].value


@pytest.mark.parametrize("field, button, open_first", [
    ("account_typed", "account_delete_all", None),
    ("vault_typed", "vault_start_over_go", "vault_lost")])
def test_both_ways_of_deleting_all_delete_the_wrapped_key_first(own_page, fs, tab, bucket,
                                                                monkeypatch, field, button,
                                                                open_first):
    at, order = own_page.at, []
    theirs = repr(fs.docs["users"][THEIRS]), repr(fs.docs["aiui_chat_sessions"]["o1"])
    their_files = {p for p in bucket.files if p.startswith(attachments._older_prefix(OTHER))}
    for module, name in ((session_store, "delete_key_record"),
                         (session_store, "delete_all_sessions"), (attachments, "delete_all")):
        real = getattr(module, name)
        monkeypatch.setattr(module, name, lambda *a, _r=real, _n=name: order.append(_n) or _r(*a))
    if open_first:
        click(at, open_first)
        assert "[download all your chats](#your-chats)" in at.info[0].value
        assert "cannot be changed without the current one" in at.info[0].value
    click(fill(at, field, "delete"), button)
    assert not order and "c1" in fs.docs["aiui_chat_sessions"]
    click(fill(at, field, "DELETE"), button)
    assert order == ["delete_key_record", "delete_all_sessions", "delete_all"]
    assert titles(at) == ["Your encryption key"]
    assert "Deleted 1 chat and 1 attached file." in at.success[0].value
    assert "encryption_key" not in fs.docs["users"][MINE] and "c1" not in fs.docs[
        "aiui_chat_sessions"]
    assert (repr(fs.docs["users"][THEIRS]), repr(fs.docs["aiui_chat_sessions"]["o1"])) == theirs
    assert bucket.files == their_files
    assert "MARKER" not in held(at)
    assert setup(at) != own_page.key


def test_delete_all_stops_when_the_wrapped_key_cannot_be_deleted(own_page, fs, bucket,
                                                                 monkeypatch):
    def down(*a):
        raise RuntimeError("store is down")
    monkeypatch.setattr(session_store, "delete_key_record", down)
    before = readable(fs), set(bucket.files)
    click(fill(own_page.at, "account_typed", "DELETE"), "account_delete_all")
    assert "Nothing was deleted" in own_page.at.error[0].value
    assert (readable(fs), bucket.files) == before


def test_an_export_is_readable_while_the_store_is_not(own_page, fs):
    import zipfile
    at = click(own_page.at, "account_export_go")
    part, = at.session_state["account_export"]["export"].parts
    text = b"".join(zipfile.ZipFile(io.BytesIO(part.data)).read(n) for n in
                    zipfile.ZipFile(io.BytesIO(part.data)).namelist())
    assert b"MARKER" in text and "MARKER" not in repr(fs.docs["aiui_chat_sessions"]["c1"])
    click(at, "account_lock")
    assert "account_export" not in at.session_state
