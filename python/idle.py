"""Pause a tab nobody is using, so Cloud Run can scale to zero.

An open Streamlit page holds a websocket for as long as the tab exists, and the
client reconnects whenever it is cut: one forgotten tab keeps an instance billed
day and night. After `AIUI_IDLE_MINUTES` (default 20, 0 = off) without a user
action, `idle.js` leaves the app for a static page (static/paused.html) that
holds no connection. The user's next gesture there opens the app again as
`/chat?resume=<session id>`, and the chat page reloads that chat.

The server's part is small:

  * `watch()` (hub.py) hands the browser the limit, the open chat's id, and
    whether pausing is safe — it is not while a chat could not be saved,
    because resuming starts a new Streamlit session and only what is stored
    comes back;
  * `open_page()` (the chat pages) reopens the chat a resume link names.

The chat box's draft never reaches the server: the browser keeps it in
sessionStorage and puts it back.
"""
from __future__ import annotations

import contextlib
import math
import os
from pathlib import Path

import streamlit as st

import session_cache
import session_store
import ui_mode

ENV_MINUTES = "AIUI_IDLE_MINUTES"
DEFAULT_MINUTES = 20.0

RESUME_PARAM = "resume"
ADMIN_PARAM = "admin"

_PAGE_KEY = "_idle_page"        # the app whose page this run shows, or None
_HOLD_KEY = "_idle_hold"        # True when this run shows what a pause would lose
_STORES_KEY = "_idle_stores"    # {app: (Firestore client or None, user)}

_JS = (Path(__file__).parent / "idle.js").read_text(encoding="utf-8")


def idle_minutes() -> float:
    """AIUI_IDLE_MINUTES: 0 (or less) is off, anything unreadable the default."""
    try:
        value = float(os.environ.get(ENV_MINUTES, "").strip() or DEFAULT_MINUTES)
    except ValueError:
        return DEFAULT_MINUTES
    return max(value, 0.0) if math.isfinite(value) else DEFAULT_MINUTES


def restore_mode() -> None:
    """Reopen in admin mode when the resume link says so. This grants nothing:
    ui_mode.is_admin() still checks the signed-in address on every page."""
    if st.query_params.get(ADMIN_PARAM) == "1" and ui_mode.MODE_KEY not in st.session_state:
        st.session_state[ui_mode.MODE_KEY] = True


def open_page(client, app, user) -> None:
    """Called by a chat page once its user is known: remember where its chat is
    stored, and reopen the chat a resume link names (the user's own only)."""
    st.session_state[_PAGE_KEY] = app
    st.session_state.setdefault(_STORES_KEY, {})[app] = (client, user)
    sid = st.query_params.get(RESUME_PARAM)
    if sid and not st.session_state.get(f"{app}_messages"):
        try:
            found = session_store.load_session(client, app, user, sid)
        except Exception as e:
            # Keep the parameter: reloading the page tries again.
            st.warning(f"Could not reopen the chat: {e}")
            return
        if found:
            messages = found.get("messages") or []
            st.session_state[f"{app}_messages"] = messages
            st.session_state[f"{app}_session_id"] = sid
            st.session_state[f"{app}_name"] = found.get("title") or None
            session_store.mark_saved(app, sid, messages)
    for name in (RESUME_PARAM, ADMIN_PARAM):
        if name in st.query_params:
            del st.query_params[name]


def hold() -> None:
    """Called by a page that is showing something it cannot show again (a new
    API key): this tab is not paused until a later run no longer calls it."""
    st.session_state[_HOLD_KEY] = True


def _all_saved() -> bool:
    """True when every chat of this session is stored. A page saves a chat when
    its reply arrives; a message whose reply failed is stored here."""
    ok = True
    for app, (client, user) in st.session_state.get(_STORES_KEY, {}).items():
        sid = st.session_state.get(f"{app}_session_id")
        messages = st.session_state.get(f"{app}_messages")
        if not messages or session_store.is_saved(app, sid, messages):
            continue
        if client is None or not sid:
            ok = False
            continue
        try:
            session_cache.save(client, app, user, sid,
                               st.session_state.get(f"{app}_name")
                               or session_store.make_title(messages), messages)
        except Exception:
            ok = False
    return ok


def _mount() -> None:
    minutes = idle_minutes()
    if not minutes or not st.get_option("server.enableStaticServing"):
        return
    app = st.session_state.get(_PAGE_KEY)
    has_chat = app and st.session_state.get(f"{app}_messages")
    st.components.v2.component("aiui_idle", js=_JS)(
        key="aiui_idle",
        data={"limitMs": int(minutes * 60_000),
              "canPause": _all_saved() and not st.session_state.get(_HOLD_KEY),
              "session": st.session_state.get(f"{app}_session_id") if has_chat else None,
              "admin": bool(st.session_state.get(ui_mode.MODE_KEY))})


@contextlib.contextmanager
def watch(only_if_stopped=False):
    """Run (part of) the hub, then mount the timer — also when the page ended
    with st.stop() or an error, since such a tab is just as open. Not on a
    rerun: the next run mounts it. `only_if_stopped` is for the sign-in gate,
    which is followed by the page itself when it lets the visitor through."""
    st.session_state[_PAGE_KEY] = None
    st.session_state[_HOLD_KEY] = False
    try:
        yield
    except BaseException as e:
        # By name: Streamlit's control-flow exceptions are not public API.
        if type(e).__name__ != "RerunException":
            _mount()
        raise
    if not only_if_stopped:
        _mount()
