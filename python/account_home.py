"""The account on the Home page: who is signed in, what they used today, and the way to their API keys."""
import time

import streamlit as st

import gateway_admin
import theme

PAGE = "account/app_account.py"     # as the hub names it
SECTION = "section"                 # in its address: the section to bring into view
API_KEYS = {SECTION: "api-keys"}
_KEPT_KEY, _KEPT_S = "_home_usage", 60


def _usage(user) -> str:
    """Today's tokens, asked for once a minute: Home does not wait for the gateway each time it is drawn."""
    kept = st.session_state.get(_KEPT_KEY)
    if not kept or kept[0] != user or time.monotonic() - kept[1] > _KEPT_S:
        row, err = gateway_admin.person_usage(user, timeout=gateway_admin.SEND_TIMEOUT)
        said = "Today's usage could not be read." if err is not None else \
            gateway_admin.today_line(row) if row else "Nothing used yet."
        kept = st.session_state[_KEPT_KEY] = (user, time.monotonic(), said)
    return kept[2]


def section(cfg, user) -> None:
    with theme.home_card("Account"):
        st.text(f"Signed in as {user}")
        with_keys = gateway_admin.available(cfg)
        if with_keys:
            st.caption(_usage(user))
            # a part of the Account page: it has no page of its own
            st.page_link(PAGE, label="API keys", icon=":material/key:", width="stretch", query_params=API_KEYS)
        st.page_link(PAGE, label="Account", icon=":material/arrow_forward:", width="stretch")
