"""User mode / admin mode: the rules, the hub's gating and the page gates.

Everything runs headless (AppTest) with the login patched or in dev mode; no
Google session, no Firestore, no gateway is contacted — the hub only reads
environment and session state.

    .venv/bin/python -m pytest python/tests/test_ui_mode.py -q
"""
import os
import sys

import pytest
from streamlit.testing.v1 import AppTest

HERE = os.path.dirname(os.path.abspath(__file__))
PY = os.path.dirname(HERE)
sys.path.insert(0, PY)

import session_cache          # noqa: E402
import session_store          # noqa: E402
import ui_mode                # noqa: E402

HUB = os.path.join(PY, "hub.py")
ACCOUNT_APP = os.path.join(PY, "account", "app_account.py")

VISITOR = "visitor@x.example"


@pytest.fixture
def dev_env(no_live_rigs, monkeypatch):
    """Dev mode on — the only login that works without Google — and no owners
    list, so the toggle belongs to dev mode alone."""
    monkeypatch.setenv("AIUI_DEV_LOCAL", "1")
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", "127.0.0.1")
    monkeypatch.delenv("AIUI_DEV_EMAIL", raising=False)
    monkeypatch.delenv("AIUI_OWNERS", raising=False)
    # the Account page lists chats: no store here, and none left cached
    monkeypatch.setattr(session_store, "firestore", None)
    session_cache.fs_client.clear()
    session_cache.invalidate()
    for var in ("K_SERVICE", "K_REVISION", "AIUI_GATEWAY_URL", "AIUI_GATEWAY_KEY",
                "AIUI_GATEWAY_ADMIN_URL", "AIUI_GATEWAY_ADMIN_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    yield monkeypatch


def signed_in_as(monkeypatch, email):
    """Patch the one gate every page uses, so a test can be any visitor."""
    monkeypatch.setattr(session_store, "require_login",
                        lambda cfg, title=None, **kw: email)


def run(path, **kwargs):
    at = AppTest.from_file(path, default_timeout=60, **kwargs)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def page_links(at):
    """The cards of the page."""
    return [str(p.label) for p in at.main.page_link]


def side_links(at):
    return [str(p.label) for p in at.sidebar.page_link]


# --- the rules ----------------------------------------------------------------

def test_owners_are_parsed_and_matched_case_insensitively(dev_env):
    dev_env.setenv("AIUI_OWNERS", f' {VISITOR} , Boss@Y.Example ')
    assert ui_mode.owners() == {VISITOR, "boss@y.example"}
    assert ui_mode.may_toggle(VISITOR)
    assert ui_mode.may_toggle("BOSS@Y.EXAMPLE")
    dev_env.delenv("AIUI_DEV_LOCAL")     # without the dev flag, only the list
    assert not ui_mode.may_toggle("someone@else.example")


def test_may_toggle_is_dev_mode_or_owners(dev_env):
    assert ui_mode.may_toggle(VISITOR)               # the dev fixture is on
    dev_env.delenv("AIUI_DEV_LOCAL")
    assert not ui_mode.may_toggle(VISITOR)           # neither flag nor owner
    dev_env.setenv("AIUI_OWNERS", VISITOR)
    assert ui_mode.may_toggle(VISITOR)


def test_a_new_session_is_user_mode(dev_env):
    def page():
        import streamlit as st
        import ui_mode
        st.text(ui_mode.current())
        st.text(str(ui_mode.is_admin("dev@example.invalid")))
    at = AppTest.from_function(page).run()
    assert not at.exception
    assert at.session_state.get(ui_mode.MODE_KEY) is None
    assert [t.value for t in at.text] == ["user", "False"]


def test_a_session_claiming_admin_without_the_right_is_user(dev_env):
    dev_env.delenv("AIUI_DEV_LOCAL")                 # no dev mode, no owners
    def page():
        import streamlit as st
        import ui_mode
        st.session_state[ui_mode.MODE_KEY] = True    # as if someone set it
        st.text(ui_mode.current())
        st.text(str(ui_mode.is_admin("visitor@x.example")))
    at = AppTest.from_function(page).run()
    assert not at.exception
    assert [t.value for t in at.text] == ["admin", "False"]


# --- the hub ------------------------------------------------------------------

def test_hub_in_user_mode_lists_chat_only(dev_env):
    at = run(HUB)
    assert page_links(at) == ["Open Chat", "Account"]
    # the sidebar's own links, under the app's name, are the same pages, Account last
    assert side_links(at) == ["Home", "Chat", "Agents", "Account"]
    assert [at.sidebar[i].type for i in sorted(at.sidebar.children)[1:5]] == ["page_link"] * 4
    assert at.sidebar.toggle, "dev mode may toggle"       # the toggle is there
    assert at.sidebar.toggle[0].value is False


def test_hub_in_user_mode_lists_chat_and_api_keys_when_the_gateway_is_on(dev_env):
    """API keys are no longer an admin-mode page: in user mode the hub offers
    them (a link of the Account card) whenever gateway mode is on and the admin API is
    configured."""
    dev_env.setenv("AIUI_GATEWAY_URL", "http://127.0.0.1:9/v1")
    dev_env.setenv("AIUI_GATEWAY_ADMIN_URL", "http://127.0.0.1:9")
    dev_env.setenv("AIUI_GATEWAY_ADMIN_TOKEN", "a-token-not-real")
    at = run(HUB)
    assert page_links(at) == ["Open Chat", "API keys", "Account"]
    # ... and without the admin variables the page has nothing to answer with
    dev_env.delenv("AIUI_GATEWAY_ADMIN_TOKEN")
    at = run(HUB)
    assert page_links(at) == ["Open Chat", "Account"]


def test_the_hub_has_the_same_pages_in_admin_mode(dev_env):
    at = run(HUB)
    at.sidebar.toggle[0].set_value(True)
    at.run()
    assert page_links(at) == ["Open Chat", "Account"]
    assert side_links(at) == ["Home", "Chat", "Agents", "Account"]
    assert at.session_state[ui_mode.MODE_KEY] is True
    # ...and back off again
    at.sidebar.toggle[0].set_value(False)
    at.run()
    assert page_links(at) == ["Open Chat", "Account"]


def test_hub_hides_the_toggle_from_a_visitor(dev_env):
    dev_env.delenv("AIUI_DEV_LOCAL")
    signed_in_as(dev_env, VISITOR)
    at = run(HUB)
    assert not at.sidebar.toggle
    assert page_links(at) == ["Open Chat", "Account"]


def test_hub_shows_the_toggle_to_an_owner_and_it_works(dev_env):
    dev_env.delenv("AIUI_DEV_LOCAL")
    dev_env.setenv("AIUI_OWNERS", VISITOR)
    signed_in_as(dev_env, VISITOR)
    at = run(HUB)
    assert at.sidebar.toggle
    at.sidebar.toggle[0].set_value(True)
    at.run()
    assert ui_mode.MODE_KEY in at.session_state and not at.exception
    assert at.session_state[ui_mode.MODE_KEY] is True


# --- the API keys section is not admin-only -------------------------------------

def test_api_keys_work_in_user_mode_for_any_signed_in_user(dev_env):
    """With gateway mode on and the admin API configured, a visitor who never
    saw the toggle gets the page — and the subject is the session's address."""
    dev_env.delenv("AIUI_DEV_LOCAL")
    signed_in_as(dev_env, VISITOR)
    dev_env.setenv("AIUI_GATEWAY_URL", "http://127.0.0.1:9/v1")
    dev_env.setenv("AIUI_GATEWAY_ADMIN_URL", "http://127.0.0.1:9")
    dev_env.setenv("AIUI_GATEWAY_ADMIN_TOKEN", "a-token-not-real")
    at = run(ACCOUNT_APP)
    assert not any("admin-mode page" in i.value for i in at.info)
    assert any(VISITOR in str(c.value) for c in at.caption), [c.value for c in at.caption]


def test_api_keys_stay_out_of_the_way_without_gateway_mode(dev_env):
    """The dev fixture has no gateway variables: the section renders
    nothing at all outside gateway mode, user mode or admin."""
    at = run(ACCOUNT_APP)
    assert "API keys" not in [s.value for s in at.subheader]
    assert not any("every key below" in c.value for c in at.caption)
    assert len(at.main.get("divider")) == 4, "an empty section left its line behind"
    assert len(at.sidebar.get("divider")) == 1      # the one over "Signed in"