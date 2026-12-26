"""Deployment default: Application Default Credentials only, no secret read.

On Cloud Run the runtime service account (aihub-run@<project>) is granted
roles/datastore.user and objectAdmin on the attachments bucket, so
get_client()/get_bucket() build from ADC with the GCP_PROJECT env
var (cloudbuild.yaml passes it; Cloud Run also sets GOOGLE_CLOUD_PROJECT,
which load_config() maps onto cfg["gcp_project"]).

The legacy service-account-JSON path (the FIREBASE_SERVICE_ACCOUNT secret of
the old two-project design) runs only when SECRET_SERVICE_ACCOUNT explicitly
names it — the deployment project has no such secret, and the old code's
unconditional read of it failed with 403.

Firestore and Secret Manager are faked throughout: no test reaches the
network or reads a real secret.
"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import session_store      # noqa: E402


# --- fakes ---------------------------------------------------------------------

class FakeFirestoreModule:
    """Stands in for the firestore module: records Client(project=…) and
    Client.from_service_account_info(…) calls. No network, no credentials."""

    def __init__(self):
        self.clients = []        # projects passed to Client()
        self.sa_calls = []       # (info, project) passed to the legacy path
        outer = self

        def Client(project=None):
            outer.clients.append(project)
            return ("fs-client", project)

        def from_sa(info, project=None):
            outer.sa_calls.append((info, project))
            return ("fs-sa-client", project)

        Client.from_service_account_info = from_sa
        self.Client = Client


class FakeStorageModule:
    """Stands in for the storage module: records Client(project=…) and
    .bucket(name) calls."""

    def __init__(self):
        self.clients = []        # projects passed to Client()
        self.buckets = []        # bucket names requested
        self.sa_calls = []       # (info, project) passed to the legacy path
        outer = self

        class Client:
            def __init__(self, project=None):
                outer.clients.append(project)
                self.project = project

            def bucket(self, name):
                outer.buckets.append(name)
                return ("bucket", self.project, name)

        def from_sa(info, project=None):
            outer.sa_calls.append((info, project))
            return Client(project)

        Client.from_service_account_info = staticmethod(from_sa)
        self.Client = Client


def _no_secret_reads(monkeypatch):
    """Trap get_service_account: the default path must never call it."""
    def boom(cfg):
        raise AssertionError("default path must not read the service-account secret")
    monkeypatch.setattr(session_store, "get_service_account", boom)


@pytest.fixture
def cloud_run_env(monkeypatch):
    """The deployment shape: Cloud Run vars, no dev mode, no opt-in."""
    for var in ("AIUI_DEV_LOCAL", "AIUI_GCP_PROJECT", "SECRET_SERVICE_ACCOUNT"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("K_SERVICE", "aihub")
    monkeypatch.setenv("K_REVISION", "aihub-00001-test")
    monkeypatch.setenv("GCP_PROJECT", "example-dev")


# --- get_client ----------------------------------------------------------------

def test_get_client_builds_from_adc_with_the_gcp_project(cloud_run_env, monkeypatch):
    fs = FakeFirestoreModule()
    monkeypatch.setattr(session_store, "firestore", fs)
    _no_secret_reads(monkeypatch)
    client, err = session_store.get_client({})
    assert err is None and client == ("fs-client", "example-dev")
    assert fs.clients == ["example-dev"]     # the (default) database's project
    assert fs.sa_calls == []


def test_gcp_project_env_wins_over_config(cloud_run_env, monkeypatch):
    fs = FakeFirestoreModule()
    monkeypatch.setattr(session_store, "firestore", fs)
    _no_secret_reads(monkeypatch)
    client, err = session_store.get_client({"gcp_project": "some-other-project"})
    assert err is None
    assert fs.clients == ["example-dev"]


def test_config_project_is_the_fallback(cloud_run_env, monkeypatch):
    """No GCP_PROJECT env (e.g. load_config already folded GOOGLE_CLOUD_PROJECT
    into cfg["gcp_project"]): the config value is used."""
    monkeypatch.delenv("GCP_PROJECT")
    fs = FakeFirestoreModule()
    monkeypatch.setattr(session_store, "firestore", fs)
    _no_secret_reads(monkeypatch)
    client, err = session_store.get_client({"gcp_project": "example-dev"})
    assert err is None
    assert fs.clients == ["example-dev"]


def test_no_project_anywhere_says_which_env_to_set(cloud_run_env, monkeypatch):
    monkeypatch.delenv("GCP_PROJECT")
    fs = FakeFirestoreModule()
    monkeypatch.setattr(session_store, "firestore", fs)
    _no_secret_reads(monkeypatch)
    client, err = session_store.get_client({})
    assert client is None
    assert "GCP_PROJECT" in err and "gcp_project" in err


# --- get_bucket ----------------------------------------------------------------

def test_get_bucket_builds_from_adc(cloud_run_env, monkeypatch):
    st = FakeStorageModule()
    monkeypatch.setattr(session_store, "storage", st)
    _no_secret_reads(monkeypatch)
    bucket, err = session_store.get_bucket({"gcs_bucket": "example-dev-attachments"})
    assert err is None
    assert st.clients == ["example-dev"]
    assert st.buckets == ["example-dev-attachments"]
    assert bucket == ("bucket", "example-dev", "example-dev-attachments")
    assert st.sa_calls == []


def test_no_bucket_configured_is_not_an_error(cloud_run_env, monkeypatch):
    st = FakeStorageModule()
    monkeypatch.setattr(session_store, "storage", st)
    _no_secret_reads(monkeypatch)
    bucket, err = session_store.get_bucket({})
    assert bucket is None and err == ""
    assert st.clients == []


# --- the legacy path stays opt-in ----------------------------------------------

def test_secret_service_account_env_optes_into_the_legacy_path(monkeypatch, cloud_run_env):
    """SECRET_SERVICE_ACCOUNT (mapped by load_config's ENV_OVERRIDES) makes
    get_client read the named secret instead of building from ADC."""
    monkeypatch.setenv("SECRET_SERVICE_ACCOUNT", "FIREBASE_SERVICE_ACCOUNT")
    cfg = session_store.load_config(str(Path(__file__).resolve().parent))
    assert cfg.get("secret_service_account") == "FIREBASE_SERVICE_ACCOUNT"

    fs = FakeFirestoreModule()
    monkeypatch.setattr(session_store, "firestore", fs)
    monkeypatch.setattr(
        session_store, "get_service_account",
        lambda cfg: ({"type": "service_account", "project_id": "data-proj"},
                     "data-proj", None))
    client, err = session_store.get_client(cfg)
    assert err is None
    assert fs.sa_calls == [({"type": "service_account", "project_id": "data-proj"},
                            "data-proj")]
    assert fs.clients == []                     # ADC not used on the opt-in path


def test_without_the_opt_in_no_secret_is_read(monkeypatch, cloud_run_env):
    """The default cfg (no secret_service_account anywhere) never reaches
    get_service_account — this is the 403 the old code hit on deploy."""
    monkeypatch.delenv("SECRET_SERVICE_ACCOUNT", raising=False)
    cfg = session_store.load_config(str(Path(__file__).resolve().parent))
    assert not session_store._sa_secret_optin(cfg)
    fs = FakeFirestoreModule()
    monkeypatch.setattr(session_store, "firestore", fs)
    _no_secret_reads(monkeypatch)
    client, err = session_store.get_client(cfg)
    assert err is None
    assert fs.clients == ["example-dev"]