"""The AI notice of the Chat page, under its input.

One line, one place. The other pages show nothing an
AI wrote, so they do not carry it.
"""
import streamlit as st

FOOTER_TEXT = ("AI-generated content may be inaccurate. "
               "Please verify important information.")


def input_slots():
    """Lay out the bottom of a chat page: where its chat input goes, room under
    it (the Chat page's context meter), and the notice. Returns the first two.
    Called before the input is drawn, so the notice stays when the page stops
    halfway through a turn."""
    entry, under = st.bottom.container(), st.bottom.container()
    with st.bottom.container(key="ai_notice"):
        st.caption(FOOTER_TEXT)
    return entry, under
