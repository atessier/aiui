"""The saved chats in the sidebar of the Chat page: open, pin, delete.

A row is the chat's name with two small buttons. Deleting asks once, in the
row's place, before anything is deleted.
"""
import streamlit as st

import attachments
import session_cache
import theme


def render(cfg, client, app, user, chats, forget):
    """Draw the listed `chats`. `forget()` clears the page's own state when the
    chat it shows is the one deleted."""
    pinned, others = session_cache.by_pin(chats)
    # A long list scrolls in its own box, so what is under it stays near.
    box = st.container(border=False, gap="xxsmall",
                       height=theme.LIST_HEIGHT if len(chats) > 8 else "content")
    with box:
        for heading, some in (("pinned", pinned), ("recent", others)):
            if some:
                theme.section(heading)
            for chat in some:
                if st.session_state.get(f"{app}_ask_delete") == chat["id"]:
                    _ask(cfg, client, app, user, chat, forget)
                else:
                    _row(client, app, user, chat)


def _again(app, problem=None, ask=None):
    """Draw the page afresh: with what went wrong, if anything did, and with
    the question before a delete for `ask` only."""
    st.session_state[f"{app}_problem"] = problem
    st.session_state[f"{app}_ask_delete"] = ask
    st.rerun()


def _line(app, chat):
    shown = st.session_state.get(f"{app}_session_id") == chat["id"]
    return st.container(horizontal=True, wrap=False, gap=None, vertical_alignment="center",
                        key=f"aiui_{'shown' if shown else 'row'}_{chat['id']}")


def _row(client, app, user, chat):
    sid = chat["id"]
    with _line(app, chat):
        if st.button(chat["title"], key=f"{app}_open_{sid}", width="stretch", wrap=False,
                     type="tertiary", disabled=not chat["readable"]):
            _again(app, session_cache.open_chat(client, app, user, sid))
        if st.button("", key=f"{app}_pin_{sid}", type="tertiary", **session_cache.pin_look(chat)):
            _again(app, session_cache.toggle_pin(client, user, chat))
        if st.button("", icon=":material/delete:", key=f"{app}_del_{sid}", type="tertiary",
                     help="Delete this session"):
            _again(app, ask=sid)


def _ask(cfg, client, app, user, chat, forget):
    sid = chat["id"]
    with _line(app, chat):
        st.markdown("Delete?", width="stretch", help=chat["title"])
        if st.button("Delete", key=f"{app}_del_yes_{sid}", type="tertiary"):
            gone = attachments.delete_chat(cfg, client, app, user, sid)
            session_cache.invalidate()
            if not gone.errors and st.session_state.get(f"{app}_session_id") == sid:
                forget()
            _again(app, gone.problem())
        if st.button("Keep", key=f"{app}_del_no_{sid}", type="tertiary"):
            _again(app)
