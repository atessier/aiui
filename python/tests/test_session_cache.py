"""The Sessions area's loading (polish item 3): what it costs, and what it
says while it costs it.

A plain rerun used to build a Firestore client and re-query the user's session
list every time, so the sidebar sat blank while Firestore answered. Here the
client is one per process (`st.cache_resource`), the list is cached for
`session_cache.SESSION_TTL_S` and dropped when a session is saved or deleted,
and every step that does run is timed in ms.

The Firestore is a fake that counts: `built` (clients constructed), `queries`
(round trips of `.stream()`), and the documents it hands back. No test here
reaches a project, a credential chain or ~/.config.

    .venv/bin/python -m pytest python/tests/test_session_cache.py -q
"""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import TEST_DEK, TEST_OWNER_KEY, name_backend, owned
from google.api_core.exceptions import (AlreadyExists, FailedPrecondition, InvalidArgument,
                                        NotFound)

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import llm_backend          # noqa: E402
import session_cache        # noqa: E402
import session_store        # noqa: E402
import vault                # noqa: E402

CHAT_APP = str(Path(__file__).resolve().parent.parent / "chat" / "app_chat.py")
CFG = {"gcp_project": "test-proj"}


# --- the counting fake -----------------------------------------------------------

class FakeFirestoreModule:
    """`google.cloud.firestore`, as far as the Sessions area goes: one
    collection of documents, FieldFilter, and counters for the two things the
    cache claims to save — clients built and queries made."""

    def __init__(self, docs=None):
        self.built = 0
        self.queries = 0
        self.read = 0           # documents that queries gave: what Firestore bills
        self.indexes = index_file()
        self.commits = 0
        self.written = []       # (collection, id) of every document written
        self.watch = None       # firestore_audit.Audit: is told of every call
        self.docs = docs or {}
        self.times = {}         # (collection, id) -> how often written: update_time
        self.DELETE_FIELD = object()
        outer = self

        class Client:
            def __init__(self, **kwargs):
                outer.built += 1
                self.kwargs = kwargs

            def collection(self, name):
                outer.tell("call", name)
                return Collection(outer, name)

            def write_option(self, last_update_time):
                return last_update_time

            def batch(self):
                return Batch(outer)

            def get_all(self, references):
                return [ref.get() for ref in references]

        class Batch:
            """All or nothing, with Firestore's limits for one commit."""

            def __init__(self, store):
                self.store, self.ops = store, []

            def _add(self, name, ref, *args, **kwargs):
                self.ops.append((name, ref, args, kwargs))

            def set(self, ref, data):
                self._add("set", ref, data)

            def create(self, ref, data):
                self._add("create", ref, data)

            def update(self, ref, fields, option=None):
                self._add("update", ref, fields, option=option)

            def delete(self, ref, option=None):
                self._add("delete", ref, option=option)

            def commit(self):
                self.store.commits += 1
                if len(self.ops) > 500 or sum(_bytes(a) for _, _, a, _ in self.ops) > 10 << 20:
                    raise InvalidArgument("the commit is too large")
                before = ({k: dict(v) for k, v in self.store.docs.items()},
                          dict(self.store.times))
                try:
                    for name, ref, args, kwargs in self.ops:
                        getattr(ref, name)(*args, **kwargs)
                except Exception:
                    docs, self.store.times = before
                    self.store.docs.clear()
                    self.store.docs.update(docs)
                    raise

        class Collection:
            def __init__(self, store, name, filters=(), order=None, most=None,
                         skip=0):
                self.store, self.name = store, name
                self.filters, self.order, self.most = list(filters), order, most
                self.skip = skip

            def _but(self, **more):         # a query does not change: this is another
                return Collection(**{**vars(self), **more})

            def where(self, filter=None, **kwargs):
                return self._but(filters=[*self.filters, filter])

            def order_by(self, field, direction="ASCENDING"):
                return self._but(order=(field, direction))

            def limit(self, n):
                return self._but(most=n)

            def offset(self, n):
                return self._but(skip=n)

            def _needs_index(self):
                """As Firestore: an owner and an order need a composite index, which
                is there if the repo's index file has it."""
                if self.order and self.filters:
                    fields = [f.field for f in self.filters if f.op == "=="]
                    want = [(f, "ASCENDING") for f in fields] + [self.order]
                    if (self.name, want) not in self.store.indexes:
                        raise FailedPrecondition("The query requires an index. You can create "
                                                 "it here: https://console…")

            def count(self, alias=None):
                found = self.stream()
                return SimpleNamespace(get=lambda: [[SimpleNamespace(alias=alias, value=len(found))]])

            def stream(self):
                self._needs_index()
                self.store.queries += 1
                self.store.tell("query", self.name, filters=self.filters)
                found = [(did, data) for did, data in
                         list(self.store.docs.get(self.name, {}).items())
                         if all(f is None or _matches(data, f) for f in self.filters)]
                if self.order:              # which leaves out what does not have the field
                    field, direction = self.order
                    found = sorted((x for x in found if field in x[1]),
                                   key=lambda x: x[1][field], reverse=direction == "DESCENDING")
                found = found[self.skip:][:self.most]
                self.store.read += len(found)
                return [SimpleNamespace(id=did, to_dict=lambda d=data: dict(d),
                                        update_time=self.store.times.get((self.name, did), 0),
                                        reference=Document(self.store, self.name, did))
                        for did, data in found]

            def document(self, doc_id):
                return Document(self.store, self.name, doc_id)

        class Document:
            """A sub-collection is kept under its path, "chats/c1/messages", and
            as in Firestore outlives its document."""

            def __init__(self, store, name, doc_id):
                self.store, self.name, self.id = store, name, doc_id

            def collection(self, name):
                self.store.tell("call", name)
                return Collection(self.store, f"{self.name}/{self.id}/{name}")

            def _found(self):
                return self.store.docs.get(self.name, {}).get(self.id)

            def _write(self, data):
                data = {k: v for k, v in data.items() if v is not self.store.DELETE_FIELD}
                if _bytes(data) > 1 << 20:
                    raise InvalidArgument("the document is over the maximum size")
                self.store.tell("write", self.name, self.id, before=self._found(), after=data)
                self.store.docs.setdefault(self.name, {})[self.id] = data
                self.store.written.append((self.name, self.id))
                self._touch()

            def _touch(self):
                key = (self.name, self.id)
                self.store.times[key] = self.store.times.get(key, 0) + 1

            def set(self, data, merge=False):
                # a merge goes into maps, as the real one does: other prefs stay
                old = (self._found() or {}) if merge else {}
                self._write({**old, **{k: {**old[k], **v} if isinstance(v, dict) and isinstance(
                    old.get(k), dict) else v for k, v in data.items()}})

            def create(self, data):
                if self._found() is not None:
                    raise AlreadyExists("document already exists")
                self._write(data)

            def _as_read(self, option):
                if option is not None and (self._found() is None or option != self._time()):
                    raise FailedPrecondition("the document was changed meanwhile")

            def update(self, fields, option=None):
                if self._found() is None:
                    raise NotFound("no document to update")
                self._as_read(option)
                self._write({**self._found(), **fields})

            def _time(self):
                return self.store.times.get((self.name, self.id), 0)

            def get(self):
                data = self._found()
                self.store.tell("get", self.name, self.id, before=data)
                if data is None:
                    return SimpleNamespace(exists=False, id=self.id, to_dict=lambda: None,
                                           update_time=None, reference=self)
                return SimpleNamespace(exists=True, id=self.id, to_dict=lambda: dict(data),
                                       update_time=self._time(), reference=self)

            def delete(self, option=None):
                self._as_read(option)
                self.store.tell("delete", self.name, self.id, before=self._found())
                if self.store.docs.get(self.name, {}).pop(self.id, None) is not None:
                    self._touch()

        class Filter:
            def __init__(self, field, op, value):
                self.field, self.op, self.value = field, op, value

        self.FieldFilter = Filter
        self.Client = Client
        self._module = SimpleNamespace(Client=Client, FieldFilter=Filter,
                                       DELETE_FIELD=self.DELETE_FIELD)

    def tell(self, op, path, doc_id=None, **more):
        if self.watch:
            self.watch(op, path, doc_id, **more)

    def module(self):
        return self._module

    def seed(self, collection, doc_id, **data):
        self.docs.setdefault(collection, {})[doc_id] = data

    def seed_chat(self, app, sid, user, title, messages, updated_at, dek=TEST_DEK):
        """A chat as session_store keeps it."""
        chats, owner = f"aiui_{app}_sessions", owned(user)
        self.seed(chats, sid, app=app, owner=owner, updated_at=updated_at, count=len(messages),
                  enc_title=vault.seal(dek, app, sid, owner, title, "title"))
        for n, message in enumerate(messages):
            self.seed(f"{chats}/{sid}/messages", f"{n:06d}", owner=owner,
                      enc=vault.seal(dek, app, sid, owner, message, n))


def _bytes(value):
    """About what Firestore counts for a value."""
    if isinstance(value, dict):
        return sum(_bytes(k) + _bytes(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return sum(map(_bytes, value))
    return len(value) if isinstance(value, bytes) else len(str(value).encode())


def _matches(data, f):
    if f.op == ">":
        return isinstance(data.get(f.field), type(f.value)) and data[f.field] > f.value
    return data.get(f.field) == f.value


def index_file():
    """[(collection, [(field, order)])] of the indexes in the repo."""
    path = Path(__file__).resolve().parents[2] / "firestore.indexes.json"
    return [(i["collectionGroup"], [(f["fieldPath"], f["order"]) for f in i["fields"]])
            for i in json.loads(path.read_text())["indexes"]]


@pytest.fixture
def fs(locked_fs, unlocked):
    """The store for tests that are not about encryption: already unlocked."""
    return locked_fs


def use_owner_key(monkeypatch):
    """The key for owners, without Secret Manager (that is test_owner.py's)."""
    monkeypatch.setattr(session_store, "open_owner_key", lambda cfg: None)
    monkeypatch.setattr(session_store, "_owner_key", TEST_OWNER_KEY)


def install_fake(monkeypatch):
    """The fake installed, every cache empty: nothing carries over between
    tests (st.cache_resource and st.cache_data are both process-wide)."""
    import streamlit as st
    fake = FakeFirestoreModule()
    monkeypatch.setattr(session_store, "firestore", fake.module())
    use_owner_key(monkeypatch)
    monkeypatch.setenv("AIUI_GCP_PROJECT", "test-proj")
    monkeypatch.setenv("AIUI_DEV_LOCAL", "1")
    monkeypatch.setenv("AIUI_DEV_EMAIL", "dev@example.invalid")
    st.cache_resource.clear()
    st.cache_data.clear()
    session_cache.invalidate()
    del session_cache.TIMINGS[:]
    yield fake
    st.cache_resource.clear()
    session_cache.invalidate()
    del session_cache.TIMINGS[:]


# --- one client, one query --------------------------------------------------------

def test_the_client_is_built_once_per_process(fs):
    for _ in range(3):
        client, err = session_cache.fs_client(CFG)
    assert err is None and client is not None
    assert fs.built == 1                       # three calls, one construction


# what reading the list once costs: the pinned ones, and the recent ones
ONE_LIST = 2


def test_a_plain_rerun_does_not_query_firestore(fs):
    fs.seed_chat("chat", "s1", "dev@example.invalid", "Hello", messages=[], updated_at="2026-12-21T00:00:00+00:00")
    first, err = session_cache.session_list(CFG, "chat", "dev@example.invalid")
    second, _ = session_cache.session_list(CFG, "chat", "dev@example.invalid")
    assert err is None
    assert first == second and first[0]["id"] == "s1"
    assert fs.queries == ONE_LIST                     # the second run read the cache


def test_saving_a_session_drops_the_cached_list(fs):
    user = "dev@example.invalid"
    session_cache.session_list(CFG, "chat", user)
    assert fs.queries == ONE_LIST
    client, _ = session_cache.fs_client(CFG)
    session_cache.save(client, "chat", user, "s2", "Second chat",
                       [{"role": "user", "content": "hi"}])
    again, err = session_cache.session_list(CFG, "chat", user)
    assert err is None
    assert fs.queries == 2 * ONE_LIST                     # the save invalidated the cache
    assert [s["id"] for s in again] == ["s2"]  # … and the new one is in it


def test_deleting_a_session_drops_the_cached_list(fs):
    user = "dev@example.invalid"
    fs.seed_chat("chat", "s1", user, "One", messages=[], updated_at="2026-12-21T00:00:00+00:00")
    session_cache.session_list(CFG, "chat", user)
    assert fs.queries == ONE_LIST
    client, _ = session_cache.fs_client(CFG)
    session_store.delete_session(client, "chat", user, "s1")
    session_cache.invalidate()                 # what the page's 🗑 does
    before = fs.queries
    again, _ = session_cache.session_list(CFG, "chat", user)
    assert fs.queries == before + ONE_LIST and again == []


def test_each_step_that_runs_is_timed_in_ms(fs, capsys):
    fs.seed_chat("chat", "s1", "u", "One", messages=[], updated_at="x")
    session_cache.session_list(CFG, "chat", "u")
    out = capsys.readouterr().out
    assert "[aiui:sessions] client init:" in out
    assert "[aiui:sessions] list query:" in out
    assert session_cache.last_ms("client init") is not None
    assert session_cache.last_ms("list query") is not None
    # a cached hit runs nothing, so it records nothing either
    before = len(session_cache.TIMINGS)
    session_cache.session_list(CFG, "chat", "u")
    assert len(session_cache.TIMINGS) == before
    # and no message content is ever in the log
    assert "One" not in out and "messages" not in out


# --- and what the page shows while it waits ---------------------------------------

def test_the_page_says_loading_while_it_queries():
    """The Sessions area is never blank: the query runs inside
    st.spinner("Loading your chats…")."""
    src = Path(CHAT_APP).read_text()
    i = src.index('with st.spinner("Loading your chats…"):')
    tail = src[i:i + 200]
    assert "my_sessions()" in tail, tail


def test_the_chat_is_drawn_before_the_list_is_read():
    """A slow Firestore must not hold up the conversation: the chat's name
    and history come first, the Sessions list is read last."""
    src = Path(CHAT_APP).read_text()
    title = src.index('st.subheader(chat_name()')
    history = src.index("in enumerate(_hist[_cut:], _cut):")
    chat_input = src.index("_input.chat_input(")
    listed = src.index("saved_sessions, sessions_err = my_sessions()")
    assert title < history < chat_input < listed


# --- the same, on a real page run --------------------------------------------------

class Backend(BaseHTTPRequestHandler):
    """A mock engine: /v1/models for the probe, SSE for the turn."""

    def log_message(self, *a):
        pass

    def do_GET(self):
        raw = json.dumps({"object": "list",
                          "data": [{"id": "mock-model", "object": "model"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", "0"))
        self.rfile.read(n)
        chunks = [{"id": "c1", "object": "chat.completion.chunk", "created": 1,
                   "model": "mock-model",
                   "choices": [{"index": 0, "delta": {"role": "assistant",
                                                      "content": "Mocked."},
                                "finish_reason": None}]}]
        body = b"".join(b"data: %s\r\n\r\n" % json.dumps(c).encode() for c in chunks)
        body += b"data: [DONE]\r\n\r\n"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def page(no_live_rigs, unlocked, monkeypatch):
    """The chat page, dev mode, gateway off, on a mock engine and the counting
    Firestore: nothing outside the process is touched."""
    from streamlit.testing.v1 import AppTest
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Backend)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/v1"
    monkeypatch.setenv("AIUI_DEV_LOCAL", "1")
    monkeypatch.setenv("AIUI_DEV_EMAIL", "dev@example.invalid")
    monkeypatch.setenv("AIUI_GCP_PROJECT", "test-proj")
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", "127.0.0.1")
    name_backend(monkeypatch, url)
    for var in ("RIG_SWITCHES", "RIG_SWITCH_URL",
                "RIG_SWITCH_TOKEN", "AIUI_GATEWAY_URL", "AIUI_OWNERS"):
        monkeypatch.delenv(var, raising=False)
    fake = FakeFirestoreModule()
    monkeypatch.setattr(session_store, "firestore", fake.module())
    use_owner_key(monkeypatch)
    import streamlit as st
    st.cache_resource.clear()
    session_cache.invalidate()
    del session_cache.TIMINGS[:]
    llm_backend.invalidate_all()
    try:
        yield fake, AppTest
    finally:
        st.cache_resource.clear()
        session_cache.invalidate()
        llm_backend.invalidate_all()
        srv.shutdown()
        srv.server_close()


def run_page(AppTest):
    at = AppTest.from_file(CHAT_APP, default_timeout=90)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def test_two_runs_of_the_page_query_firestore_once(page):
    """The plain rerun: the second run reads the cached list, so the counting
    fake sees one list and one client for both."""
    fake, AppTest = page
    fake.seed_chat("chat", "s1", "dev@example.invalid", "Old chat", messages=[], updated_at="2026-12-21T00:00:00+00:00")
    at = run_page(AppTest)
    assert any("Old chat" in str(b.label) for b in at.button), [b.label for b in at.button]
    first = (fake.built, fake.queries)
    run_page(AppTest)                    # a second, identical run
    assert (fake.built, fake.queries) == first
    assert first == (1, ONE_LIST), first   # one client, one list — not one each


def test_opening_a_session_reads_its_messages_only(page):
    """The list holds titles; clicking a saved session reads that chat, timed as
    "open session", and the list is not asked for again."""
    fake, AppTest = page
    fake.seed_chat("chat", "s1", "dev@example.invalid", "Old chat",
        messages=[{"role": "user", "content": "old question"}],
        updated_at="2026-12-21T00:00:00+00:00")
    at = run_page(AppTest)
    queries = fake.queries
    next(b for b in at.button if "Old chat" in str(b.label)).click()
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert session_cache.last_ms("open session") is not None
    assert at.session_state["chat_messages"][0]["content"] == "old question"
    assert fake.queries == queries + 1      # its messages


def test_asking_the_page_saves_and_refreshes_the_list(page):
    """A turn is saved to Firestore and the cached list is dropped by the save
    itself, so the next run shows the new session (and queries again once)."""
    fake, AppTest = page
    at = run_page(AppTest)
    before = fake.queries
    at.chat_input[0].set_value("hello")
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert fake.docs.get("aiui_chat_sessions", {}), "the turn was not saved"
    run_page(AppTest)
    assert fake.queries > before         # the save invalidated the cache
    assert any("hello" in str(b.label) for b in at.button)