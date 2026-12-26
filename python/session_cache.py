"""The Sessions sidebar's data layer: one client per process, the list cached,
and every step timed.

Opening the page used to cost two Firestore round trips *every* rerun — the
client was built (ADC or a service-account secret, both slow to fail) and the
user's session list queried — so the sidebar sat empty while they answered and
the chat waited behind it. Three things live here so both the page and a test
can drive them:

  * `fs_client(cfg)` — one Firestore client per process, `st.cache_resource`;
  * `session_list(cfg, app, user)` — the user's sessions, `st.cache_data` for
    `SESSION_TTL_S` seconds, dropped by `invalidate()` the moment a session is
    saved or deleted: an ordinary rerun touches no Firestore at all;
  * `timed(step, fn)` — every call's milliseconds, to stdout (the server log)
    and to `TIMINGS`, so "how long does a step take" has a measured answer
    instead of a guess. Nothing about a session's contents is logged.

The cached functions take `cfg` as an argument rather than closing over the
page's config, so the same process can serve more than one app and a test can
hand them a config of their own.
"""

from __future__ import annotations

import time

import streamlit as st

import session_store
import vault

# {(user, app, id): (what it was read from, title, messages, readable)}
HEADINGS_KEY = "_headings"

# How long a session list is reused before it is queried again. Short: the
# list is dropped outright on save and delete, so the TTL only covers a tab
# left open while another one writes.
SESSION_TTL_S = 30

# The last steps and their ms, newest last ("client init", "list query",
# "open session", "save session" …). Bounded, so a long-lived process cannot
# grow it.
TIMINGS: list = []
KEEP_TIMINGS = 200


def timed(step, fn, *args, **kwargs):
    """Run `fn`, log how long it took, hand back its result.

    Only calls that actually run are timed: a cached hit costs nothing and
    records nothing, which is the point of the cache.
    """
    t0 = time.perf_counter()
    try:
        return fn(*args, **kwargs)
    finally:
        ms = (time.perf_counter() - t0) * 1000
        TIMINGS.append((step, round(ms, 3)))
        del TIMINGS[:-KEEP_TIMINGS]
        print(f"[aiui:sessions] {step}: {ms:.1f} ms", flush=True)


def last_ms(step):
    """The most recent timing recorded for `step`, or None."""
    for name, ms in reversed(TIMINGS):
        if name == step:
            return ms
    return None


@st.cache_resource(show_spinner=False)
def fs_client(cfg):
    """(client, error) — built once per process, however many reruns follow."""
    return timed("client init", session_store.get_client, cfg)


@st.cache_data(ttl=SESSION_TTL_S, show_spinner=False)
def _stored_list(cfg, app, user, limit):
    """(sessions, error) for one user in one app, cached for SESSION_TTL_S. This
    cache is the whole process's, so it holds them as stored: encrypted."""
    client, err = fs_client(cfg)
    if client is None:
        return [], err
    try:
        return timed("list query", session_store.list_sessions,
                     client, app, user, limit), None
    except Exception as e:
        return [], str(e)


@st.cache_data(ttl=SESSION_TTL_S, show_spinner=False)
def _stored_summaries(cfg, user):
    client, err = fs_client(cfg)
    if client is None:
        return [], err
    try:
        return timed("summary query", session_store.chat_summaries, client, user), None
    except Exception as e:
        return [], str(e)


def invalidate():
    """Drop the cached lists — after a save, a rename or a delete."""
    _stored_list.clear()
    _stored_summaries.clear()


def _heading(app, user, stored):
    """What a list shows of one stored session: {app, id, title, updated_at,
    messages (how many), readable, pinned_at ("" if it is not)}. The title is encrypted, so it is remembered
    in this session (a lock drops it) for as long as what holds it is the same."""
    sid, seen = stored["id"], st.session_state.setdefault(HEADINGS_KEY, {})
    enc = stored.get("enc_title") or stored.get("enc")
    data = enc.get("data") if isinstance(enc, dict) else None
    mark = data[:28] if isinstance(data, bytes) else None       # the nonce and a little more
    known = seen.get((user, app, sid))
    if known is None or mark is None or known[0] != mark:
        try:
            title, count = session_store.title_of(app, user, sid, stored)
            known = (mark, title or "Untitled", count, True)
        except vault.Unreadable:
            known = (mark, vault.UNREADABLE, 0, False)
        seen[(user, app, sid)] = known
    _, title, count, readable = known
    if readable:
        count = stored.get("count", count)      # a new message leaves the title as it was
    return {"app": app, "id": sid, "title": title, "updated_at": stored.get("updated_at") or "",
            "messages": count, "readable": readable, "pinned_at": stored.get("pinned_at") or ""}


def _headings(found, user, app=None):
    stored, err = found
    try:
        vault.dek_for(user)     # locked shows nothing, not even what was remembered
        return [_heading(app or s["app"], user, s) for s in stored], err
    except vault.Locked as e:
        return [], err or str(e)


def session_list(cfg, app, user, limit=50):
    """(headings, error): the sidebar's list; open_chat() reads the messages."""
    return _headings(_stored_list(cfg, app, user, limit), user, app)


def chat_summaries(cfg, user):
    """(headings, error): the Account page's table, every app's chats."""
    return _headings(_stored_summaries(cfg, user), user)


def by_pin(chats):
    """(the pinned ones, last pinned first; the others, in the order they came)."""
    pinned = sorted((c for c in chats if c["pinned_at"]), key=lambda c: c["pinned_at"],
                    reverse=True)
    return pinned, [c for c in chats if not c["pinned_at"]]


def pin_look(chat):
    """How the button that pins or unpins this chat looks: st.button()'s arguments."""
    pinned = bool(chat["pinned_at"])
    return {"icon": ":material/keep_off:" if pinned else ":material/keep:",
            "help": "Unpin this chat" if pinned else "Pin this chat",
            "disabled": not pinned and not chat["readable"]}


def toggle_pin(client, user, chat):
    """Pin a listed chat, or unpin it. Returns a sentence if it cannot be, else None."""
    pin = not chat["pinned_at"]
    try:
        found = timed("pin session", session_store.pin_session,
                      client, chat["app"], user, chat["id"], pin)
    except session_store.TooManyPins as e:
        return str(e)
    except Exception as e:
        return f"Could not {'pin' if pin else 'unpin'} the chat: {e}"
    finally:
        invalidate()
    return None if found else "That chat no longer exists."


def open_chat(client, app, user, sid):
    """Read one listed chat and put it on its page. Returns a sentence if it
    cannot be, else None."""
    try:
        data = timed("open session", session_store.load_session, client, app, user, sid)
    except Exception as e:
        return f"Could not open the chat: {e}"
    if data is None:
        invalidate()
        return "That chat no longer exists."
    session_store.open_in_page(app, sid, data)
    return None


def save(client, app, user, sid, title, messages):
    """Save one session and drop the cached list in the same step, so the
    sidebar shows it on the next run instead of up to SESSION_TTL_S later."""
    try:
        timed("save session", session_store.save_session,
              client, app, user, sid, title, messages)
    finally:
        invalidate()