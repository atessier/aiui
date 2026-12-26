"""The user key in the browser tab, so that a pause does not ask for it again.

An idle pause (idle.py) ends the Streamlit session and the data key with it. The
tab may keep the user key in its sessionStorage and hand it back on resume;
closing the tab, "Lock" and signing out remove it (tab_key.js).
"""
from __future__ import annotations

from pathlib import Path

import streamlit as st

_JS = (Path(__file__).parent / "tab_key.js").read_text(encoding="utf-8")


def mount(**data):
    """One request to the tab, at most one a run: `ask=True` (the answer is
    `.found`, or None), `keep=key` (`.kept` once it is there), `clear=True`."""
    return st.components.v2.component("aiui_tab_key", js=_JS)(
        key="aiui_tab_key", data=data,
        on_found_change=lambda: None, on_kept_change=lambda: None)
