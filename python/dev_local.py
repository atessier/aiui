"""Local dev mode — opt-in, loopback-only login bypass (AIUI_DEV_LOCAL=1).

For running the apps on a dev machine without Google
sign-in and without any key material:

  * session_store.require_login() returns `AIUI_DEV_EMAIL` (default
    `dev@example.invalid`) instead of checking st.user, and shows a red
    "DEV MODE: no login" banner.

The mode is honoured ONLY when all of these hold:

  * AIUI_DEV_LOCAL is set to a truthy value ("1"),
  * K_SERVICE and K_REVISION are both unset — Cloud Run sets them in every
    deployed revision, so their presence means "not a dev machine",
  * the Streamlit server address is exactly 127.0.0.1,
  * AIUI_DEV_EMAIL passes the same email check rig-gateway makes
    (`gateway_rules.check_subject`) — the signed-in address is the subject of
    every gateway key the keys page creates, so an address the gateway would
    refuse cannot be signed in as, however the mode was started.

If the flag is set but a condition fails, require_login() raises a
RuntimeError at startup — it never silently falls back to real auth, and
dev mode never leaks onto a deployed or network-exposed server.

Nothing here reads any secret.

Streamlit is imported lazily (and only inside server_address()) so this
module stays usable from streamlit-free contexts, matching llm_backend's
discipline.
"""

import os

import gateway_rules

FLAG = "AIUI_DEV_LOCAL"
LOOPBACK = "127.0.0.1"

# The Firestore project dev mode stores local sessions in. `AIUI_GCP_PROJECT`
# overrides config.json's `gcp_project` for a dev-mode session; with neither,
# sessions stay disabled and the page says which command to run.
PROJECT_ENV = "AIUI_GCP_PROJECT"

# The identity dev mode signs in as. `AIUI_DEV_EMAIL` overrides it; the default
# is a real-shaped address on the reserved .invalid TLD (RFC 2606: no mail
# server will ever accept it), so a key made under it can never belong to a
# real person's inbox. It is checked with the gateway's own rule before dev mode
# will start at all.
EMAIL_FLAG = "AIUI_DEV_EMAIL"
DEFAULT_DEV_EMAIL = "dev@example.invalid"


def flag_set():
    """True when AIUI_DEV_LOCAL is set to a truthy value."""
    return os.environ.get(FLAG, "").strip().lower() not in ("", "0", "false", "no")


def server_address():
    """The address the Streamlit server binds to, or "" when unknown.

    Prefers the live ``server.address`` option — what a real
    `streamlit run --server.address X` actually binds, and the only
    trustworthy source. Falls back to the STREAMLIT_SERVER_ADDRESS env var
    only when the option is None, which is the AppTest case
    (streamlit.testing.v1.AppTest reports None regardless of the CLI flag).
    An option that is present but empty is NOT a fallback trigger: it means
    "no address", and an unknown address is refused like any other.
    """
    try:
        import streamlit as st
        opt = st.get_option("server.address")
        if opt is not None:
            return str(opt).strip()
    except Exception:
        pass
    return os.environ.get("STREAMLIT_SERVER_ADDRESS", "").strip()


def dev_email():
    """The address dev mode signs in as: AIUI_DEV_EMAIL, or the default."""
    return os.environ.get(EMAIL_FLAG, "").strip() or DEFAULT_DEV_EMAIL


def email_problem():
    """The gateway's own refusal of the dev identity, or None when it would
    take it. One rule, read from rig-gateway when this machine has it
    (`gateway_rules`), so dev mode and the gateway never disagree."""
    return gateway_rules.refuses(dev_email())


def refusal_reasons():
    """Why dev mode must not run, given AIUI_DEV_LOCAL is set. Empty = OK."""
    reasons = []
    for var in ("K_SERVICE", "K_REVISION"):
        if os.environ.get(var, "").strip():
            reasons.append(f"{var} is set (deployed Cloud Run environment)")
    addr = server_address()
    if addr != LOOPBACK:
        reasons.append(
            f"Streamlit address is {addr or '(unknown)'}, not {LOOPBACK} — "
            "dev mode skips login, so it may only run on loopback"
        )
    problem = email_problem()
    if problem:
        reasons.append(
            f"{EMAIL_FLAG} is {dev_email()!r}, which rig-gateway refuses: {problem}. "
            "The signed-in address is the owner of every gateway key this app "
            "creates, so dev mode will not sign in as one"
        )
    return reasons


def enabled():
    """True when the flag is set AND every condition holds."""
    return flag_set() and not refusal_reasons()


def check_or_raise():
    """Raise RuntimeError when the flag is set but dev mode is not allowed."""
    if not flag_set():
        return
    reasons = refusal_reasons()
    if reasons:
        raise RuntimeError(
            f"{FLAG}=1 is refused: " + "; ".join(reasons)
            + ". Dev mode requires the Streamlit address to be 127.0.0.1, no "
            "Cloud Run environment variables, and an " + EMAIL_FLAG + " that "
            "rig-gateway would accept; unset AIUI_DEV_LOCAL, set a valid "
            + EMAIL_FLAG + ", or run `streamlit run ... --server.address 127.0.0.1`."
        )