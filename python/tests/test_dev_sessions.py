"""Local sessions in dev mode (userfix part 6): AIUI_GCP_PROJECT + ADC.

Firestore is mocked throughout — no test here reaches a real project, a real
credential chain or ~/.config. What is checked:

  * dev mode builds the client with Application Default Credentials
    (`firestore.Client(project=…)`, never `from_service_account_info`) and the
    project from AIUI_GCP_PROJECT, falling back to config.json's gcp_project;
  * outside dev mode the default is ADC too (GCP_PROJECT env var, falling
    back to config.json's gcp_project), and the service-account secret path
    runs only when secret_service_account is explicitly set;
  * without a project the message stays the one it has always been;
  * without credentials the error surfaces — and the Chat page says, in one
    extra line under "Sessions disabled", which command to run.
"""
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from conftest import name_backend
from test_session_cache import use_owner_key

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import dev_local          # noqa: E402
import llm_backend        # noqa: E402
import session_store      # noqa: E402


# --- the mocked Firestore -------------------------------------------------------

class FakeFirestoreModule:
    """Stands in for `google.cloud.firestore`: records how a client was built.

    `fail` is raised by every construction (the missing-credentials case);
    `sa_calls` records the service-account path separately, so a test can say
    dev mode never took it.
    """

    def __init__(self, fail=None):
        self.calls = []          # kwargs of every Client(...) construction
        self.sa_calls = []       # kwargs of every from_service_account_info(...)
        self.fail = fail
        outer = self

        class Client:
            def __init__(self, **kwargs):
                outer.calls.append(kwargs)
                if outer.fail is not None:
                    raise outer.fail

            @staticmethod
            def from_service_account_info(info, project=None):
                outer.sa_calls.append({"project": project, "info": info})
                return ("service-account client", project)   # recorded, not built

        self.Client = Client


@pytest.fixture
def dev_env(monkeypatch):
    """Dev mode on and legitimate: loopback address, no Cloud Run vars."""
    monkeypatch.setenv("AIUI_DEV_LOCAL", "1")
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", "127.0.0.1")
    for var in ("K_SERVICE", "K_REVISION", "AIUI_GCP_PROJECT", "GCP_PROJECT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("AIUI_DEV_EMAIL", raising=False)
    assert dev_local.enabled(), "the dev fixture must be a legitimate dev mode"


@pytest.fixture
def no_secret_reads(monkeypatch):
    """get_service_account must not run in dev mode: it reads Secret Manager."""
    def _boom(cfg):
        raise AssertionError("dev mode must not read the service-account secret")
    monkeypatch.setattr(session_store, "get_service_account", _boom)


# --- get_client, mocked Firestore ------------------------------------------------

def test_dev_mode_uses_adc_and_the_env_project(dev_env, monkeypatch, no_secret_reads):
    fake = FakeFirestoreModule()
    monkeypatch.setattr(session_store, "firestore", fake)
    monkeypatch.setenv("AIUI_GCP_PROJECT", "dev-proj-123")
    client, err = session_store.get_client({})
    assert err is None and client is not None
    assert fake.calls == [{"project": "dev-proj-123"}]   # Client(project=…) only
    assert fake.sa_calls == []                           # never the secret path


def test_config_project_is_the_fallback(dev_env, monkeypatch, no_secret_reads):
    fake = FakeFirestoreModule()
    monkeypatch.setattr(session_store, "firestore", fake)
    client, err = session_store.get_client({"gcp_project": "cfg-proj"})
    assert err is None and client is not None
    assert fake.calls == [{"project": "cfg-proj"}]


def test_the_env_project_wins_over_config(dev_env, monkeypatch, no_secret_reads):
    fake = FakeFirestoreModule()
    monkeypatch.setattr(session_store, "firestore", fake)
    monkeypatch.setenv("AIUI_GCP_PROJECT", "env-proj")
    _c, err = session_store.get_client({"gcp_project": "cfg-proj"})
    assert err is None
    assert fake.calls == [{"project": "env-proj"}]


def test_without_a_project_the_message_is_the_old_one(dev_env, monkeypatch, no_secret_reads):
    fake = FakeFirestoreModule()
    monkeypatch.setattr(session_store, "firestore", fake)
    client, err = session_store.get_client({})
    assert client is None
    assert err == "gcp_project not set in config.json"   # unchanged, to the letter
    assert fake.calls == []


def test_missing_credentials_surface_their_error(dev_env, monkeypatch, no_secret_reads):
    fake = FakeFirestoreModule(fail=RuntimeError(
        "The Application Default Credentials are not available."))
    monkeypatch.setattr(session_store, "firestore", fake)
    monkeypatch.setenv("AIUI_GCP_PROJECT", "dev-proj-123")
    client, err = session_store.get_client({})
    assert client is None
    assert "Application Default Credentials" in err      # the real cause, not hidden


def _boom_sa(cfg):
    raise AssertionError("the default path must not read the service-account secret")


def test_outside_dev_mode_the_default_is_adc(monkeypatch):
    """No secret_service_account: the client is built from ADC with the
    GCP_PROJECT env var winning over config.json's gcp_project, and the
    legacy secret path is never touched (on the deployed revision that read
    is a 403 — the secret does not exist there)."""
    monkeypatch.delenv("AIUI_DEV_LOCAL", raising=False)
    monkeypatch.delenv("SECRET_SERVICE_ACCOUNT", raising=False)
    monkeypatch.setenv("GCP_PROJECT", "cloud-run-proj")
    fake = FakeFirestoreModule()
    monkeypatch.setattr(session_store, "firestore", fake)
    monkeypatch.setattr(session_store, "get_service_account", _boom_sa)
    client, err = session_store.get_client({"gcp_project": "cfg-proj"})
    assert err is None and client is not None
    assert fake.calls == [{"project": "cloud-run-proj"}]
    assert fake.sa_calls == []


def test_outside_dev_mode_adc_falls_back_to_config_project(monkeypatch):
    monkeypatch.delenv("AIUI_DEV_LOCAL", raising=False)
    monkeypatch.delenv("SECRET_SERVICE_ACCOUNT", raising=False)
    monkeypatch.delenv("GCP_PROJECT", raising=False)
    fake = FakeFirestoreModule()
    monkeypatch.setattr(session_store, "firestore", fake)
    monkeypatch.setattr(session_store, "get_service_account", _boom_sa)
    client, err = session_store.get_client({"gcp_project": "cfg-proj"})
    assert err is None and client is not None
    assert fake.calls == [{"project": "cfg-proj"}]
    assert fake.sa_calls == []


def test_outside_dev_mode_no_project_names_the_env(monkeypatch):
    monkeypatch.delenv("AIUI_DEV_LOCAL", raising=False)
    monkeypatch.delenv("SECRET_SERVICE_ACCOUNT", raising=False)
    monkeypatch.delenv("GCP_PROJECT", raising=False)
    fake = FakeFirestoreModule()
    monkeypatch.setattr(session_store, "firestore", fake)
    monkeypatch.setattr(session_store, "get_service_account", _boom_sa)
    client, err = session_store.get_client({})
    assert client is None
    assert "GCP_PROJECT" in err and "gcp_project" in err


def test_the_service_account_path_is_opt_in(monkeypatch):
    """secret_service_account explicitly named: the legacy path runs —
    from_service_account_info with the secret's project."""
    monkeypatch.delenv("AIUI_DEV_LOCAL", raising=False)
    monkeypatch.delenv("SECRET_SERVICE_ACCOUNT", raising=False)
    fake = FakeFirestoreModule()
    monkeypatch.setattr(session_store, "firestore", fake)
    monkeypatch.setattr(session_store, "get_service_account",
                        lambda cfg: ({"type": "service_account"}, "sa-proj", None))
    client, err = session_store.get_client(
        {"secret_service_account": "FIREBASE_SERVICE_ACCOUNT"})
    assert err is None and client is not None
    assert fake.sa_calls == [{"project": "sa-proj", "info": {"type": "service_account"}}]
    assert fake.calls == []


# --- the page says which command to run ------------------------------------------

class Backend(BaseHTTPRequestHandler):
    """A keyless mock backend: /v1/models answers one model, nothing else."""

    def log_message(self, *a):
        pass

    def do_GET(self):
        raw = json.dumps({"object": "list",
                          "data": [{"id": "mock-model", "object": "model"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture
def chat_page(no_live_rigs, unlocked, monkeypatch, dev_env):
    """The Chat page against a mock backend and a Firestore that has no
    credentials: every probe and every client construction stays in-process."""
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Backend)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/v1"
    name_backend(monkeypatch, url)
    for var in ("RIG_SWITCH_URL", "RIG_SWITCH_TOKEN",
                "RIG_SWITCH_OWNERS", "AIUI_GATEWAY_URL"):
        monkeypatch.delenv(var, raising=False)
    fake = FakeFirestoreModule(fail=RuntimeError(
        "The Application Default Credentials are not available."))
    monkeypatch.setattr(session_store, "firestore", fake)
    llm_backend.invalidate_all()
    # get_fs_client() is a no-arg st.cache_resource: its cache is process-wide,
    # so without this one page test would see the next one's cached client
    import streamlit as st
    st.cache_resource.clear()
    yield url
    st.cache_resource.clear()
    llm_backend.invalidate_all()
    srv.shutdown()
    srv.server_close()


def test_the_page_keeps_the_message_and_adds_the_command(chat_page):
    from streamlit.testing.v1 import AppTest
    app = str(Path(__file__).resolve().parent.parent / "chat" / "app_chat.py")
    at = AppTest.from_file(app, default_timeout=60)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    captions = [str(c.value) for c in at.caption]
    # the message it has always been …
    assert any(c.startswith("Sessions disabled — ") for c in captions), captions
    # … plus the one line that says which command to run
    hint = [c for c in captions if "gcloud auth application-default login" in c]
    assert hint, captions
    assert "AIUI_GCP_PROJECT" in hint[0]


def test_the_page_lists_sessions_when_the_project_is_set(chat_page, monkeypatch):
    """AIUI_GCP_PROJECT set and the mocked Firestore answers: the Sessions
    section renders the (empty) list instead of the disabled message, and the
    client was built with the project — via ADC, never the secret path."""
    monkeypatch.setenv("AIUI_GCP_PROJECT", "dev-proj-123")
    use_owner_key(monkeypatch)

    class Snap:
        exists = False

        def to_dict(self):
            return {}

    class Document:
        def get(self):
            return Snap()

        def set(self, *a, **k):
            return None

        def delete(self):
            return None

    class Collection:
        def where(self, *a, **k):
            return self

        def limit(self, n):
            return self

        def stream(self):
            return []

        def document(self, name):
            return Document()

    class Client:
        def collection(self, name):
            return Collection()

    fake = FakeFirestoreModule()

    def _adc_client(**kwargs):
        fake.calls.append(kwargs)          # recorded like the real fake's
        return Client()

    fake.Client = _adc_client
    fake.FieldFilter = lambda field, op, value: (field, op, value)
    monkeypatch.setattr(session_store, "firestore", fake)
    llm_backend.invalidate_all()

    from streamlit.testing.v1 import AppTest
    app = str(Path(__file__).resolve().parent.parent / "chat" / "app_chat.py")
    at = AppTest.from_file(app, default_timeout=60)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    captions = [str(c.value) for c in at.caption]
    assert not any(c.startswith("Sessions disabled") for c in captions), captions
    assert not any("gcloud auth" in c for c in captions), captions
    assert any("New chat" in str(b.label) for b in at.button)
    # built with the project from the environment, through ADC only
    assert fake.calls == [{"project": "dev-proj-123"}]
    assert fake.sa_calls == []