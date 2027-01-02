"""The look of the hub that a Streamlit theme option cannot give.

The colours, fonts and radii are theme options (.streamlit/config.toml); the rest
is one small CSS file, static/theme.css. `apply()` puts it in the page, once per
run: hub.py calls it for every page, and a page run on its own calls it itself.

The small pieces both chat pages draw in that look are here too. Every value that
comes from a catalogue, a model or a page is escaped.
"""
from html import escape
from pathlib import Path

import streamlit as st

import version
from rig_gateway import short_count

LIST_HEIGHT = 420      # px: about eight chats, for a list that is longer
STATIC = Path(__file__).parent / "static"
CSS = STATIC / "theme.css"
TITLE = "aiui"                 # the browser tab, on every page
ICON = STATIC / "icon.svg"     # and its icon: "a"


def apply():
    st.html(CSS)


def brand():
    """The app's name, at the top of the sidebar and of a gate."""
    st.html('<div class="aiui-brand">aiui</div>')


def gate():
    """The card of a screen in front of the app: sign-in, a request for access,
    the encryption key. The app's name is at its top."""
    card = st.container(border=True, width=440, key="aiui_gate")
    with card:
        brand()
    return card


def save_or_cancel(save_key, cancel_key, on_cancel, on_save=None):
    """The end of a rename form: Save, and Cancel right beside it. Returns whether it was
    Save. Enter presses the first button of a form, so Save has to stay the first."""
    line = st.container(horizontal=True, gap="small")
    saved = line.form_submit_button("Save", key=save_key, type="primary", on_click=on_save)
    line.form_submit_button("Cancel", key=cancel_key, shortcut="Esc", help="Cancel (Esc)",
                            on_click=on_cancel)
    return saved


def section(name):
    """A small label over a part of the sidebar: "RECENT"."""
    with st.container(key=f"aiui_section_{name}"):
        st.caption(name.upper())


def version_line(place):
    """Which version runs, as a technical line. `place` keeps the two of a page apart."""
    with st.container(key=f"aiui_version_{place}"):
        st.caption(version.LINE)


def fold(name):
    """A part of the sidebar that is closed until it is asked for, with the
    same label."""
    with st.container(key=f"aiui_fold_{name}"):
        return st.expander(name.upper())


def message(role, n):
    """The n-th message of a chat, as a place to write in: a label column, then
    the text. Our own and not st.chat_message(), which always draws an avatar."""
    line = st.container(horizontal=True, wrap=False, gap="small", key=f"aiui_message_{n}")
    who = "you" if role == "user" else "ai"
    line.html(f'<div class="aiui-who aiui-{who}">{who}</div>', width=32)
    return line.container(width="stretch")


def _dot(state):
    return f'<i class="aiui-dot aiui-{escape(state)}"></i>'


def model_chip(label, machine="", state="off"):
    """The header's chip: a status dot, the model, its machine."""
    tag = f"<b>{escape(machine)}</b>" if machine else ""
    st.html(f'<span class="aiui-chip">{_dot(state)} <span>{escape(label)}</span> {tag}</span>',
            width="content")


def machine_cards(cards):
    """One small card per machine (rig_gateway.machine_cards)."""
    if cards:
        box = st.container(gap="xxsmall")
        with box:
            section("machines")
        box.html("".join(f'<div class="aiui-card">{_dot(c["state"])} <b>{escape(c["name"])}</b> '
                        f'<span>{escape(c["text"])}</span></div>' for c in cards))


FOUND_SHOWN = 8         # chips of pages that were not opened; the rest is a number


def source_chips(read, found=()):
    """The pages an answer read, "[1] host read", and those that were only in search
    results, "host · snippet": those have no number to be cited by."""
    chips = [f'<span class="aiui-chip">[{n}] {escape(h)} <b>read</b></span>'
             for n, h in enumerate(read, 1)]
    chips += [f'<span class="aiui-chip aiui-found">{escape(h)} · snippet</span>'
              for h in found[:FOUND_SHOWN]]
    if len(found) > FOUND_SHOWN:
        chips.append('<span class="aiui-chip aiui-found">'
                     f'+{len(found) - FOUND_SHOWN} · snippet</span>')
    if chips:
        st.html('<div class="aiui-chips">' + "".join(chips) + "</div>")


def context_meter(used, limit, colour):
    """"used / max" beside a thin bar; None is a number nobody gave."""
    share = (used or 0) / limit if limit else 0
    used, limit = (short_count(n) if n is not None else "–" for n in (used, limit))
    st.markdown(
        f'<div class="aiui-meter">{used} / {limit}'
        f'<div><i style="background:{colour};width:{min(share * 100, 100):.1f}%"></i></div></div>',
        unsafe_allow_html=True, width="stretch")


def home_card(name):
    """A card of the Home page, as high as the others of its row."""
    card = st.container(border=True, key=f"aiui_card_{name}", height="stretch")
    card.html(f'<div class="aiui-app"><h2>{name}</h2></div>')
    return card
