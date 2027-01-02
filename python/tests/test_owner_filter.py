"""Nobody's Firestore data is asked for or written but the signed-in person's.

One person's whole time with the app, page by page, with somebody else's data beside
theirs, while firestore_audit.py judges every read, query and write. Firestore's own
rules do not apply to the app's credentials, so nothing else would notice.

    .venv/bin/python -m pytest python/tests/test_owner_filter.py -q
"""
import inspect
import io
import json
import re
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image
from conftest import owned
from firestore_audit import Audit, names, older_folder
from test_access import OWNER, gate  # noqa: F401
from test_account import FakeBucket
from test_encrypt import (ACCOUNT, BEFORE, CHAT, TURNS, Tab, click, fill, ran, setup,
                          unlock_with)
from test_session_cache import Backend

import access
import agent_format
import agents_store
import attachments
import llm_backend
import session_cache
import session_store
import tab_key
import unlock
import vault

AGENTS = str(Path(access.__file__).parent / "agents" / "app_agents.py")
AGENT_KEYS = agent_format.Keys("a fake agent key, for tests")
BRIEF = {"what": "x", "target": 5, "city": "Laval", "km": 5, "sources": ["web"]}
ANN, VICTIM = "ann@example.org", "victim@example.org"
OF_VICTIM = {"v_chat", "w_chat"}


@pytest.fixture
def world(gate, monkeypatch):  # noqa: F811
    """`world(email, path)` opens a page signed in as that person, in a new tab."""
    engine = ThreadingHTTPServer(("127.0.0.1", 0), Backend)
    threading.Thread(target=engine.serve_forever, args=(0.02,), daemon=True).start()
    monkeypatch.setenv("LLM_BACKENDS", json.dumps([
        {"label": "mock", "url": f"http://127.0.0.1:{engine.server_address[1]}/v1"}]))
    llm_backend.invalidate_all()
    bucket = FakeBucket()
    monkeypatch.setenv("GCS_BUCKET", "a-bucket")
    monkeypatch.setattr(attachments, "_bucket", lambda key: (bucket, None))
    attachments._download.clear()
    monkeypatch.setattr(unlock, "WRONG_KEY_WAIT_S", 0)
    audit = Audit(gate.fs, bucket)
    for folder in (older_folder(VICTIM), f"attachments/{owned(VICTIM)}/"):
        bucket.put(f"{folder}v_chat/a.enc", b"victim")

    def open_(email, path=CHAT, **state):
        monkeypatch.setattr(tab_key, "mount", Tab().mount)
        audit.user = email
        return gate(email, path, **state)
    open_.fs, open_.audit, open_.bucket = gate.fs, audit, bucket
    for app in session_store.APPS:              # the same ids nowhere, the same app's list
        chats = f"aiui_{app}_sessions"
        gate.fs.seed_chat(app, f"v_{app}", VICTIM, "victim", TURNS, BEFORE)
        gate.fs.seed(chats, f"w_{app}", app=app, user=VICTIM, updated_at=BEFORE, title="victim",
                     messages=TURNS)                    # and as it is stored today
    gate.fs.seed("users", owned(VICTIM), encryption_key={"version": 1})
    gate.fs.seed("users", VICTIM, email=VICTIM, encryption_key={"version": 1})
    gate.fs.seed("access", VICTIM, email=VICTIM, status="approved", name="V", reason="r")
    gate.fs.seed("aiui_agents", "e" * 32, owner=owned(VICTIM), status="active", brief={})
    gate.fs.seed(f"aiui_agents/{'e' * 32}/results", "r", owner=owned(VICTIM), unread=True)
    monkeypatch.setattr(agents_store, "keys", lambda cfg: AGENT_KEYS)
    open_.client = session_cache.fs_client(session_store.load_config(str(unlock._CHAT_DIR)))[0]
    yield open_
    attachments._download.clear()
    engine.shutdown()
    engine.server_close()


def of_victim(fs):
    return repr({(c, k): d for c, docs in fs.docs.items() for k, d in docs.items()
                 if {VICTIM, owned(VICTIM)} & {d.get("user"), d.get("owner"), k}})


def files_of(world, user):
    return {n: world.bucket.data[n] for n in world.bucket.files
            if n.startswith((older_folder(user), f"attachments/{owned(user)}/"))}


def png(colour):
    out = io.BytesIO()
    Image.new("RGB", (4, 4), colour).save(out, "PNG")
    return out.getvalue()


def older(world, sid, app="chat", dek=None, user=ANN, messages=TURNS):
    body = {"title": f"Older {sid}", "messages": messages}
    world.fs.seed(f"aiui_{app}_sessions", sid, app=app, user=user, updated_at=BEFORE,
                  **({"enc": vault.seal(dek, app, sid, user, body)} if dek else body))


def say(at, text):
    at.chat_input[0].set_value(text)
    return ran(at)


def attach(world, dek, sid):
    """What the chat page does with a pasted image; AppTest cannot paste one."""
    cfg = session_store.load_config(str(unlock._CHAT_DIR))
    vault.open_with(ANN, dek, {})
    try:
        records, problem = attachments.prepare(
            [SimpleNamespace(name="new.png", read=lambda: png("green"))], cfg, ANN, sid)
        assert problem is None and records[0]["gcs_path"] in files_of(world, ANN)
    finally:
        vault.close()
        attachments.st.session_state.pop(attachments.BLOB_KEY, None)


def journey(world):
    """Ann, who has data from before, asks for access, is let in, and uses
    everything there is."""
    docs = world.fs.docs
    user_key, dek = vault.new_user_key(), vault.new_dek()
    world.fs.seed("users", ANN, email=ANN, name="Ann", picture="https://p/ann",
                  older_encrypted_at=BEFORE, encryption_key=vault.wrap(dek, user_key, ANN))
    older(world, "plain")
    # an image that is encrypted by now, which its chat names as it was before that
    named = f"{older_folder(ANN)}one/aaa.png"
    looked = [{**TURNS[0], "attachments": [
        {"name": "p.png", "kind": "image", "sha": "aaa", "size": 9, "gcs_path": named}]}, TURNS[1]]
    older(world, "one", dek=dek, messages=looked)
    sealed = f"{older_folder(ANN)}one/{vault.file_name(dek, 'aaa')}.enc"
    world.bucket.put(sealed, vault.seal_file(dek, sealed, png("red")))
    world.bucket.put(f"{older_folder(ANN)}gone/bbb.png", png("blue"))
    key = vault.shown(user_key)
    at = world(ANN)
    fill(fill(at, "access_name", "Ann"), "access_reason", "to try it")
    click(at, "access_send")
    assert docs["access"][ANN]["status"] == "pending"

    older(world, "s1", "search_ui", user=OWNER)
    at = world(OWNER)
    owners_key = setup(at)
    at.session_state["ui_mode"] = True
    click(ran(at), f"access_approved_{ANN}")
    assert docs["access"][ANN]["status"] == "approved"
    access.invalidate()

    at = unlock_with(world(ANN), key)           # and what is older is brought up to date
    assert docs["aiui_chat_sessions"]["plain"]["count"] == 2 and ANN not in docs["users"]
    moved = f"attachments/{owned(ANN)}/one/{vault.file_name(dek, 'aaa')}.enc"
    assert len(files_of(world, ANN)) == 2 and moved in files_of(world, ANN)
    say(say(at, "hello"), "and again")
    sid = at.session_state["chat_session_id"]
    assert docs["aiui_chat_sessions"][sid]["count"] == 4
    fill(click(at, "chat_rename_btn"), "chat_rename_input", "My name")
    click(at, "chat_rename_save")
    click(at, f"chat_pin_{sid}")
    assert set(docs["aiui_chat_sessions"][sid]) == {
        "app", "owner", "updated_at", "count", "enc_title", "pinned_at"}
    click(at, f"chat_pin_{sid}")
    assert "pinned_at" not in docs["aiui_chat_sessions"][sid]
    session_store.save_web_access(world.client, ANN, False)
    session_store.st.session_state.pop(session_store._pref_cache_key(ANN))
    assert session_store.load_web_access(world.client, ANN) is False

    at = unlock_with(world(ANN), key)           # in a new tab
    click(at, "chat_open_one")
    assert at.session_state["chat_messages"] == looked
    assert at.session_state[attachments.BLOB_KEY] == {"aaa": png("red")}    # and is shown
    attach(world, dek, "one")
    click(at, f"chat_del_{sid}")
    click(at, f"chat_del_yes_{sid}")
    assert sid not in docs["aiui_chat_sessions"]

    # the owner is one more person with chats of their own
    at = unlock_with(world(OWNER, ACCOUNT, ui_mode=True), owners_key)
    click(at, "account_open_search_ui_s1")
    assert TURNS[0]["content"] in [m.value for m in at.markdown]

    at = unlock_with(world(ANN, ACCOUNT), key)
    click(at, "account_change_key")
    key = setup(click(fill(at, "vault_current", key), "vault_change_go"))
    fill(click(at, "account_rename_chat_one"), "account_title_chat_one", "Renamed")
    click(at, "account_save_chat_one")
    click(at, "account_pin_chat_one")
    assert docs["aiui_chat_sessions"]["one"]["pinned_at"]
    click(at, "account_export_go")
    made = at.session_state["account_export"]["export"]
    assert made.files == 2 and not any("not in storage" in p for p in made.problems)
    next(c for c in at.checkbox if c.key == "account_select_chat_one").check()
    click(click(ran(at), "account_delete_selected"), "account_confirm_yes")
    assert list(k for k in docs["aiui_chat_sessions"] if k not in OF_VICTIM) == ["plain"]
    # somebody else's chat, by its id: a resume link, a made-up request
    for call in (session_store.load_session, session_store.delete_session,
                 session_store.pin_session):
        assert not call(world.client, "chat", ANN, "gone")

    agents_store.unlocked(world.client, ANN, b"\5" * 32)        # as the browser says it
    one = agents_store.create(world.client, ANN, AGENT_KEYS, BRIEF, "Mine")
    two = agents_store.create(world.client, ANN, AGENT_KEYS, BRIEF, "Mine")
    for agent in (one, two):            # the runner's work, which is not the app's
        world.fs.seed(f"aiui_agents/{agent}/results", "r1", owner=owned(ANN), unread=True, sealed=b"s",
                      created_at=BEFORE)
        world.fs.seed(f"aiui_agents/{agent}/results", "1" * 32, owner=owned(ANN), unread=False, sealed=b"s", created_at=BEFORE, run_at=BEFORE)
    docs["aiui_agents"][one].update(last_run_at=BEFORE, last_run_kept=2)
    docs["aiui_agents"][two].update(run_id="r2", run_started_at=BEFORE)         # and one that it is at
    world.fs.seed(f"aiui_agents/{two}/runs", "r2", owner=owned(ANN), created_at=BEFORE, started_at=BEFORE, progress={"step": "plan"})
    assert agents_store.runner(world.client) == {"started": None, "busy": False, **agents_store.RUN_NOW}
    assert agents_store.run_of(world.client, ANN, two)["progress"] == {"step": "plan"}
    agents_store.forget_unread()
    assert agents_store.unread(world.client, ANN) == 2
    page = unlock_with(world(ANN, AGENTS), key)
    click(page, f"agents_results_{one}")
    agents_store.mark_read(world.client, ANN, one, ["r1"])
    move = {"hide": True, "results": {"1" * 32: "eA=="}, "prints": ["2" * 64], "price": 5}
    agents_store.hide(world.client, ANN, one, move)
    assert [a["kept"] for a in agents_store.overview(world.client, ANN, AGENT_KEYS) if a["id"] == one] == [1]
    agents_store.hide(world.client, ANN, one, {**move, "hide": False})
    agents_store.edit(world.client, ANN, AGENT_KEYS, one, BRIEF, "Mine")
    click(page, f"agents_pause_{one}")
    click(click(page, f"agents_delete_{one}"), f"agents_sure_{one}")
    for call in (agents_store.results, agents_store.pause, agents_store.delete, agents_store.request_run,
                 agents_store.run_of, lambda *who: agents_store.hide(*who, {"hide": True, "results": {"r": ""}, "prints": []})):
        with pytest.raises(agents_store.NotFound):
            call(world.client, ANN, "e" * 32)       # refused after reading whose it is
    assert world.audit.problems == [
        f"get aiui_agents/{'e' * 32} as {ANN}: somebody else's"] * 6
    del world.audit.problems[:]
    assert set(docs["aiui_agents"]) == {two, "e" * 32}
    at = unlock_with(world(ANN, ACCOUNT), key)
    click(fill(at, "account_typed", "DELETE"), "account_delete_all")
    assert set(docs["aiui_agents"]) == {"e" * 32}
    assert set(docs["aiui_chat_sessions"]) == OF_VICTIM and not files_of(world, ANN)

    at = world(ANN)                             # that took the key too
    setup(at)
    say(at, "one more")
    at = click(world(ANN), "vault_lost")
    click(fill(at, "vault_typed", "DELETE"), "vault_start_over_go")
    assert "encryption_key" not in docs["users"][owned(ANN)]

    at = unlock_with(world(OWNER, ui_mode=True), owners_key)    # and is shown out again
    click(click(at, f"access_revoked_{ANN}"), f"access_yes_revoked_{ANN}")
    assert docs["access"][ANN]["status"] == "revoked"


def test_a_whole_journey_touches_nobody_elses_data(world):
    before = of_victim(world.fs), files_of(world, VICTIM)
    written = []
    judge = world.bucket.watch
    world.bucket.watch = lambda op, name: (op == "write" and written.append(name)) or judge(op, name)
    journey(world)
    assert world.audit.problems == []
    assert (of_victim(world.fs), files_of(world, VICTIM)) == before
    # that it was a whole one: every kind of call, from every place in the app
    assert {(op, kind) for kind in ("chats", "messages", "aiui_agents", "under an agent")
            for op in ("query", "write", "delete")} | {
        ("get", "chats"), ("get", "aiui_agents"), ("get", "under an agent"), ("get", "aiui_runner"), ("get", "users"), ("write", "users"), ("delete", "users"), ("get", "access"),
        ("write", "access"), ("query", "access"), ("get", "token_ratios"), *(
            (op, "files") for op in ("list", "exists", "read", "write", "delete"))} == \
        world.audit.seen
    assert world.audit.unvisited() == []
    # no address is left of those who were here, but in the requests for access
    # not even as a plain hash; and no object was ever stored under one
    left = repr({c: d for c, d in world.fs.docs.items() if c != "access"})
    assert len(written) == 3
    for person in (ANN, OWNER):
        assert not names(person, left + repr(written))
        assert set(world.fs.docs["users"][owned(person)]) <= {
            "last_login", "prefs", "encryption_key", "messages_moved_at", "files_moved_at"}


# --- that it would notice ------------------------------------------------------------------

def without_the_owner(monkeypatch, name):
    """The app's own function, with its filter on the owner taken out."""
    source = inspect.getsource(getattr(session_store, name))
    broken, n = re.subn(r'\s*\.where\(filter=firestore\.FieldFilter\('
                        r'("owner", "==", owner_id\(user\)|field, "==", value)\)\)', "", source)
    assert n == 1, source
    made = {}
    exec(broken, session_store.__dict__, made)      # noqa: S102  sees the module's names
    monkeypatch.setattr(session_store, name, made[name])


def test_counting_the_pins_without_the_filter_is_caught(world, monkeypatch):
    world.fs.seed("access", ANN, email=ANN, status="approved")
    world.fs.seed_chat("chat", "c1", ANN, "t", TURNS, BEFORE)
    world.audit.user = ANN
    assert session_store.pin_session(world.client, "chat", ANN, "c1", False)
    assert session_store.pin_session(world.client, "chat", ANN, "c1")
    assert world.audit.problems == [] and ("write", "chats") in world.audit.seen
    without_the_owner(monkeypatch, "_owned")
    world.fs.docs["aiui_chat_sessions"]["c1"].pop("pinned_at")
    session_store.pin_session(world.client, "chat", ANN, "c1")
    assert f"query aiui_chat_sessions/* as {ANN}: not filtered on the owner" in \
        world.audit.problems


@pytest.mark.parametrize("name, collections", [
    ("list_sessions", ["aiui_chat_sessions"]),
    ("_owned", ["aiui_chat_sessions", "aiui_chat_sessions/plain/messages"])])
def test_a_query_without_the_filter_is_caught(world, monkeypatch, name, collections):
    """On the pages, and also where the app sorts out the others' documents itself."""
    world.fs.seed("access", ANN, email=ANN, status="approved")
    without_the_owner(monkeypatch, name)
    older(world, "plain")
    at = world(ANN)
    setup(at)
    if name == "_owned":
        click(at, "chat_open_plain")
    for collection in collections:
        assert f"query {collection}/* as {ANN}: not filtered on the owner" in world.audit.problems


def in_the_bucket(world):
    """Calls that must not be: somebody else's files, everybody's, a path that tells."""
    blob, listed = world.bucket.blob, world.bucket.list_blobs
    theirs = f"attachments/{owned(VICTIM)}/v_chat/a.enc"
    return [listed, lambda: listed(prefix="attachments/"),
            lambda: listed(prefix=older_folder(VICTIM)), blob(theirs).exists,
            blob(theirs).download_as_bytes, blob(theirs).delete,
            *(lambda n=n: blob(n).upload_from_string(b"x") for n in (
                theirs, f"{older_folder(ANN)}c/a.enc", f"attachments/{ANN}/c/a.enc",
                f"attachments/{owned(ANN)}/{ANN.upper()}/a.enc", "elsewhere/a.enc"))]


def test_an_image_stored_under_the_plain_hash_is_caught(world, monkeypatch):
    monkeypatch.setattr(attachments, "_owner_prefix", attachments._older_prefix)
    world.audit.user, dek = ANN, vault.new_dek()
    attach(world, dek, "c1")
    assert any(p.startswith(f"write {older_folder(ANN)}c1/") for p in world.audit.problems)


def test_every_other_way_to_somebody_elses_data_is_caught(world):
    db, audit = world.client, world.audit
    only, me = session_store.firestore.FieldFilter, owned(ANN)
    chats, users, asked = (db.collection(c) for c in ("aiui_chat_sessions", "users", "access"))
    theirs, before = chats.document("v_chat"), chats.document("w_chat")
    batch = db.batch()
    batch.set(theirs.collection("messages").document("000001"), {"owner": me})
    about_access = [asked.stream, asked.document(VICTIM).get,
                    lambda: asked.document(ANN).set({"status": "approved"})]
    wrong = [chats.stream,
             *(lambda f=f: db.collection("aiui_chat_sessions").where(filter=only(*f)).stream()
               for f in (("app", "==", "chat"), ("owner", "==", owned(VICTIM)),
                         ("user", "==", VICTIM), ("owner", "!=", me), ("owner", "==", ANN))),
             theirs.collection("messages").stream,
             theirs.collection("messages").where(filter=only("user", "==", ANN)).stream,
             theirs.get, before.get, lambda: theirs.update({"count": 0}), batch.commit,
             lambda: theirs.update({"pinned_at": BEFORE}),
             lambda: before.update({"owner": me}),
             lambda: chats.document("n1").set({"owner": owned(VICTIM)}),
             lambda: chats.document("n2").set({"app": "chat"}),
             lambda: chats.document("n3").set({"user": ANN}),
             lambda: chats.document("n4").set({"owner": me, "user": ANN}),
             users.stream, users.document(VICTIM).get, users.document(owned(VICTIM)).get,
             lambda: users.document(me).set({"note": f"<{ANN.upper()}>"}),
             lambda: users.document(me).set({"note": older_folder(ANN)}),
             lambda: users.document(me).set({"name": "Ann"}),
             lambda: users.document(me).set({"picture": "https://p/ann"}),
             *in_the_bucket(world),
             lambda: users.document(ANN).set({"prefs": {}}),
             *about_access, db.collection("something_new").document(ANN).get, theirs.delete]
    # an owner of the app who is not in admin mode is like anybody
    for who, calls in ((ANN, wrong), (OWNER, about_access)):
        audit.user = who
        for n, call in enumerate(calls):
            del audit.problems[:]
            call()
            assert len(audit.problems) == 1, (who, n, audit.problems)
    audit.user = None
    del audit.problems[:]
    db.collection("aiui_chat_sessions").where(filter=only("owner", "==", me)).stream()
    assert "nobody is signed in" in audit.problems[0]
