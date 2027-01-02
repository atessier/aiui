"""Who may use the app besides the addresses in the access list secret.

One Firestore document per person in `access`, its id the lower-case address:
status `pending`, `approved`, `declined` or `revoked`. Only `approved` lets
anybody in. The secret is session_store.py's business and always wins: nothing
here is asked about an address it names.

Anybody else who signs in with Google sees request_screen() and nothing of the
app. What they type is untrusted: it is cut to length, and shown as plain text.
"""
from __future__ import annotations

import html
import unicodedata
from datetime import datetime, timezone

import streamlit as st

import session_cache
import session_store
import times
import ui_mode

COLLECTION = "access"
PENDING, APPROVED, DECLINED, REVOKED = "pending", "approved", "declined", "revoked"
CACHE_S = 60        # how long a decision may take to reach every server process


def doc_id(email):
    """The document that is about this address, or None if it can have none."""
    email = str(email or "").strip().lower()
    return email if "@" in email and "/" not in email and len(email) <= 254 else None


def _client(cfg):
    client, err = session_cache.fs_client(cfg)
    if client is None:
        raise RuntimeError(err or "Firestore is unavailable")
    return client


@st.cache_data(ttl=CACHE_S, show_spinner=False)
def _record(cfg, key):
    snap = _client(cfg).collection(COLLECTION).document(key).get()
    return (snap.to_dict() or {}) if snap.exists else {}


def record(cfg, email):
    """What is stored about this address ({} when nothing is). Raises when that
    cannot be read, and then nobody is let in; a failure is not cached."""
    key = doc_id(email)
    return _record(cfg, key) if key else {}


def is_approved(cfg, email):
    return record(cfg, email).get("status") == APPROVED


# --- asking for access -----------------------------------------------------------

NAME_MAX = ORGANISATION_MAX = 100
REASON_MAX = 200
SENT = "Your request has been sent. You will be able to sign in once it is approved."


def _line(text, limit):
    """One line of plain text: nothing invisible, no longer than `limit`."""
    kept = "".join(" " if unicodedata.category(c)[0] in "CZ" else c for c in str(text or ""))
    return " ".join(kept.split())[:limit].strip()


def _change(cfg, key, fields_for):
    """Write what `fields_for(stored)` returns, if the record is still as it was
    read: a request and a decision may meet. None from it writes nothing.
    Returns whether something was written."""
    client = _client(cfg)
    ref, problem = client.collection(COLLECTION).document(key), None
    for _ in range(4):
        snap = ref.get()
        fields = fields_for((snap.to_dict() or {}) if snap.exists else {})
        if fields is None:
            invalidate()        # what was cached led here, and is out of date
            return False
        try:
            if snap.exists:
                ref.update(fields, option=client.write_option(last_update_time=snap.update_time))
            else:
                ref.create(fields)
            return True
        except Exception as e:
            problem = e
        finally:
            invalidate()
    raise problem


def _now():
    return datetime.now(timezone.utc).isoformat()


def request(cfg, email, name, organisation, reason):
    """Store or update this address's one request. Returns False, and changes
    nothing, when it has been approved meanwhile."""
    key = doc_id(email)
    if not key:
        raise ValueError("no signed-in address")

    def fields(stored):
        if stored.get("status") == APPROVED:
            return None
        new = {"email": key, "name": _line(name, NAME_MAX),
               "organisation": _line(organisation, ORGANISATION_MAX),
               "reason": _line(reason, REASON_MAX), "status": PENDING, "updated_at": _now()}
        if stored.get("status") != PENDING:     # what was decided before stays on record
            new["requested_at"] = new["updated_at"]
            new["before"] = {k: stored.get(k) for k in ("status", "decided_by", "decided_at")} \
                if stored.get("status") else None
            new["decided_by"] = new["decided_at"] = None
        return new
    return _change(cfg, key, fields)


def request_screen(cfg, email, google_name=""):
    """All that somebody who is not allowed sees. The address is the one Google
    signed in, and is no field of the form."""
    stored = record(cfg, email)
    status = stored.get("status")
    st.subheader("Request access")
    st.markdown("This app is private. Your request goes to the administrator.")
    st.text(f"Signed in as {email}")
    if status == PENDING:
        st.success(SENT)
        st.caption("You can still change it below.")
    elif status == DECLINED:
        st.info("Your last request was declined. You can send another one.")
    elif status == REVOKED:
        st.info("Your access was withdrawn. You can ask for it again.")
    with st.form("access_request", border=False):
        name = st.text_input("Name", value=stored.get("name") or _line(google_name, NAME_MAX),
                             max_chars=NAME_MAX, key="access_name")
        organisation = st.text_input("Organisation (optional)", max_chars=ORGANISATION_MAX,
                                     value=stored.get("organisation") or "",
                                     key="access_organisation")
        reason = st.text_input("Reason", max_chars=REASON_MAX, key="access_reason",
                               value=stored.get("reason") or "",
                               placeholder="In one line: what you would use it for")
        asked = st.form_submit_button("Update request" if status == PENDING else
                                      "Request access", key="access_send", type="primary")
    if not asked:
        return
    if not _line(name, NAME_MAX) or not _line(reason, REASON_MAX):
        st.error("Give your name and a reason.")
        return
    try:
        request(cfg, email, name, organisation, reason)
    except Exception as e:
        st.error(f"Your request could not be sent, try again: {e}")
        return
    st.rerun()          # to "sent", or into the app if it was approved meanwhile


# --- deciding about it: owners only -------------------------------------------------

# What each decision may follow. Anything else was decided meanwhile, elsewhere.
_FROM = {APPROVED: PENDING, DECLINED: PENDING, REVOKED: APPROVED}
_ASKING_KEY, _RESULT_KEY = "_access_asking", "_access_result"


@st.cache_data(ttl=CACHE_S, show_spinner=False)
def _records(cfg):
    return [{**(d.to_dict() or {}), "email": d.id}
            for d in _client(cfg).collection(COLLECTION).stream()]


def records(cfg, by, status):
    """Everybody with this status, the latest change first."""
    _check_owner(by)
    found = [r for r in _records(cfg) if r.get("status") == status]
    return sorted(found, key=lambda r: r.get("decided_at") or r.get("requested_at") or "",
                  reverse=True)


def _check_owner(by):
    if not ui_mode.may_toggle(by):
        raise PermissionError("Only an owner of this app may see or decide who gets in.")


def decide(cfg, by, email, status):
    """Approve, decline or revoke, as the owner `by`. Returns (ok, sentence)."""
    _check_owner(by)
    key = doc_id(email)
    if status == REVOKED:
        listed, _ = session_store.get_allowed_emails(cfg)
        if key in {e.lower() for e in listed}:
            return False, (f"{key} is in the access list secret, which always wins, so nothing "
                           "was changed. Remove them from the secret instead and restart the "
                           "app, then revoke them here too.")

    def fields(stored):
        if stored.get("status") != _FROM[status]:
            return None
        return {"status": status, "decided_by": str(by).lower(), "decided_at": _now()}
    try:
        if not _change(cfg, key, fields):
            return False, f"Nothing was changed: {key} is no longer {_FROM[status]}."
    except Exception as e:
        return False, f"{key} could not be changed: {e}"
    return True, f"{key} is {status}."


def render_waiting(cfg, by):
    """Tell an owner, on every page and in either mode, that somebody is waiting."""
    if not ui_mode.may_toggle(by):
        return
    try:
        n = len(records(cfg, by, PENDING))
    except Exception:
        return          # the Users section says what is wrong
    if n:
        st.sidebar.info(f"{n} access request{'' if n == 1 else 's'} pending: see “Users” in the "
                        "sidebar of Home or Chat, in admin mode.", icon=":material/group:")


def render_users(cfg, by):
    """Admin mode's "Users" section: who asks for access, and who was given it."""
    if not ui_mode.is_admin(by):
        return
    st.subheader("Users")
    result = st.session_state.pop(_RESULT_KEY, None)
    if result:
        (st.success if result[0] else st.error)(result[1])
    try:
        pending, approved = records(cfg, by, PENDING), records(cfg, by, APPROVED)
    except Exception as e:
        st.caption(f"The users could not be read: {e}")
        return
    st.markdown(f"**Pending requests ({len(pending)})**")
    for r in pending:
        with st.container(border=True):
            _person(r)
            before = r.get("before") or {}
            if before.get("status"):
                _time_line(f"Was {html.escape(str(before['status']))}", before.get("decided_at"))
            _buttons(cfg, by, r["email"], (("Approve", APPROVED), ("Decline", DECLINED)))
    with st.expander(f"Approved users ({len(approved)})"):
        st.caption("People in the access list secret are not listed here.")
        for r in approved:
            with st.container(border=True):
                _person(r)
                _time_line("Approved", r.get("decided_at"), r.get("decided_by") or "?")
                _buttons(cfg, by, r["email"], (("Revoke", REVOKED),))


def _time_line(said, value, by=""):
    """"Asked Wed 9:50", as HTML: only the time and `by` are not our own words."""
    st.html(f"<div>{said} {times.tagged(value, '?')}{f' by {html.escape(by)}' if by else ''}</div>")


def _person(r):
    # st.text: these are a stranger's words, not markdown to render
    st.text(r["email"])
    st.text(" · ".join(r[k] for k in ("name", "organisation") if r.get(k)))
    st.text(f"“{r.get('reason') or ''}”")
    _time_line("Asked", r.get("requested_at"))


def _buttons(cfg, by, email, choices):
    """The decisions; declining and revoking ask first."""
    asking = st.session_state.get(_ASKING_KEY)
    if asking and asking[0] == email:
        label, status = asking[1:]
        st.warning(f"{label} {email}?")
        choices, cancel = ((f"Yes, {label.lower()}", status),), True
    else:
        cancel = False
    cols = st.columns(2)
    for col, (label, status) in zip(cols, choices):
        if col.button(label, key=f"access_{'yes_' if cancel else ''}{status}_{email}",
                      type="primary" if cancel or status == APPROVED else "secondary"):
            if status == APPROVED or cancel:
                st.session_state.pop(_ASKING_KEY, None)
                st.session_state[_RESULT_KEY] = decide(cfg, by, email, status)
            else:
                st.session_state[_ASKING_KEY] = (email, label, status)
            st.rerun()
    if cancel and cols[1].button("Cancel", key=f"access_cancel_{email}"):
        st.session_state.pop(_ASKING_KEY, None)
        st.rerun()


def invalidate():
    """After a change made here: other processes see it within CACHE_S."""
    _record.clear()
    _records.clear()
