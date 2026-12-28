"""What a chat page needs from the browser itself (chat_nav.js): a copy button under
each message, Ctrl+A that stays inside one, and an arrow to the latest."""
from __future__ import annotations

from pathlib import Path

import streamlit as st

_JS = (Path(__file__).parent / "chat_nav.js").read_text(encoding="utf-8")


def _component():
    # not isolated: static/theme.css gives it its look, like everything else
    return st.components.v2.component("aiui_chat_nav", js=_JS, isolate_styles=False)


def latest():
    """The round arrow above the input. The browser shows it when the end of the last
    message is out of view."""
    with st.bottom.container(key="aiui_latest"):
        _component()(key="aiui_latest_button", data={"latest": True}, width="content")


def text(n):
    """Where the text of the n-th message goes: what Ctrl+A in that message selects."""
    return st.container(key=f"aiui_text_{n}")


def foot(n, text, line="", tip=None):
    """The end of the n-th message: its technical line, if it has one, and beside it the
    button that copies `text`, the message as it was written (markdown)."""
    if not (line or text):
        return
    with st.container(horizontal=True, wrap=False, gap="small", vertical_alignment="center",
                      key=f"aiui_foot_{n}"):
        if line:
            st.caption(line, help=tip, width="content")
        if text:
            _component()(key=f"aiui_copy_{n}", data={"copy": text}, width="content")
