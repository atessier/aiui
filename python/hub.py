"""AI UI hub — sign in once, then pick an app.

Runs the Streamlit apps as pages of a single server, so there is one Google
login and one OAuth redirect_uri to register:

    streamlit run python/hub.py     # or: ./start.sh hub

    /home    launcher (this page)
    /chat    python/chat/app_chat.py
    /account python/account/app_account.py         (any signed-in user; API keys in gateway mode)
    /keys    the old address of the API keys: goes to /account

Each page re-checks the login itself, so opening /chat directly is still gated.
The hub lists Chat and, when the gateway's admin API can answer, API keys.
"""

import json
import os
import sys

import streamlit as st

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import access
import gateway_admin
import idle
import session_store
import theme
import ui_mode
import unlock
from account import api_keys

_cfg = session_store.load_config(os.path.dirname(os.path.abspath(__file__)))

st.set_page_config(page_title=theme.TITLE, page_icon=theme.ICON, layout="wide")
st.session_state["_hub_page_config"] = True  # tells pages not to call set_page_config
theme.apply()

idle.restore_mode()     # a resume link may reopen a tab that was in admin mode
with idle.watch(only_if_stopped=True):      # a forgotten sign-in page is an open tab too
    api_keys.hold_unsaved()
    USER_EMAIL = session_store.require_login(_cfg, hub=True)
    unlock.require_unlocked(USER_EMAIL, hub=True)

ACCOUNT = "account/app_account.py"

APPS = [
    {
        "path": "chat/app_chat.py",
        "url_path": "chat",
        "title": "Chat",
        "icon": ":material/chat:",
        "desc": "Talk to your AI models. Attach images or documents and ask about them.",
        "meta": "streaming · vision · attachments · saved sessions",
    },
]

# API keys belong to every signed-in user in gateway mode: a key made here is
# owned by the session's own address and nothing else. They are a section of the
# Account page, so this card has no page of its own (no url_path). Offered
# whenever the mode can serve it and the admin API can answer; the section
# re-checks both.
if gateway_admin.available(_cfg):
    APPS.append({
        "path": ACCOUNT,
        "title": "API keys",
        "desc": "Make, look at and revoke the gateway keys your own scripts use.",
        "meta": "your keys only · shown once · usage per day",
    })


def old_keys_page():
    """/keys was a page of its own; bookmarks and links to it still work."""
    st.switch_page(ACCOUNT)


def home():
    st.title("AI UI")
    st.markdown("Choose an app. Your chat sessions are saved.")

    for col, app in zip(st.columns(len(APPS), gap="large"), APPS):
        with col, st.container(border=True, key=f"aiui_card_{app['title'].replace(' ', '_')}"):
            st.html(
                f'<div class="aiui-app"><h2>{app["title"]}</h2><p>{app["desc"]}</p>'
                f'<small>{app["meta"]}</small></div>'
            )
            st.page_link(app["path"], label=f"Open {app['title']}", icon=":material/arrow_forward:",
                         width="stretch")

    with st.sidebar:
        # Also here: the Chat page stops before its sidebar when no machine answers.
        access.render_users(_cfg, USER_EMAIL)


home_page = st.Page(home, title="Home", url_path="home", icon=":material/home:", default=True)
app_pages = [st.Page(app["path"], title=app["title"], url_path=app["url_path"],
                     icon=app["icon"]) for app in APPS if "url_path" in app]
# Not an app to choose, so it has no card of its own on the home page.
account_page = st.Page(ACCOUNT, title="Account", url_path="account", icon=":material/person:")

# The sidebar draws the links itself: the app's name at the top, the pages
# right under it, and who is signed in at the very bottom (ui_mode.render_foot).
page = st.navigation([home_page, *app_pages, account_page,
                      st.Page(old_keys_page, title="API keys", url_path="keys",
                              visibility="hidden")], position="hidden")
with st.sidebar:
    theme.brand()
    for link in (home_page, *app_pages, account_page):
        st.page_link(link)
access.render_waiting(_cfg, USER_EMAIL)
with idle.watch():      # pauses the tab after AIUI_IDLE_MINUTES without a user action
    api_keys.hold_unsaved()
    try:
        page.run()
    finally:            # also under a page that stopped early (no gateway, no key)
        with st.sidebar:
            ui_mode.render_foot(USER_EMAIL)
