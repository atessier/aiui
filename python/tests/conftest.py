"""Make the sibling app packages importable (llm_backend, session_store, ...),
and keep every test off the live rig servers (live_guard.py)."""

import hmac
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import live_guard       # noqa: E402

live_guard.install()

# Where rig-gateway's source is, for test_gateway_rules.py and test_keys_page.py. gateway_rules.py reads it once, when it
# is first imported, so its own variable is set here, before any test file is.
if os.environ.get("RIG_GATEWAY_DIR", "").strip():
    os.environ["AIUI_RIG_GATEWAY_DIR"] = os.path.abspath(os.path.expanduser(os.environ["RIG_GATEWAY_DIR"].strip()))

TEST_OWNER_KEY = b"an owner key for the tests only"


def as_read(text):
    """What is read of a text with times in it: without the elements that name their zone on hover."""
    import html
    import re
    return html.unescape(re.sub(r"</?span[^>]*>", "", str(text)))


def owned(email):
    """session_store.owner_id() of an address, worked out here."""
    return hmac.new(TEST_OWNER_KEY, email.lower().encode(), "sha256").hexdigest()


def form_of(at, key):
    """[(label, type, shortcut)] of the buttons in the form of this button, in order, and
    whether the form has a border."""
    form = next(b.proto.form_id for b in at.button if b.key == key)
    boxes, found = [at.main], []
    while boxes:
        box = boxes.pop()
        found += [box.proto] if box.type == "form" else []
        boxes += [c for c in box.children.values() if hasattr(c, "children")]
    border, = [f.form.border for f in found if f.form.form_id == form]
    return [(b.label, b.proto.type, b.proto.shortcut) for b in at.button
            if form and b.proto.form_id == form], border


TEST_DEK = b"a data key for the tests only !!!"[:32]


def _fail_if_live():
    found = live_guard.take()
    if found:
        pytest.fail("this test tried to reach a live server: " + ", ".join(found)
                    + " — use a fake, or the no_live_rigs fixture", pytrace=False)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item):
    result = yield
    _fail_if_live()
    return result


@pytest.fixture(autouse=True)
def _live_guard():
    """The same for what a fixture did, before or after the test itself."""
    yield
    _fail_if_live()


def pytest_terminal_summary(terminalreporter):
    if not live_guard.HAS_LIST:
        terminalreporter.write_line("No live_guard.local: only Google and serper.dev are guarded "
                                    "(see live_guard.example).")


def pytest_sessionfinish(session):
    """And for what was done outside any test: an import, a late thread."""
    found = live_guard.take()
    if found:
        print("\nLIVE SERVER tried outside a test: " + ", ".join(found))
        session.exitstatus = pytest.ExitCode.TESTS_FAILED


def name_backend(monkeypatch, url, label="mock-local"):
    """This model server and no other."""
    monkeypatch.setenv("LLM_BACKENDS", json.dumps([{"label": label, "url": url}]))


@pytest.fixture
def no_live_rigs(monkeypatch):
    """One model server and a tool proxy, both at a dead port, for a test that names
    none, whatever this machine's environment names."""
    import llm_backend
    name_backend(monkeypatch, "http://127.0.0.1:9/v1", "nobody")
    monkeypatch.setenv("AIUI_MCP_URL", "http://127.0.0.1:9")
    llm_backend.invalidate_all()
    yield
    llm_backend.invalidate_all()


@pytest.fixture
def unlocked(monkeypatch):
    """For tests that are not about encryption: no key screen in the way. The
    real thing is test_encrypt.py's business."""
    import session_store
    import unlock
    import vault
    monkeypatch.setattr(unlock, "require_unlocked", lambda user, hub=False: None)
    monkeypatch.setattr(vault, "dek_for", lambda user=None: TEST_DEK)
    monkeypatch.setattr(session_store, "_data_key", lambda client, user: TEST_DEK)


def plain(docs, app, doc_id):
    """{title, messages} of a chat in a fake store, whoever's it is."""
    import vault
    doc = docs[f"aiui_{app}_sessions"][doc_id]
    where = (TEST_DEK, app, doc_id, doc["owner"])
    kept = docs.get(f"aiui_{app}_sessions/{doc_id}/messages", {})
    return {"title": vault.unseal(*where, doc["enc_title"], "title"),
            "messages": [vault.unseal(*where, kept[f"{n:06d}"]["enc"], n)
                         for n in range(doc["count"])]}


@pytest.fixture
def locked_fs(monkeypatch):
    """The in-memory Firestore, with the key screens in place."""
    import test_session_cache
    yield from test_session_cache.install_fake(monkeypatch)
