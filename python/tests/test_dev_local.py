"""Tests for dev_local.py — the AIUI_DEV_LOCAL=1 login bypass and its guards.

Proves the refusal conditions (K_SERVICE set, Streamlit address not 127.0.0.1,
an AIUI_DEV_EMAIL rig-gateway would refuse) and the enabled path (the dev
identity + red banner via AppTest).
"""

import pytest
from streamlit.testing.v1 import AppTest

import dev_local
import gateway_rules


DEV_SCRIPT = """
import streamlit as st
import session_store
email = session_store.require_login({})
st.write("EMAIL:" + email)
"""


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """Start every test with no dev flag, no Cloud Run vars, no address, no
    identity override."""
    monkeypatch.delenv(dev_local.FLAG, raising=False)
    monkeypatch.delenv(dev_local.EMAIL_FLAG, raising=False)
    monkeypatch.delenv("K_SERVICE", raising=False)
    monkeypatch.delenv("K_REVISION", raising=False)
    monkeypatch.delenv("STREAMLIT_SERVER_ADDRESS", raising=False)


def run_dev_script():
    """Run the one-line require_login app under AppTest."""
    at = AppTest.from_string(DEV_SCRIPT)
    at.run()
    return at


# --- refusal conditions ------------------------------------------------------

# --- the dev identity (AIUI_DEV_EMAIL) ---------------------------------------

def test_the_default_identity_is_one_the_gateway_accepts(monkeypatch):
    """dev@example.invalid: a real-shaped address on the reserved .invalid TLD,
    and it passes rig-gateway's own `check_subject` — the rule dev mode is
    held to, read from the gateway when this machine has it."""
    monkeypatch.delenv("AIUI_DEV_EMAIL", raising=False)
    assert dev_local.DEFAULT_DEV_EMAIL == "dev@example.invalid"
    assert dev_local.dev_email() == "dev@example.invalid"
    assert gateway_rules.refuses(dev_local.DEFAULT_DEV_EMAIL) is None
    assert gateway_rules.check_subject(dev_local.DEFAULT_DEV_EMAIL) == "dev@example.invalid"


def test_dev_email_override_is_used(monkeypatch):
    monkeypatch.setenv("AIUI_DEV_EMAIL", "  me@example.invalid  ")
    assert dev_local.dev_email() == "me@example.invalid"


def test_a_blank_dev_email_falls_back_to_the_default(monkeypatch):
    monkeypatch.setenv("AIUI_DEV_EMAIL", "   ")
    assert dev_local.dev_email() == dev_local.DEFAULT_DEV_EMAIL


@pytest.mark.parametrize("bad", ["dev@localhost", "not-an-address", "a@b", "a@b.c",
                                 "a b@example.invalid", "@example.invalid", "x" * 201 + "@e.invalid"])
def test_refuses_to_start_on_an_identity_the_gateway_would_refuse(monkeypatch, bad):
    """The gateway refuses these (`check_subject`), so dev mode refuses to
    start rather than sign someone in under an address that owns no key. A
    blank AIUI_DEV_EMAIL is not among them: it is no override at all, and the
    default identity is used instead (tested above)."""
    monkeypatch.setenv("AIUI_DEV_EMAIL", bad)
    monkeypatch.setenv("AIUI_DEV_LOCAL", "1")
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", dev_local.LOOPBACK)
    assert gateway_rules.refuses(bad) is not None, bad      # the gateway says no
    reasons = dev_local.refusal_reasons()
    assert any("AIUI_DEV_EMAIL" in r for r in reasons), reasons
    at = run_dev_script()
    assert len(at.exception) == 1, [e.value for e in at.exception]
    assert "AIUI_DEV_EMAIL" in at.exception[0].value
    assert "rig-gateway refuses" in at.exception[0].value


def test_a_bad_identity_does_not_stop_a_real_login(monkeypatch):
    """The check guards dev mode only: with AIUI_DEV_LOCAL unset the flag is
    off and nothing about AIUI_DEV_EMAIL is looked at."""
    monkeypatch.setenv("AIUI_DEV_EMAIL", "dev@localhost")
    assert not dev_local.flag_set()
    assert dev_local.enabled() is False       # flag off -> not in dev mode
    at = run_dev_script()
    assert not any("AIUI_DEV_EMAIL" in e.value for e in at.exception)


# --- refusal conditions ------------------------------------------------------

def test_refuses_when_kservice_set(monkeypatch):
    monkeypatch.setenv(dev_local.FLAG, "1")
    monkeypatch.setenv("K_SERVICE", "aiui")
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", dev_local.LOOPBACK)
    assert any("K_SERVICE" in r for r in dev_local.refusal_reasons())
    at = run_dev_script()
    assert len(at.exception) == 1
    assert "K_SERVICE" in at.exception[0].value
    assert "refused" in at.exception[0].value


def test_refuses_when_krevision_set(monkeypatch):
    monkeypatch.setenv(dev_local.FLAG, "1")
    monkeypatch.setenv("K_REVISION", "aiui-00042")
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", dev_local.LOOPBACK)
    at = run_dev_script()
    assert len(at.exception) == 1
    assert "K_REVISION" in at.exception[0].value


def test_refuses_when_address_not_loopback(monkeypatch):
    monkeypatch.setenv(dev_local.FLAG, "1")
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", "0.0.0.0")
    at = run_dev_script()
    assert len(at.exception) == 1
    assert "127.0.0.1" in at.exception[0].value
    assert "0.0.0.0" in at.exception[0].value


def test_refuses_when_address_unknown(monkeypatch):
    """No --server.address at all: unknown is not loopback, so refuse."""
    monkeypatch.setenv(dev_local.FLAG, "1")
    at = run_dev_script()
    assert len(at.exception) == 1


# --- server_address precedence: the option wins over the env var -------------

def _patch_server_address_option(monkeypatch, value):
    """Pretend st.get_option("server.address") returns `value` (not None)."""
    import streamlit as st
    monkeypatch.setattr(
        st, "get_option",
        lambda key: value if key == "server.address" else None,
    )


def test_option_refuses_even_when_env_says_loopback(monkeypatch):
    """Env says 127.0.0.1 but the real option says 0.0.0.0 → must refuse."""
    monkeypatch.setenv(dev_local.FLAG, "1")
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", dev_local.LOOPBACK)
    _patch_server_address_option(monkeypatch, "0.0.0.0")
    assert dev_local.server_address() == "0.0.0.0"  # option wins, no fallback
    reasons = dev_local.refusal_reasons()
    assert any("0.0.0.0" in r and "127.0.0.1" in r for r in reasons)
    assert not dev_local.enabled()
    with pytest.raises(RuntimeError):
        dev_local.check_or_raise()


@pytest.mark.parametrize("bad_option", ["", "0.0.0.0", "::"])
def test_refuses_on_empty_or_wildcard_option(monkeypatch, bad_option):
    """An option that is present but empty / 0.0.0.0 / :: is refused —
    it must not fall back to a loopback env var."""
    monkeypatch.setenv(dev_local.FLAG, "1")
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", dev_local.LOOPBACK)
    _patch_server_address_option(monkeypatch, bad_option)
    assert dev_local.server_address() == bad_option
    assert not dev_local.enabled()
    assert len(dev_local.refusal_reasons()) == 1  # only the address reason


# --- enabled path ----------------------------------------------------------

def test_dev_login_returns_fixed_user_with_banner(monkeypatch):
    monkeypatch.setenv(dev_local.FLAG, "1")
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", dev_local.LOOPBACK)
    at = run_dev_script()
    assert not at.exception, [e.value for e in at.exception]
    texts = [m.value for m in at.markdown]
    assert any("EMAIL:" + dev_local.DEFAULT_DEV_EMAIL in t for t in texts)
    banner = [t for t in texts if "DEV MODE: no login" in t]
    assert banner, texts
    assert "#c0392b" in banner[0]  # red background


def test_flag_unset_keeps_normal_auth_path(monkeypatch):
    """Without the flag, require_login must not take the dev branch."""
    assert not dev_local.flag_set()
    assert not dev_local.enabled()
    # Normal path needs auth config; it stops the script instead of raising.
    at = run_dev_script()
    assert not any("AIUI_DEV_LOCAL" in e.value for e in at.exception)


def test_check_or_raise_noop_without_flag():
    dev_local.check_or_raise()  # must not raise
