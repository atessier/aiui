"""The gateway's own field rules — one definition aiui borrows, never re-invents.

A customer key belongs to a *subject*: an email address, checked by rig-gateway
with `check_subject()` (and a label with `check_label()`). Two places here need
to agree with that check rather than guess at it:

* **dev mode** (`dev_local.py`) signs in as `AIUI_DEV_EMAIL`, and refuses to
  start when that address is one the gateway would turn away — an identity it
  would refuse cannot own a key, so a key made under it would be dead on
  arrival and the page would only find out later.
* **the mock admin API** (`python/tests/test_keys_page.py`) validates its
  subjects and labels the same way, so a test can send what the real gateway
  refuses and see the message the real gateway sends.

The rule is *read*, not copied, whenever the gateway is on this machine:
`load_gateway()` imports `gateway.py` from a `rig-gateway` folder beside this
repository (or `AIUI_RIG_GATEWAY_DIR`) and this module binds to its functions. When that file
is not there — the Cloud Run image, where the gateway is another service on
another machine — the verbatim copies at the bottom of this file are used and
`SOURCE` says `"copy"`. `python/tests/test_gateway_rules.py` runs both paths
against each other on a table of addresses, so a copy that drifts fails a test
instead of silently disagreeing with the gateway.

Streamlit is never imported here, and nothing is read from the environment
except `AIUI_RIG_GATEWAY_DIR`.
"""
from __future__ import annotations

import importlib.util
import os
import re

ENV_GATEWAY_DIR = "AIUI_RIG_GATEWAY_DIR"

# What the real admin API checks, by name, so the mock cannot forget one.
RULES = ("check_subject", "check_label")


def gateway_dir() -> str:
    """Where rig-gateway's source lives on this machine."""
    here = os.path.dirname(os.path.abspath(__file__))
    return os.environ.get(ENV_GATEWAY_DIR, "").strip() or os.path.normpath(
        os.path.join(here, "..", "..", "..", "rig-gateway"))


def gateway_file(path: str | None = None) -> str:
    """The gateway's single-file source."""
    return os.path.join(path or gateway_dir(), "gateway.py")


def load_gateway(path: str | None = None):
    """rig-gateway's `gateway.py` as a module, or None when it is not here.

    Any problem — no such file, an import of its own that this environment
    cannot satisfy — means None: the copies below are then used, and dev mode
    still checks addresses. A module that fails to load is never half-bound.
    """
    target = gateway_file(path)
    if not os.path.isfile(target):
        return None
    try:
        spec = importlib.util.spec_from_file_location("_aiui_rig_gateway_source", target)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    except Exception:
        return None
    return module if all(callable(getattr(module, name, None)) for name in RULES) else None


# --- the verbatim copies (gateway.py:745, 751-765) ---------------------------
# Copied character for character, docstrings included, so that
# `inspect.getsource()` of a copy equals the gateway's own. Kept at module
# level under the same names the gateway gives them.

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")


def copied_check_subject(value) -> str:
    """An email address, validated. Raises ValueError on anything else."""
    text = str(value or "").strip()
    if not EMAIL_RE.match(text) or len(text) > 200:
        raise ValueError(f"subject must be an email address, got {value!r}")
    return text


def copied_check_label(value) -> str:
    text = str(value or "").strip()
    if len(text) > 120:
        raise ValueError("label must be 120 characters or fewer")
    if any(ord(c) < 32 for c in text):
        raise ValueError("label must not hold control characters")
    return text


_gw = load_gateway()

#: `"import"` when this machine has rig-gateway and its rule was read from it,
#: `"copy"` when the verbatim copies above are doing the work.
SOURCE = "import" if _gw is not None else "copy"

#: The rule in force, by name — the gateway's functions, or the copies.
check_subject = getattr(_gw, "check_subject", copied_check_subject)
check_label = getattr(_gw, "check_label", copied_check_label)

#: The gateway's own pattern, as text, whichever branch is in use.
EMAIL_PATTERN = _gw.EMAIL_RE.pattern if _gw is not None else EMAIL_RE.pattern


def refuses(value) -> str | None:
    """The gateway's message for an address it would turn away, or None when it
    would take it. Never raises: a refusal is an answer here, not an error."""
    try:
        check_subject(value)
    except ValueError as e:
        return str(e)
    return None


def label_problem(value) -> str | None:
    """The gateway's message for a label it would turn away, or None."""
    try:
        check_label(value)
    except ValueError as e:
        return str(e)
    return None