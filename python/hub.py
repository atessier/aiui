"""AI UI hub — sign in once, then pick an app.

Runs the Streamlit apps as pages of a single server, so there is one Google
login and one OAuth redirect_uri to register:

    streamlit run python/hub.py     # or: ./start.sh hub

    /home    launcher (this page)
    /chat    python/chat/app_chat.py
    /agents  python/agents/app_agents.py           (deal finder agents)
    /account python/account/app_account.py         (any signed-in user; API keys in gateway mode)
    /keys    the old address of the API keys: goes to that section of /account

Each page re-checks the login itself, so opening /chat directly is still gated.
Home has a card for the chats, the agents and the account.
"""

import os
import sys

import streamlit as st

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import access
import account_home
import agents_browser
import agents_home
import agents_store
import idle
import session_cache
import session_store
import theme
import times
import ui_mode
import unlock
import vault
from account import api_keys

_cfg = session_store.load_config(os.path.dirname(os.path.abspath(__file__)))

st.set_page_config(page_title=theme.TITLE, page_icon=theme.ICON, layout="wide")
st.session_state["_hub_page_config"] = True  # tells pages not to call set_page_config
theme.apply()

ACCOUNT = "account/app_account.py"
AGENTS = "agents/app_agents.py"
CHAT = "chat/app_chat.py"


def old_keys_page():
    """/keys was a page of its own; bookmarks and links to it still work."""
    st.switch_page(ACCOUNT, query_params=account_home.API_KEYS)


def chat_card():
    with theme.home_card("Chat"):
        st.html('<div class="aiui-app"><p>Talk to your AI models. Attach images or documents and ask about them.</p>'
                '<small>streaming · vision · attachments · saved sessions</small></div>')
        st.page_link(CHAT, label="Open Chat", icon=":material/arrow_forward:", width="stretch")


def home():
    st.title("AI UI")
    st.markdown("Choose an app. Your chat sessions are saved.")
    with st.container(key="aiui_home"):         # a row of three, or one a row on a phone (theme.css)
        chat, agents, account = st.columns(3, gap="medium")
    with chat:
        chat_card()
    with agents:
        agents_home.section(_store if vault.is_open(USER_EMAIL) else None, USER_EMAIL, agents_store.keys(_agents_cfg))
    with account:
        account_home.section(_cfg, USER_EMAIL)

    with st.sidebar:
        # Also here: the Chat page stops before its sidebar when no machine answers.
        access.render_users(_cfg, USER_EMAIL)


home_page = st.Page(home, title="Home", url_path="home", icon=":material/home:", default=True)
chat_page = st.Page(CHAT, title="Chat", url_path="chat", icon=":material/chat:")
agents_page = st.Page(AGENTS, title="Agents", url_path="agents", icon=":material/search_insights:")
account_page = st.Page(ACCOUNT, title="Account", url_path="account", icon=":material/person:")

# Before anybody is asked to sign in or for their key: a page that was asked for by its address is
# forgotten by Streamlit in a run that does not name it. The sidebar draws the links itself: the
# app's name at the top, the pages right under it, and who is signed in at the very bottom
# (ui_mode.render_foot).
page = st.navigation([home_page, chat_page, agents_page, account_page,
                      st.Page(old_keys_page, title="API keys", url_path="keys",
                              visibility="hidden")], position="hidden")

idle.restore_mode()     # a resume link may reopen a tab that was in admin mode
with idle.watch(only_if_stopped=True):      # a forgotten sign-in page is an open tab too
    api_keys.hold_unsaved()
    USER_EMAIL = session_store.require_login(_cfg, hub=True)
    unlock.require_unlocked(USER_EMAIL, hub=True)

# Where the chats and the agents are: the chat page's own settings, as in unlock.py.
_agents_cfg = session_store.load_config(unlock._CHAT_DIR)
_store, _ = session_cache.fs_client(_agents_cfg)
agents_browser.give_key(_store, USER_EMAIL)
times.settle(_store, USER_EMAIL)

with st.sidebar:
    theme.brand()
    for link in (home_page, chat_page, agents_page, account_page):
        new = agents_store.unread(_store, USER_EMAIL) if link is agents_page and _store \
            and vault.is_open(USER_EMAIL) else 0
        st.page_link(link, label=f"{link.title} :primary-badge[{new}]" if new else None)
access.render_waiting(_cfg, USER_EMAIL)
with idle.watch():      # pauses the tab after AIUI_IDLE_MINUTES without a user action
    api_keys.hold_unsaved()
    try:
        page.run()
    finally:            # also under a page that stopped early (no gateway, no key)
        with st.sidebar:
            ui_mode.render_foot(USER_EMAIL)
