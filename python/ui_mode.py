"""User mode / admin mode — one session, two views of the same apps.

A session is in **user mode** unless its toggle says otherwise:

  * user mode    the Chat page alone, with the model-first picker: what a
                 visitor may use, nothing to configure — plus API keys when
                 the gateway is on and its admin API can answer (every
                 user's own keys, never anybody else's)
  * admin mode   the same pages, with the detailed machine/engine picker and
                 what an owner decides (who may use the app)

The toggle only appears for the people who may flip it: a dev-mode session
(`AIUI_DEV_LOCAL`, see dev_local.py) or a signed-in address listed in
`AIUI_OWNERS` (comma-separated, environment only — never config.json, never a
page field). Everyone else is in user mode however the session is reached: a
new session always starts in user mode, no URL parameter selects a mode, and a
session that somehow claims admin while its owner may not toggle is read back
as user — `is_admin()` checks the right, not just the flag.

Streamlit is imported lazily (inside `current()` and `render_toggle()`), the
same discipline as rig_gateway.py, so the CLI and tests can read the rules
without a running app.
"""
from __future__ import annotations

import os

import dev_local

ENV_OWNERS = "AIUI_OWNERS"

MODE_KEY = "ui_mode"          # the session key the toggle writes (True = admin)
USER = "user"
ADMIN = "admin"


def owners() -> set:
    """The addresses allowed to toggle, lower-cased and stripped."""
    raw = os.environ.get(ENV_OWNERS, "")
    return {p.strip().lower() for p in raw.split(",") if p.strip()}


def may_toggle(email=None) -> bool:
    """True when this signed-in address may flip the mode: a dev-mode session,
    or an address in AIUI_OWNERS."""
    if dev_local.flag_set():
        return True
    return str(email or "").strip().lower() in owners()


def current() -> str:
    """The session's mode. The toggle stores a boolean under MODE_KEY; a new
    session has no key and is user mode, and anything falsy reads back as USER."""
    import streamlit as st
    return ADMIN if st.session_state.get(MODE_KEY) else USER


def is_admin(email=None) -> bool:
    """Whether the admin sections and the detailed picker are allowed *now*: the
    session says admin AND this address may toggle. A session that claims
    admin without the right is user mode."""
    return current() == ADMIN and may_toggle(email)


def render_foot(email) -> None:
    """The end of the sidebar, the same on every page: who is signed in, Log
    out and the toggle, and for owners the version. hub.py draws it, or a page
    that is run on its own."""
    import streamlit as st

    import theme
    st.divider()
    st.caption(f"Signed in as {email}")
    if not dev_local.flag_set():        # no Google session to log out of in dev mode
        if st.button("Log out", width="stretch"):
            st.logout()
    render_toggle(email)
    if may_toggle(email):
        theme.version_line("sidebar")


def render_toggle(email=None) -> None:
    """The toggle — only for the people who may flip it, and the caller places
    it (inside its sidebar). Hidden entirely otherwise, so user mode has
    nothing to discover."""
    import streamlit as st
    if not may_toggle(email):
        return
    st.toggle("Admin mode", key=MODE_KEY, value=False,
              help="The detailed machine/engine picker. "
                   "Off: the Chat page as it is meant for visitors "
                   "(plus your own API keys, when the gateway is on).")