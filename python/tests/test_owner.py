"""Whose data it is, without anybody's address in Firestore: the owner is an HMAC of
it under a key from Secret Manager (here a fake one), the app is closed without that
key, and what a user has in today's live form is moved at an unlock.

The live form: users/<address> with the data key wrapped for the address, and one
document a chat, {app, user: <address>, updated_at, enc}, or in plain text.

    .venv/bin/python -m pytest python/tests/test_owner.py -q
"""
import hashlib
import hmac
from types import SimpleNamespace

import pytest
from conftest import owned
from google.api_core.exceptions import PermissionDenied
from test_account import FakeBlob, FakeBucket
from test_access import LISTED, PAGES, gate  # noqa: F401
from test_encrypt import (ACCOUNT, BEFORE, CFG, CHAT, HUB, LOCKED, ME, MINE, OTHER, TURNS, bucket,  # noqa: F401
                          click, fill, fs, mine, opened, setup, store_of, tab, titles, toasts, unlock_with)
from test_messages import fail_commit

import attachments
import session_cache
import session_store
import unlock
import vault

CHATS, SEARCHES = "aiui_chat_sessions", "aiui_search_ui_sessions"
VALUE = "SECRETVALUE-0123456789abcdef"
real_open_owner_key = session_store.open_owner_key      # before any fixture


# --- the key ------------------------------------------------------------------------------

@pytest.fixture
def secrets(monkeypatch):
    """Secret Manager with one secret: `.value`, or an exception to raise."""
    made = SimpleNamespace(value=VALUE, asked=[])

    class Client:
        def access_secret_version(self, request):
            made.asked.append(request["name"])
            if isinstance(made.value, Exception):
                raise made.value
            return SimpleNamespace(payload=SimpleNamespace(data=made.value.encode()))

    def install():
        monkeypatch.setattr(session_store, "secretmanager",
                            SimpleNamespace(SecretManagerServiceClient=Client))
        monkeypatch.setattr(session_store, "open_owner_key", real_open_owner_key)
        monkeypatch.setattr(session_store, "_owner_key", None)
        monkeypatch.setattr(session_store, "_secret_cache", {})
        monkeypatch.setattr(session_store, "_cred_failures", {})
    made.install = install
    return made


@pytest.mark.parametrize("name", [None, "another-name"])
def test_the_owner_is_an_hmac_under_the_secret(fs, tab, secrets, monkeypatch, capfd, name):  # noqa: F811
    if name:
        monkeypatch.setenv("SECRET_OWNER_HMAC", name)
    secrets.value = VALUE + "\n"                # as a file often ends
    secrets.install()
    at = opened(CHAT)
    setup(at)
    at.chat_input[0].set_value("hello")
    at.run()
    owner = hmac.new(VALUE.encode(), ME.encode(), hashlib.sha256).hexdigest()
    assert session_store.owner_id(ME) == session_store.owner_id(f" {ME.title()} ") == owner
    assert set(secrets.asked) == {
        f"projects/test-proj/secrets/{name or 'aiui-owner-hmac'}/versions/latest"}
    assert len(secrets.asked) == 1              # once in the life of the process
    assert set(fs.docs["users"]) == {owner}
    (chat,), = [fs.docs[CHATS].values()]
    assert chat["owner"] == owner and ME not in repr(fs.docs)
    logged = "".join(capfd.readouterr())
    held = repr({k: at.session_state[k] for k in at.session_state._state.filtered_state})
    for text in (logged, held, repr(fs.docs)):
        assert VALUE not in text


@pytest.mark.parametrize("value", [PermissionDenied(f"no: {VALUE}"), "", "  \n", "SHORTVALUE"])
@pytest.mark.parametrize("path", PAGES)
def test_without_the_key_the_app_stays_closed(fs, tab, secrets, capfd, path, value):  # noqa: F811
    fs.seed("users", ME, email=ME)
    before = repr(fs.docs)
    secrets.value = value
    secrets.install()
    at = opened(path, ui_mode=True)
    said, = [e.value for e in at.error]
    assert said.startswith("The app is closed: the secret aiui-owner-hmac")
    assert [b.label for b in at.button] == ["Try again"]
    card = next(b for b in at.main.children.values()        # P9: the card and the logo, no title
                if getattr(b.proto, "id", "").endswith("aiui_gate"))
    assert "aiui-brand" in card.children[0].proto.body
    assert [e.value for e in card.get("error")] == [said] and len(card.get("button")) == 1
    assert not at.title
    assert not (at.chat_input or at.text_input or at.page_link or at.code or at.sidebar.button)
    assert repr(fs.docs) == before and not fs.written and not fs.queries
    text = repr(at.main) + "".join(capfd.readouterr())
    assert VALUE not in text and "SHORTVALUE" not in text
    with pytest.raises(RuntimeError):           # and nothing falls back to the address
        session_store.owner_id(ME)


def test_it_opens_once_the_key_can_be_read(fs, tab, secrets):  # noqa: F811
    secrets.value = "short"
    secrets.install()
    at = opened()
    assert at.error
    secrets.value = VALUE
    click(at, "Try again")
    assert not at.error and titles(at) == ["Your encryption key"]


def test_the_same_for_a_google_sign_in(gate, secrets):  # noqa: F811
    secrets.value = PermissionDenied("no")
    secrets.install()
    at = gate(LISTED)
    assert "The app is closed" in at.error[0].value and not at.code and not at.page_link
    assert "users" not in gate.fs.docs


def test_nobody_without_an_address_has_an_owner(fs):  # noqa: F811
    for user in ("unknown", "", None):
        with pytest.raises(ValueError):
            session_store.owner_id(user)


# --- from today's live form ------------------------------------------------------------------

def live(fs, bucket=None, user=ME):  # noqa: F811
    """Everything a user has today: (the user key as shown, the data key)."""
    key, dek = vault.new_user_key(), vault.new_dek()
    fs.seed("users", user, email=user, name="Name", picture="https://p/x", last_login=BEFORE,
            prefs={"web_access": False}, older_encrypted_at=BEFORE,
            encryption_key={**vault.wrap(dek, key, user, 3), "created_at": BEFORE})
    tag = "" if user == ME else "their_"
    for chats, app, sid, k in ((CHATS, "chat", "c1", dek), (SEARCHES, "search_ui", "s1", dek),
                               (CHATS, "chat", "bad", vault.new_dek())):
        fs.seed(chats, tag + sid, app=app, user=user, updated_at=BEFORE, enc=vault.seal(
            k, app, tag + sid, user, {"title": f"MARKER {sid}", "messages": TURNS}))
    fs.seed(CHATS, tag + "plain", app="chat", user=user, updated_at=BEFORE,
            title="MARKER plain", messages=TURNS[:1])
    if bucket:
        path = f"{attachments._older_prefix(user)}c1/x.enc"
        bucket.put(path, vault.seal_file(dek, path, b"image"))
    return vault.shown(key), dek


def files_of(bucket, user):  # noqa: F811
    return {n: bucket.data[n] for n in bucket.files if n.startswith(
        (attachments._owner_prefix(user), attachments._older_prefix(user)))}


def of(fs, user):  # noqa: F811
    """All documents that are this user's, in either form."""
    return {f"{c}/{k}": d for c, docs in fs.docs.items() for k, d in docs.items()
            if user in (k, d.get("user")) or owned(user) in (k, d.get("owner"))}


def steady(docs):
    return repr({k: {f: v for f, v in d.items() if f != "last_login"} for k, d in docs.items()})


def test_an_unlock_moves_everything_and_twice_is_safe(fs, tab, bucket):  # noqa: F811
    key, dek = live(fs, bucket)
    live(fs, bucket, OTHER)
    theirs = repr(of(fs, OTHER)), files_of(bucket, OTHER)
    lost = f"{attachments._older_prefix(ME)}gone/y.enc"         # of a key that was lost
    bucket.put(lost, vault.seal_file(vault.new_dek(), lost, b"old"))
    bucket.put(attachments._path(ME, "gone", "z"), b"PLAIN")
    unreadable = bucket.data[lost]
    old = dict(fs.docs["users"][ME]["encryption_key"])
    at = opened()
    assert titles(at) == LOCKED
    unlock_with(at, vault.shown(vault.new_user_key()))          # a wrong key moves nothing
    assert titles(at) == LOCKED and ME in fs.docs["users"] and MINE not in fs.docs["users"]
    unlock_with(at, key)
    assert toasts(at) == [
        "Your older chats are now encrypted: 1 chat and 1 image.",
        "Your chats now have room to grow: 2 chats with 4 messages moved to the new storage.",
        "Where your images are stored no longer says whose they are: 2 images moved."]
    profile = fs.docs["users"][MINE]
    assert ME not in fs.docs["users"] and profile["prefs"] == {"web_access": False}
    assert set(profile) == {"last_login", "prefs", "encryption_key", "messages_moved_at",
                            "files_moved_at"}
    new = profile["encryption_key"]
    assert (new["version"], new["created_at"]) == (3, BEFORE) and new["wrapped"] != old["wrapped"]
    assert vault.unwrap(new, vault.parse(key), MINE) == dek
    for chats, app, sid, messages in ((CHATS, "chat", "c1", TURNS), (CHATS, "chat", "plain", TURNS[:1]),
                                      (SEARCHES, "search_ui", "s1", TURNS)):
        doc = fs.docs[chats][sid]
        assert set(doc) == {"app", "owner", "updated_at", "count", "enc_title"}
        assert (doc["owner"], doc["updated_at"], doc["count"]) == (MINE, BEFORE, len(messages))
        for n, message in enumerate(messages):
            under = fs.docs[f"{chats}/{sid}/messages"][f"{n:06d}"]
            assert set(under) == {"owner", "enc"} and under["owner"] == MINE
            assert vault.unseal(dek, app, sid, MINE, under["enc"], n) == message
            with pytest.raises(vault.Unreadable):
                vault.unseal(dek, app, sid, ME, under["enc"], n)
    # one this key cannot read is kept as it is, and still listed
    assert set(fs.docs[CHATS]["bad"]) == {"app", "owner", "updated_at", "enc"}
    assert ME not in repr(fs.docs) and "MARKER" not in repr(of(fs, ME))
    folder = f"attachments/{MINE}/"
    files = files_of(bucket, ME)
    assert set(files) == {f"{folder}c1/x.enc", f"{folder}gone/y.enc",
                          f"{folder}gone/{vault.file_name(dek, 'z')}.enc"}
    assert files[f"{folder}gone/y.enc"] == unreadable           # nothing is lost
    assert {vault.unseal_file(dek, n, d) for n, d in files.items() if "/y." not in n} == {
        b"image", b"PLAIN"}
    assert (repr(of(fs, OTHER)), files_of(bucket, OTHER)) == theirs

    before, names = steady(of(fs, ME)), set(of(fs, ME))
    tab.stored = None
    at = unlock_with(opened(ACCOUNT), key)
    assert toasts(at) == [] and steady(of(fs, ME)) == before
    assert {"MARKER c1", "MARKER plain", "Cannot be read with this key"} <= {t.value for t in at.text}
    # and once more with everything looked for again
    del fs.docs["users"][MINE]["messages_moved_at"], fs.docs["users"][MINE]["files_moved_at"]
    client, _ = session_store.get_client({})
    assert session_store.move_profile(client, ME) is False
    tab.stored = None
    assert toasts(unlock_with(opened(), key)) == [] and set(of(fs, ME)) == names
    assert files_of(bucket, ME) == files


def test_a_tab_that_has_the_key_moves_it_too(fs, tab):  # noqa: F811
    key, _ = live(fs)
    tab.stored = key
    assert opened().page_link and ME not in repr(fs.docs)


def test_a_store_that_fails_leaves_the_profile_and_the_lock(fs, tab, monkeypatch):  # noqa: F811
    key, _ = live(fs)
    before = repr(fs.docs)
    client, _ = session_cache.fs_client(session_store.load_config(unlock._CHAT_DIR))
    repair = fail_commit(monkeypatch, client, 1)
    at = unlock_with(opened(), key)
    assert "could not be opened, try again: 503 store is down" in at.error[0].value
    assert titles(at) == LOCKED and repr(fs.docs) == before
    repair()
    unlock_with(at, key)
    assert at.page_link and ME not in repr(fs.docs)


def test_chats_whose_move_breaks_off_are_moved_next_time(fs, tab, monkeypatch):  # noqa: F811
    key, _ = live(fs)
    client, _ = session_cache.fs_client(session_store.load_config(unlock._CHAT_DIR))
    repair = fail_commit(monkeypatch, client, 3)        # the profile and one chat arrive
    at = unlock_with(opened(), key)
    assert "2 of your older chats or images could not be updated" in toasts(at)[-1]
    assert "messages_moved_at" not in fs.docs["users"][MINE]
    assert sum(d.get("user") == ME for c in (CHATS, SEARCHES) for d in fs.docs[c].values()) == 2
    repair()
    tab.stored = None
    unlock_with(opened(), key)
    assert ME not in repr(fs.docs) and fs.docs["users"][MINE]["messages_moved_at"]
    assert sum(len(d) for c, d in fs.docs.items() if c.endswith("/messages")) == 5


def test_two_tabs_moving_one_profile(fs, tab, monkeypatch):  # noqa: F811
    key, dek = live(fs)
    real, once = session_store.move_profile, []

    def slow(client, user, old=None, new=None):
        if old and not once:
            once.append(vault.wrap(dek, vault.parse(key), MINE))
            assert real(client, user, old, once[0])     # the other tab, just before
        return real(client, user, old, new)
    monkeypatch.setattr(session_store, "move_profile", slow)
    at = unlock_with(opened(), key)
    assert at.page_link and fs.docs["users"][MINE]["encryption_key"] == once[0]
    assert at.session_state[vault._OPEN_KEY]["record"] == once[0]


def test_two_tabs_moving_one_chat(fs, mine, monkeypatch):  # noqa: F811
    fs.seed(CHATS, "c1", app="chat", user=ME, updated_at=BEFORE, enc=vault.seal(
        mine.dek, "chat", "c1", ME, {"title": "t", "messages": TURNS}))
    real, once = vault.seal, []

    def seal(*args):
        if not once:
            once.append(1)
            assert session_store.update_older(mine.client, ME) == (0, 1, 2, [])
            session_store.save_session(mine.client, "chat", ME, "c1", "t", TURNS * 2)
        return real(*args)
    monkeypatch.setattr(vault, "seal", seal)
    assert session_store.update_older(mine.client, ME) == (0, 0, 0, [])
    assert session_store.load_session(mine.client, "chat", ME, "c1")["messages"] == TURNS * 2


def test_a_lost_key_before_the_move_deletes_the_live_form(fs, tab, bucket):  # noqa: F811
    live(fs, bucket)
    live(fs, bucket, OTHER)
    theirs = repr(of(fs, OTHER))
    at = click(opened(), "vault_lost")
    click(fill(at, "vault_typed", "DELETE"), "vault_start_over_go")
    assert "Deleted 4 chats and 1 attached file." in at.success[0].value
    assert ME not in repr(fs.docs) and list(of(fs, ME)) == [f"users/{MINE}"]
    assert fs.docs["users"][MINE] == {"last_login": BEFORE, "prefs": {"web_access": False}}
    assert repr(of(fs, OTHER)) == theirs and not files_of(bucket, ME)
    assert len(files_of(bucket, OTHER)) == 1


def test_a_sign_in_stores_neither_name_nor_picture(fs, monkeypatch):  # noqa: F811
    google = {"name": "Ann Example", "picture": "https://p/x", "email": ME}
    monkeypatch.setattr(session_store, "st", SimpleNamespace(
        user=google, session_state=type("S", (dict,), {"__setattr__": dict.__setitem__})()))
    client, _ = session_store.get_client({})
    session_store.record_login(client, ME)
    assert set(fs.docs["users"][MINE]) == {"last_login"}


def test_a_profile_that_has_moved_before_loses_them_too(fs, tab, bucket):  # noqa: F811
    fs.seed("users", MINE, name="Name", picture="https://p/x", messages_moved_at=BEFORE,
            older_encrypted_at=BEFORE)
    setup(opened())
    assert set(fs.docs["users"][MINE]) == {"encryption_key", "messages_moved_at", "files_moved_at"}


# --- the images ------------------------------------------------------------------------------

@pytest.fixture
def one_image(store_of):  # noqa: F811
    """An encrypted image in the older folder, and the record a chat has of it."""
    name = vault.file_name(store_of.dek, "aaa")
    old, new = (f"{prefix(ME)}c1/{name}.enc" for prefix in (
        attachments._older_prefix, attachments._owner_prefix))
    store_of.bucket.put(old, vault.seal_file(store_of.dek, old, b"image"))
    store_of.old, store_of.new = old, new
    return store_of


def image(store_of, path):  # noqa: F811
    store_of.cache.clear()
    attachments._download.clear()
    return attachments.load_image(CFG, {"sha": "aaa", "gcs_path": path})


def test_a_chat_finds_its_image_before_and_after_the_move(one_image):
    paths = attachments._path(ME, "c1", "aaa"), one_image.old       # as chats name it
    assert [image(one_image, p) for p in paths] == [b"image"] * 2
    assert attachments.update_older(CFG, ME) == (0, 1, [])
    assert one_image.bucket.files == {one_image.new}
    assert [image(one_image, p) for p in (*paths, one_image.new)] == [b"image"] * 3
    with pytest.raises(vault.Unreadable):       # tied to where it is now
        vault.unseal_file(one_image.dek, one_image.old, one_image.bucket.data[one_image.new])


def test_a_move_that_could_not_delete_is_finished_next_time(one_image, fs):  # noqa: F811
    bucket, old, new = one_image.bucket, one_image.old, one_image.new   # noqa: F811
    bucket.put(new, vault.seal_file(one_image.dek, new, b"image"))      # broken off here
    stored = bucket.data[new]
    found, _ = attachments.own_files(CFG, ME)
    assert [b.name for b in found["c1"]] == [new]       # exported once
    assert attachments.update_older(CFG, ME) == (0, 1, [])
    assert bucket.files == {new} and bucket.data[new] == stored
    assert attachments.update_older(CFG, ME) == (0, 0, [])


def test_a_bucket_that_fails_leaves_the_image_where_it_was(one_image, monkeypatch):
    def fail(*_a, **_k):
        raise RuntimeError("bucket is down")
    with monkeypatch.context() as m:
        m.setattr(FakeBlob, "upload_from_string", fail)
        assert attachments.update_older(CFG, ME) == (0, 0, ["bucket is down"])
    assert one_image.bucket.files == {one_image.old} and image(one_image, one_image.old) == b"image"
    with monkeypatch.context() as m:
        m.setattr(FakeBucket, "list_blobs", fail)
        assert attachments.update_older(CFG, ME) == (0, 0, ["bucket is down"])


def test_two_tabs_moving_one_image(one_image, monkeypatch):
    real, once = FakeBlob.download_as_bytes, []

    def slow(blob):
        if not once:
            once.append(1)
            assert attachments.update_older(CFG, ME) == (0, 1, [])
        return real(blob) if blob.name in one_image.bucket.files else fail()

    def fail():
        raise RuntimeError("404")
    monkeypatch.setattr(FakeBlob, "download_as_bytes", slow)
    assert attachments.update_older(CFG, ME) == (0, 0, [])
    assert one_image.bucket.files == {one_image.new}


@pytest.mark.parametrize("moved", [False, True])
def test_deleting_a_chat_takes_its_image_from_either_folder(one_image, fs, moved):  # noqa: F811
    theirs = f"{attachments._older_prefix(OTHER)}c1/a.enc"
    one_image.bucket.put(theirs, b"x")
    if moved:
        attachments.update_older(CFG, ME)
    session_store.save_session(one_image.client, "chat", ME, "c1", "T", [
        {"role": "user", "content": "x", "attachments": [
            {"name": "p.png", "sha": "aaa", "gcs_path": one_image.old}]}])
    gone = attachments.delete_chat(CFG, one_image.client, "chat", ME, "c1")
    assert (gone.chat, gone.files, gone.untied, gone.errors) == (True, 1, 0, [])
    assert one_image.bucket.files == {theirs}
