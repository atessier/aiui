"""Who gets in, asking for access, and deciding about it.

Google sign-in is AppTest's `user`, the access list secret a list, Firestore the
in-memory fake.

    .venv/bin/python -m pytest python/tests/test_access.py -q
"""
import inspect
import json
import threading
from http.server import ThreadingHTTPServer
from datetime import datetime, timezone
from pathlib import Path

import pytest
from conftest import as_read, owned
from streamlit.testing.v1 import AppTest

import access
import llm_backend
import rig_gateway
import rig_switch
import session_store
import tab_key
import times
import vault
from test_encrypt import Tab
from test_session_cache import Backend

PY = Path(__file__).resolve().parent.parent
PAGES = [str(PY / p) for p in ("hub.py", "chat/app_chat.py", "account/app_account.py")]
HUB = PAGES[0]
LISTED, NEW, OWNER = "listed@example.com", "New.Person@example.com", "owner@example.com"
KEY = NEW.lower()


@pytest.fixture
def gate(locked_fs, no_live_rigs, monkeypatch):
    """`gate(email)` opens the hub signed in with Google as that address."""
    for var in ("AIUI_DEV_LOCAL", "AIUI_DEV_EMAIL", "K_SERVICE", "K_REVISION", "GCS_BUCKET",
                "AIUI_GATEWAY_URL", "LLM_BACKENDS", "RIG_SWITCHES", "SECRET_SERVICE_ACCOUNT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GCP_PROJECT", "test-proj")
    monkeypatch.setenv("AIUI_OWNERS", OWNER)
    monkeypatch.setenv("AIUI_MCP_URL", "http://127.0.0.1:9")
    monkeypatch.setattr(rig_switch, "secretmanager", None)      # no Google in the tests
    monkeypatch.setattr(session_store, "secretmanager", None)
    monkeypatch.setattr(session_store, "_configure_auth", lambda cfg: True)
    monkeypatch.setattr(tab_key, "mount", Tab().mount)
    access.invalidate()

    def open_(email, path=HUB, **state):
        at = AppTest.from_file(path, default_timeout=60)
        at.user = {"is_logged_in": True, "email": email, "name": "Google Name"}
        for key, value in state.items():
            at.session_state[key] = value
        return ran(at)
    open_.fs = locked_fs
    open_.secret = [LISTED, OWNER]
    monkeypatch.setattr(session_store, "get_allowed_emails", lambda cfg: (open_.secret, None))
    yield open_
    access.invalidate()


def ran(at):
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def click(at, key):
    next(b for b in at.button if b.key == key).click()
    return ran(at)


def seed(gate, status, email=KEY, **more):
    gate.fs.seed("access", email, email=email, status=status, name="New Person", organisation="",
                 reason="to try it", requested_at="2026-12-24T10:00:00+00:00", **more)


def inside(at):
    """Past the sign-in: at the encryption key, or in the app."""
    return bool(at.title) and at.title[0].value == "Your encryption key"


# --- O1: allowed by the secret or by Firestore ----------------------------------------

def test_the_secret_lets_in_without_asking_firestore(gate, monkeypatch):
    monkeypatch.setattr(access, "record", None)
    assert inside(gate(LISTED))


@pytest.mark.parametrize("status, let_in", [
    ("approved", True), ("pending", False), ("declined", False), ("revoked", False),
    (None, False)])
def test_only_an_approved_record_lets_in(gate, status, let_in):
    if status:
        seed(gate, status)
    assert inside(gate(NEW)) is let_in      # whatever the case Google gives it in


def test_a_revoked_record_does_nothing_to_an_address_in_the_secret(gate):
    seed(gate, "revoked", LISTED)
    assert inside(gate(LISTED))


def test_the_lookup_is_cached_for_a_minute(gate, monkeypatch):
    assert access.CACHE_S == 60 and "ttl=CACHE_S" in inspect.getsource(access)
    seed(gate, "approved")
    at = gate(NEW)
    gate.fs.docs["access"][KEY]["status"] = "revoked"
    assert inside(ran(at))                  # still the cached answer
    access._record.clear()                  # what the ttl does
    assert not inside(ran(at))


def test_a_store_that_fails_lets_nobody_in_and_is_asked_again(gate, monkeypatch):
    seed(gate, "approved")
    real = access._client

    def down(cfg):
        raise RuntimeError("store is down")
    monkeypatch.setattr(access, "_client", down)
    at = gate(NEW)
    assert not inside(at) and "could not be checked" in at.error[0].value
    assert inside(gate(LISTED))
    monkeypatch.setattr(access, "_client", real)
    assert inside(ran(at))


def test_an_unreadable_secret_lets_in_only_who_is_approved(gate, monkeypatch):
    monkeypatch.setattr(session_store, "get_allowed_emails", lambda cfg: ([], "cannot read it"))
    at = gate(NEW)
    assert not inside(at) and "cannot read it" in at.error[0].value
    access.invalidate()
    seed(gate, "approved")
    assert inside(ran(at))


@pytest.mark.parametrize("email", ["unknown", "", None, "a/b@example.com"])
def test_what_is_no_address_has_no_record(email):
    assert access.doc_id(email) is None and access.record({}, email) == {}


def test_who_is_no_longer_allowed_leaves_no_open_key(gate):
    seed(gate, "revoked")
    at = gate(NEW, **{vault._OPEN_KEY: {"user": NEW, "dek": b"d", "record": {}},
                      rig_gateway.SESSION_EMAIL_KEY: NEW})
    assert not inside(at)
    assert vault._OPEN_KEY not in at.session_state
    assert rig_gateway.SESSION_EMAIL_KEY not in at.session_state


# --- O2: asking for access ----------------------------------------------------------------

def ask(at, name="New Person", organisation="", reason="to try it"):
    for key, text in (("name", name), ("organisation", organisation), ("reason", reason)):
        next(t for t in at.text_input if t.key == f"access_{key}").set_value(text)
    return click(at, "access_send")


def said(at):
    return " ".join(e.value for kind in (at.title, at.subheader, at.markdown, at.text, at.caption,
                                         at.success, at.error, at.info) for e in kind)


@pytest.mark.parametrize("path", PAGES)
@pytest.mark.parametrize("status", [None, "pending", "declined", "revoked"])
def test_who_is_not_allowed_sees_the_form_and_nothing_else(gate, monkeypatch, path, status):
    import mcp_tools
    import unlock

    def never(*a, **k):
        raise AssertionError("reached past the gate")
    for module, name in ((rig_gateway, "catalog"), (mcp_tools, "_session"),
                         (unlock, "require_unlocked")):
        monkeypatch.setattr(module, name, never)
    if status:
        seed(gate, status)
    at = gate(NEW, path, ui_mode=True)
    assert [s.value for s in at.subheader] == ["Request access"]
    assert not at.title and "aiui-brand" in at.main.get("html")[-1].proto.body
    assert "goes to the administrator" in said(at) and NEW in said(at)
    assert [t.key for t in at.text_input] == ["access_name", "access_organisation",
                                              "access_reason"]
    assert len(at.button) == 2 and not at.chat_input and not at.code and not at.toggle
    assert not at.page_link and not at.sidebar.children
    assert set(gate.fs.docs) <= {"access"}              # no profile, no session, no key


def test_a_request_is_stored_under_the_google_address_and_said(gate):
    at = gate(NEW)
    assert at.text_input[0].value == "Google Name"
    ask(at, "  Jane\n Doe ", "ACME", "I would like\u202e to\x00 try")
    doc = gate.fs.docs["access"][KEY]
    assert list(gate.fs.docs["access"]) == [KEY]
    assert (doc["email"], doc["status"], doc["name"], doc["organisation"], doc["reason"]) == \
        (KEY, "pending", "Jane Doe", "ACME", "I would like to try")
    assert doc["requested_at"][:2] == "20" and doc["decided_by"] is None
    assert at.success[0].value == ("Your request has been sent. You will be able to sign in "
                                   "once it is approved.")


def test_asking_again_updates_the_one_request(gate):
    at = ask(gate(NEW), reason="first")
    asked_at = gate.fs.docs["access"][KEY]["requested_at"]
    ask(at, reason="second")
    assert len(gate.fs.docs["access"]) == 1
    doc = gate.fs.docs["access"][KEY]
    assert (doc["reason"], doc["requested_at"]) == ("second", asked_at)
    assert at.text_input[2].value == "second"


@pytest.mark.parametrize("fields", [{"name": " "}, {"reason": ""}, {"reason": "\x00 \n"}])
def test_a_name_and_a_reason_are_needed(gate, fields):
    at = ask(gate(NEW), **fields)
    assert "Give your name and a reason." in said(at) and not gate.fs.docs.get("access")


def test_what_is_too_long_is_cut_on_the_server(gate):
    access.request({}, NEW, "n" * 500, "o" * 500, "r" * 500)
    doc = gate.fs.docs["access"][KEY]
    assert [len(doc[k]) for k in ("name", "organisation", "reason")] == [100, 100, 200]


def test_asking_after_a_decision_keeps_it_on_record(gate):
    seed(gate, "revoked", decided_by=OWNER, decided_at="2026-12-24T12:00:00+00:00")
    ask(gate(NEW))
    doc = gate.fs.docs["access"][KEY]
    assert doc["status"] == "pending" and doc["decided_by"] is None
    assert doc["before"] == {"status": "revoked", "decided_by": OWNER,
                             "decided_at": "2026-12-24T12:00:00+00:00"}


def test_a_request_never_undoes_an_approval_given_meanwhile(gate):
    at = gate(NEW)
    seed(gate, "approved")                  # after the form was drawn
    assert inside(ask(at))
    assert gate.fs.docs["access"][KEY]["status"] == "approved"


def test_a_request_that_cannot_be_stored_says_so(gate, monkeypatch):
    at = gate(NEW)

    def down(*a):
        raise RuntimeError("store is down")
    monkeypatch.setattr(access, "_change", down)
    assert "could not be sent" in said(ask(at)) and not at.success


def test_no_form_without_an_address_or_a_readable_list(gate, monkeypatch):
    assert not gate("unknown").text_input
    monkeypatch.setattr(session_store, "get_allowed_emails", lambda cfg: ([], "cannot read it"))
    assert not gate(NEW).text_input


def test_an_approved_person_sets_up_their_key_and_gets_the_app(gate):
    at = ask(gate(NEW))
    assert not inside(at)
    gate.fs.docs["access"][KEY]["status"] = "approved"
    access.invalidate()
    assert inside(ran(at))                  # K1, like everybody's first visit
    group = at.code[0].value.rsplit("-", 1)[1]
    next(t for t in at.text_input if t.key == "vault_last_group").set_value(group)
    click(at, "vault_saved")
    assert at.title[0].value == "AI UI" and at.page_link
    assert gate.fs.docs["users"][owned(KEY)]["encryption_key"]


# --- O3: the Users section ----------------------------------------------------------------------

@pytest.fixture
def desk(gate, unlocked, monkeypatch):
    """`desk()` opens a page as the owner in admin mode, with one pending request
    and one approved user. There is an engine for the Chat page to talk to."""
    engine = ThreadingHTTPServer(("127.0.0.1", 0), Backend)
    threading.Thread(target=engine.serve_forever, args=(0.02,), daemon=True).start()
    monkeypatch.setenv("LLM_BACKENDS", json.dumps([
        {"label": "mock", "url": f"http://127.0.0.1:{engine.server_address[1]}/v1"}]))
    llm_backend.invalidate_all()
    seed(gate, "pending", "ann@example.com", before={
        "status": "declined", "decided_by": OWNER, "decided_at": "2026-12-20T10:00:00+00:00"})
    seed(gate, "approved", "bob@example.com", decided_by=OWNER,
         decided_at="2026-12-24T12:00:00+00:00")
    gate.fs.docs["access"]["ann@example.com"].update(name="**Ann**", organisation="ACME")

    def open_(email=OWNER, admin=True, path=HUB):
        return gate(email, path, ui_mode=admin)
    open_.gate, open_.docs = gate, gate.fs.docs["access"]
    yield open_
    engine.shutdown()
    engine.server_close()


def ours(at):
    return sorted(b.key for b in at.button if str(b.key).startswith("access_"))


@pytest.mark.parametrize("path", PAGES[:2])
def test_the_section_shows_who_asks_and_who_was_approved(desk, path, monkeypatch):
    monkeypatch.setattr(times, "now", lambda: datetime(2027, 1, 20, tzinfo=timezone.utc))
    at = desk(path=path)
    assert "Users" in [s.value for s in at.sidebar.subheader]
    texts = [t.value for t in at.sidebar.text]
    for line in ("ann@example.com", "**Ann** · ACME", "“to try it”", "bob@example.com"):
        assert line in texts
    assert "**Pending requests (1)**" in [m.value for m in at.sidebar.markdown]
    whens = [as_read(h.proto.body) for h in at.sidebar.get("html")]
    assert {"<div>Asked Dec 24, 5:00</div>", f"<div>Approved Dec 24, 7:00 by {OWNER}</div>", "<div>Was declined Dec 20, 5:00</div>"} <= set(whens), whens
    assert ours(at) == ["access_approved_ann@example.com", "access_declined_ann@example.com",
                        "access_revoked_bob@example.com"]


def test_approving_lets_the_person_in(desk, monkeypatch):
    at = click(desk(), "access_approved_ann@example.com")
    assert "ann@example.com is approved." in said(at.sidebar)
    doc = desk.docs["ann@example.com"]
    assert (doc["status"], doc["decided_by"]) == ("approved", OWNER) and doc["decided_at"]
    assert ours(at) == ["access_revoked_ann@example.com", "access_revoked_bob@example.com"]
    assert desk("ann@example.com", False).title[0].value != "Request access"
    assert access.is_approved({}, "ann@example.com")


@pytest.mark.parametrize("email, status", [("ann@example.com", "declined"),
                                           ("bob@example.com", "revoked")])
def test_declining_and_revoking_ask_first(desk, email, status):
    at = desk()
    before = dict(desk.docs[email])
    click(at, f"access_{status}_{email}")
    assert email in at.sidebar.warning[0].value and desk.docs[email] == before
    click(at, f"access_cancel_{email}")
    assert desk.docs[email] == before and not at.sidebar.warning
    click(at, f"access_{status}_{email}")
    click(at, f"access_yes_{status}_{email}")
    assert (desk.docs[email]["status"], desk.docs[email]["decided_by"]) == (status, OWNER)
    out = desk(email, False)
    assert [s.value for s in out.subheader] == ["Request access"]


def test_somebody_in_the_secret_cannot_be_revoked(desk):
    desk.gate.secret.append("Bob@Example.com")
    at = click(desk(), "access_revoked_bob@example.com")
    click(at, "access_yes_revoked_bob@example.com")
    assert "Remove them from the secret instead" in at.sidebar.error[0].value
    assert desk.docs["bob@example.com"]["status"] == "approved"


def test_what_was_decided_meanwhile_is_not_decided_again(desk):
    at = desk()
    desk.docs["ann@example.com"]["status"] = "declined"         # another owner
    click(at, "access_approved_ann@example.com")
    assert "no longer pending" in at.sidebar.error[0].value
    assert desk.docs["ann@example.com"]["status"] == "declined"
    assert "access_approved_ann@example.com" not in ours(at)


@pytest.mark.parametrize("path", PAGES[:2])
@pytest.mark.parametrize("email, admin", [(LISTED, True), (LISTED, False), (OWNER, False)])
def test_only_an_owner_in_admin_mode_gets_the_section(desk, email, admin, path):
    at = desk(email, admin, path)
    assert at.sidebar.toggle or email != OWNER      # the page got as far as its sidebar
    assert "Users" not in [s.value for s in at.sidebar.subheader] and not ours(at)
    assert "ann@example.com" not in said(at.sidebar)


@pytest.mark.parametrize("email", [LISTED, "", None, "ann@example.com"])
def test_who_is_no_owner_can_neither_read_nor_decide(desk, email):
    before = repr(desk.docs)
    for status in ("approved", "declined", "revoked"):
        with pytest.raises(PermissionError):
            access.decide({}, email, "ann@example.com", status)
    with pytest.raises(PermissionError):
        access.records({}, email, "pending")
    assert repr(desk.docs) == before


@pytest.mark.parametrize("email, admin, told", [
    (OWNER, False, True), (OWNER, True, True), (LISTED, True, False)])
def test_an_owner_is_told_on_every_page_that_somebody_waits(desk, email, admin, told):
    at = desk(email, admin, HUB)
    assert any("1 access request pending" in i.value for i in at.sidebar.info) is told
    ran(at.switch_page("account/app_account.py"))
    assert any("1 access request pending" in i.value for i in at.sidebar.info) is told


def test_nobody_waiting_no_notice(desk):
    del desk.docs["ann@example.com"]
    assert not desk(path=HUB).sidebar.info


def test_a_list_that_cannot_be_read_leaves_the_page_working(desk, monkeypatch):
    def down(*a):
        raise RuntimeError("store is down")
    monkeypatch.setattr(access, "records", down)
    assert "The users could not be read" in said(desk().sidebar)
    at = desk(path=PAGES[1])
    assert "The users could not be read" in said(at.sidebar) and at.chat_input
