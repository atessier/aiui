"""API keys — the Account page's section for the gateway's customer keys.

`render()` is called by `app_account.py`, for any signed-in user — user mode
included. It is a gateway-mode section: outside gateway mode it renders nothing
at all, and with gateway mode on but no admin variables it says `API keys are
not available here` and nothing else.

The one thing this section never does is take a subject from the user. The address
the admin API is asked about is the one the page got from
`session_store.require_login()` — the signed-in Google account, or the fixed dev user — and nothing
else: no text field, no query parameter, no session key. A key made here belongs
to that address and a revoke is sent with it, so one user cannot see or kill
another's key even by editing the URL.

A new key value stays on the screen until its owner clicks "I've saved it",
whatever else they click. For that long it is in this browser session's
`st.session_state`, in the server's memory (UNSAVED_KEY); then it is dropped. It is
never logged, never stored, never sent anywhere but from the admin API that issued
it. Reload the tab and it is gone, which is why no idle pause may do that.
"""
import html

import streamlit as st

import gateway_admin
import idle
import rig_gateway
import times

APP_ID = "keys"

# What the confirm step is waiting on: a key_id, never a key value.
CONFIRM_KEY = f"{APP_ID}_confirm_revoke"

# How the last action turned out, carried over one rerun so the page can say so
# after it has redrawn itself. A key_id and a sentence — nothing secret.
RESULT_KEY = f"{APP_ID}_result"

# New keys not yet said to be saved: [{"id", "key", "subject"}], oldest first.
UNSAVED_KEY = f"{APP_ID}_unsaved"


def hold_unsaved():
    """No idle pause on any page while a new key waits to be saved: a pause
    ends the session, and the key with it."""
    if st.session_state.get(UNSAVED_KEY):
        idle.hold()


def saved(key_id):
    st.session_state[UNSAVED_KEY] = [k for k in st.session_state.get(UNSAVED_KEY, [])
                                     if k["id"] != key_id]


def show_unsaved(subject):
    """Every new key of this address that is still to be saved."""
    hold_unsaved()
    model = st.session_state.get(rig_gateway.MODEL_KEY)
    for new in st.session_state.get(UNSAVED_KEY, []):
        if new["subject"] != subject:
            continue
        kid, key = new["id"], new["key"]
        st.success(f"Key **{kid}** created. Copy it now: **once you leave or reload this "
                   f"site it cannot be shown again**; only a hash is stored.")
        st.code(key, language=None)
        st.markdown("##### curl")
        st.code(gateway_admin.curl_snippet(key, model), language="bash")
        st.markdown("##### Python")
        st.code(gateway_admin.python_snippet(key, model), language="python")
        st.button("I've saved it", key=f"{APP_ID}_saved_{kid}", type="primary",
                  on_click=saved, args=(kid,))


def refresh(subject, keys_slot, usage_slot):
    """Read this subject's keys and usage from the admin API and draw them."""
    keys, err = gateway_admin.list_keys(subject)
    with keys_slot:
        st.markdown("#### Your keys")
        if err is not None:
            st.error(f"{err}")
            st.caption("No keys are shown — the key service did not answer.")
        elif keys:
            st.markdown(gateway_admin.md_table(*gateway_admin.keys_table(keys)), unsafe_allow_html=True)
        else:
            st.caption("No keys yet — make the first one below.")

    # Your chat usage. Two readings of the same /admin/usage answer:
    #
    #   * the person's own window — what the apps that carried this address
    #     spent against them and what their own keys spent, and how much of
    #     today's token limit that has used (person_usage, no end_user, so a
    #     key's lines are counted too);
    #   * the per-key table under it, filtered by end_user: the log lines
    #     logged under this signed-in address (the X-Rig-End-User header aiui
    #     sends on every gateway call) — of every status, tokens only from the
    #     requests that succeeded.
    #
    # The two are separate calls on purpose: the table answers "which key",
    # the lines answer "what has this person spent, and from where".
    window, werr = gateway_admin.person_usage(subject)
    usage, uerr = gateway_admin.usage(subject, end_user=subject)
    with usage_slot:
        st.markdown("#### Your chat usage (last 7 days)")
        if werr is not None:
            st.error(f"{werr}")
        elif window:
            for line in gateway_admin.usage_summary(window):
                st.caption(line)
            st.caption(gateway_admin.today_line(window))
        if uerr is not None:
            st.error(f"{uerr}")
        elif usage:
            st.caption(f"A day of the count ends at {times.day_ends()}, when the daily limit "
                       "starts again. Every request counts; tokens only from those that succeeded.")
            st.markdown(gateway_admin.md_table(*gateway_admin.usage_table(usage)), unsafe_allow_html=True)
        elif not window:
            st.caption("No usage recorded yet.")

    draw_revoke(subject, [k for k in keys if gateway_admin.status_label(k) == "active"])


def draw_revoke(subject, active):
    """One Revoke button per active key. The confirm step is what deletes."""
    revoke_slot = st.container()
    with revoke_slot:
        st.markdown("#### Revoke")
        pending = st.session_state.get(CONFIRM_KEY)
        if pending:
            st.warning(f"Revoke key **{pending}**? It stops working immediately "
                       f"and cannot be restored.")
            yes, no = st.columns([1, 5])
            if yes.button("Yes, revoke", key="keys_confirm_yes", type="primary"):
                st.session_state.pop(CONFIRM_KEY, None)
                ok, err = gateway_admin.revoke_key(subject, pending)
                st.session_state[RESULT_KEY] = (
                    "ok" if ok else "error",
                    f"{pending} is revoked — anything using it is refused now." if ok
                    else f"Could not revoke {pending}: {err}")
                st.rerun()
            if no.button("Cancel", key="keys_confirm_no"):
                st.session_state.pop(CONFIRM_KEY, None)
                st.rerun()
            return
        if not active:
            st.caption("Nothing to revoke.")
            return
        for key in active:
            kid = str(key.get("key_id"))
            row, button = st.columns([5, 1])
            row.markdown(f"Key **{kid}** · {html.escape(str(key.get('label') or 'no label'))} · created "
                         f"{gateway_admin.fmt_when(key.get('created'))}", unsafe_allow_html=True)
            if button.button("Revoke", key=f"keys_ask_{kid}"):
                st.session_state[CONFIRM_KEY] = kid
                st.rerun()


def make_key(subject):
    st.markdown("#### Make a key")
    st.text_input("Label", placeholder="e.g. laptop, phone, script", key=f"{APP_ID}_new_label")
    if st.button("Create key", key=f"{APP_ID}_create", type="primary"):
        label = str(st.session_state.get(f"{APP_ID}_new_label") or "").strip()
        view, key, err = gateway_admin.create_key(subject, label)
        if err is not None:
            if getattr(err, "code", "") == "too_many_keys":
                st.error(f"{err} You already hold the maximum number of keys — "
                         f"revoke one below to make room.")
            else:
                st.error(f"{err}")
        elif key:
            st.session_state[UNSAVED_KEY] = st.session_state.get(UNSAVED_KEY, []) + [
                {"id": str(view.get("key_id")), "key": key, "subject": subject}]
    show_unsaved(subject)


def render(subject, cfg) -> bool:
    """The section, for the signed-in address and no other. False when there
    is nothing to show: outside gateway mode there are no customer keys."""
    if not rig_gateway.enabled(cfg):
        return False
    st.subheader("API keys", anchor="api-keys")
    if not gateway_admin.configured(cfg):
        st.markdown(gateway_admin.NOTICE)
        return True
    st.caption(f"Signed in as **{subject}** — every key below belongs to "
               f"this address.")

    _outcome = st.session_state.pop(RESULT_KEY, None)
    if _outcome:
        (st.success if _outcome[0] == "ok" else st.error)(_outcome[1])

    # Containers, not empties: a placeholder keeps only its last write, and each
    # of these holds a heading, a line and a table. They are filled by refresh(),
    # which runs after any action so the page always shows what the admin API
    # says now.
    keys_slot = st.container()
    usage_slot = st.container()
    make_key(subject)
    refresh(subject, keys_slot, usage_slot)
    return True
