"""The Account page's "Encryption key": its state, Lock, a lost key, another key.

Drawn only in an unlocked session; the work is unlock.py's.
"""
import streamlit as st

import session_cache
import times
import unlock
import vault


def render(user, cfg) -> bool:
    """Draw the section. False, and nothing drawn, without encryption (no store)."""
    if not vault.is_open(user):
        return False
    st.subheader("Encryption key")
    client, _ = session_cache.fs_client(cfg)
    if unlock.changing_key(client, user):
        return True
    made = times.tagged(vault.record_for(user).get("created_at"), "")
    st.markdown("Your chats are encrypted and unlocked in this tab."
                + (f" Your key was made {made}." if made else ""), unsafe_allow_html=True)
    both = st.container(horizontal=True, gap="small")
    if both.button("Lock", key="account_lock",
                   help="Close your chats here until you give your encryption key again."):
        unlock.lock()
    both.button("Change key", key="account_change_key", on_click=unlock.ask_to_change,
                help="Get a new key, if you have the current one. Your chats stay as they "
                     "are, and the old key stops working.")
    unlock.lost_key(cfg, client, user, "This tab is still unlocked: before you start over, "
                                       "[download all your chats](#your-chats). The key cannot "
                                       "be changed without the current one.")
    return True
