"""Live UI tests for the apps, run headless through streamlit's AppTest.

Skipped unless AIUI_LIVE=1: these talk to the real Strata server on
http://127.0.0.1:8096/v1 (keyless, loopback) and need pillow/PIL installed.
They also require dev mode to be legitimate — AIUI_DEV_LOCAL=1 with the
Streamlit address pinned to 127.0.0.1 and no Cloud Run env vars — which the
autouse fixture sets for every test.

    AIUI_LIVE=1 .venv/bin/python -m pytest python/tests/test_ui_local.py -v
"""

import io
import os

import pytest

import dev_local
import llm_backend
from streamlit.testing.v1 import AppTest

pytestmark = pytest.mark.skipif(
    os.environ.get("AIUI_LIVE") != "1",
    reason="live UI tests need AIUI_LIVE=1 and Strata on 127.0.0.1:8096",
)

PYDIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHAT_APP = os.path.join(PYDIR, "chat", "app_chat.py")
MODEL = "qwen4-35b-a3b-ud-q4_k_xl"

RUN_TIMEOUT = 240  # seconds; a cold prefill on the rig can be slow


@pytest.fixture(autouse=True)
def dev_env(monkeypatch):
    """Dev mode on, Cloud Run vars off, no stale keys or overrides leaking in."""
    monkeypatch.setenv("AIUI_DEV_LOCAL", "1")
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", "127.0.0.1")
    monkeypatch.delenv("AIUI_DEV_EMAIL", raising=False)   # the default identity
    for var in ("K_SERVICE", "K_REVISION",
                "STRATA_API_KEY", "QWEN_API_KEY", "RIG2_API_KEY",
                "LLM_BACKENDS", "LLM_PROXY", "MODEL", "SERPER_KEY",
                "GCP_PROJECT", "ALLOWED_MODELS", "GCS_BUCKET",
                # Keep the owners-only rig-switch button out of the live UI
                # tests unless a test asks for it explicitly.
                "RIG_SWITCH_URL", "RIG_SWITCH_TOKEN", "RIG_SWITCH_OWNERS",
                "RIG_SWITCH_TEST_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("LLM_BACKENDS",
                       '[{"label": "strata-local", "url": "http://127.0.0.1:8096/v1"}]')
    llm_backend._cache.update(key=None, backends=None, backend=None, err=None, at=0.0)
    llm_backend._status_cache.update(key=None, rows=None, at=0.0)


def run_app(script):
    at = AppTest.from_file(script)
    at.run(timeout=RUN_TIMEOUT)
    assert not at.exception, [e.value for e in at.exception]
    return at


def captions(at):
    return [c.value for c in at.caption]


# --- (a)+(b)+(c): round trip, backend label, model dropdown -----------------

def test_chat_roundtrip_with_dev_banner_and_strata_local():
    at = run_app(CHAT_APP)

    # Red dev banner on the page.
    assert any("DEV MODE: no login" in m.value for m in at.markdown), \
        [m.value for m in at.markdown]

    # strata-local was picked and is shown as the backend.
    assert any("strata-local" in c for c in captions(at)), captions(at)
    assert not at.error, [e.value for e in at.error]

    # The backend picker lists strata-local first (first healthy in dev);
    # the model dropdown offers the live Strata model, preselected.
    sb_backends = next((s for s in at.selectbox if s.label == "Server"), None)
    assert sb_backends is not None, [s.label for s in at.selectbox]
    assert sb_backends.value == "strata-local", sb_backends.value
    sb = next((s for s in at.selectbox if s.label == "Model"), None)
    assert sb is not None, [s.label for s in at.selectbox]
    assert sb.value == MODEL
    assert MODEL in sb.options

    # Signed in as the fixed dev user, no Google session.
    assert any(dev_local.DEFAULT_DEV_EMAIL in c for c in captions(at)), captions(at)

    # One chat turn against the real server.
    at.chat_input[0].set_value("Reply with exactly: OK")
    at.run(timeout=RUN_TIMEOUT)
    assert not at.exception, [e.value for e in at.exception]
    assert not at.error, [e.value for e in at.error]

    messages = at.session_state["chat_messages"]
    assert [m["role"] for m in messages] == ["user", "assistant"]
    assert "ok" in messages[-1]["content"].lower(), messages[-1]["content"]


# --- (d): attached image gets a description ----------------------------------

def test_attached_image_gets_a_description():
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (220, 30, 30)).save(buf, format="PNG")
    png = buf.getvalue()

    at = run_app(CHAT_APP)
    at.chat_input[0].upload("red.png", png, "image/png")
    at.chat_input[0].set_value("What do you see in the attached image? One short sentence.")
    at.run(timeout=RUN_TIMEOUT)

    assert not at.exception, [e.value for e in at.exception]
    assert not at.error, [e.value for e in at.error]
    messages = at.session_state["chat_messages"]
    assert messages[-1]["role"] == "assistant"
    assert messages[-1]["content"].strip(), "empty reply to image"
    # The image was actually attached to the user turn, not silently dropped.
    assert messages[0].get("attachments"), messages[0]


# --- (e): sessions-disabled notice ------------------------------------------

def test_chat_page_sessions_disabled_notice():
    at = run_app(CHAT_APP)
    assert any("Sessions disabled" in c for c in captions(at)), captions(at)