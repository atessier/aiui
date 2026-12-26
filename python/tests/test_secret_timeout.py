"""Tests for the credential deadline in session_store._access_secret.

Measured before the fix: a hub with no usable Google credentials spent ~13 s
in the Secret Manager client build / RPC before get_client() returned an
error. The fix wraps the whole lookup in a CRED_TIMEOUT_S deadline and
remembers failures for a short window, so a rerun fails fast instead of
starting another hanging thread.
"""
from __future__ import annotations

import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import session_store                                     # noqa: E402


class _FakeSecretManager:
    """Stands in for google.cloud.secretmanager. mode: ok | hang | error."""

    def __init__(self, mode, value="s3cret"):
        self.mode = mode
        self.value = value
        self.built = 0
        self.requested = []

    def SecretManagerServiceClient(self):
        self.built += 1
        outer = self

        class _Client:
            def access_secret_version(self, request):
                outer.requested.append(request.get("name", ""))
                if outer.mode == "hang":
                    threading.Event().wait()        # never returns
                if outer.mode == "error":
                    raise RuntimeError("boom")

                class _Payload:
                    data = outer.value.encode()

                class _Resp:
                    payload = _Payload()

                return _Resp()

        return _Client()


@pytest.fixture
def clean_cache():
    session_store._cred_failures.clear()
    yield
    session_store._cred_failures.clear()


def test_a_hanging_lookup_gives_up_within_the_deadline(clean_cache, monkeypatch):
    fake = _FakeSecretManager("hang")
    monkeypatch.setattr(session_store, "secretmanager", fake)
    t0 = time.monotonic()
    with pytest.raises(RuntimeError) as ei:
        session_store._access_secret("proj", "the-secret")
    elapsed = time.monotonic() - t0
    assert session_store.CRED_TIMEOUT_S <= elapsed < session_store.CRED_TIMEOUT_S + 2
    assert "the-secret" in str(ei.value) and "proj" in str(ei.value)
    assert "3 s" in str(ei.value) or f"{session_store.CRED_TIMEOUT_S:.0f} s" in str(ei.value)


def test_a_remembered_failure_fails_fast(clean_cache, monkeypatch):
    fake = _FakeSecretManager("hang")
    monkeypatch.setattr(session_store, "secretmanager", fake)
    with pytest.raises(RuntimeError):
        session_store._access_secret("proj", "the-secret")
    assert fake.built == 1
    t0 = time.monotonic()
    with pytest.raises(RuntimeError) as ei:
        session_store._access_secret("proj", "the-secret")
    assert time.monotonic() - t0 < 0.5          # no second hanging thread
    assert fake.built == 1
    assert "failed" in str(ei.value).lower() or "giving up" in str(ei.value).lower()


def test_a_fast_answer_is_returned_and_not_remembered(clean_cache, monkeypatch):
    fake = _FakeSecretManager("ok", value="hunter2")
    monkeypatch.setattr(session_store, "secretmanager", fake)
    assert session_store._access_secret("proj", "the-secret") == "hunter2"
    assert fake.requested == ["projects/proj/secrets/the-secret/versions/latest"]
    assert not session_store._cred_failures
    # and the next call goes straight through again
    assert session_store._access_secret("proj", "the-secret") == "hunter2"
    assert fake.built == 2


def test_an_rpc_error_propagates_and_is_remembered(clean_cache, monkeypatch):
    fake = _FakeSecretManager("error")
    monkeypatch.setattr(session_store, "secretmanager", fake)
    with pytest.raises(RuntimeError, match="boom"):
        session_store._access_secret("proj", "the-secret")
    assert ("proj", "the-secret") in session_store._cred_failures


def test_get_client_reports_the_deadline_error(clean_cache, monkeypatch):
    """The seam the hub actually calls (session_cache.fs_client → get_client):
    with the legacy service-account secret explicitly opted into and no
    credentials, a hanging lookup still fails within the deadline — not a
    13-second hang — and the message names the secret that could not be read.
    On the default ADC path get_client never reads a secret at all (see
    test_the_default_adc_path_never_reads_a_secret)."""
    fake = _FakeSecretManager("hang")
    monkeypatch.setattr(session_store, "secretmanager", fake)
    monkeypatch.delenv("AIUI_DEV_LOCAL", raising=False)
    monkeypatch.delenv("SECRET_SERVICE_ACCOUNT", raising=False)
    monkeypatch.delenv("GCP_PROJECT", raising=False)
    t0 = time.monotonic()
    client, err = session_store.get_client(
        {"gcp_project": "proj", "secret_service_account": "FIREBASE_SERVICE_ACCOUNT"})
    elapsed = time.monotonic() - t0
    assert client is None
    assert err and "FIREBASE_SERVICE_ACCOUNT" in err and "3 s" in err, err
    assert elapsed < session_store.CRED_TIMEOUT_S + 2


class _FakeFirestoreModule:
    """Records Client(...) builds; never touches credentials or the network."""

    def __init__(self):
        self.calls = []

    def Client(self, project=None):        # noqa: N802 — mirrors the real API
        self.calls.append(project)
        return object()


def test_the_default_adc_path_never_reads_a_secret(clean_cache, monkeypatch):
    """No secret_service_account: get_client builds from ADC and touches no
    Secret Manager API — the deployed revision has no such secret, and the
    old code's read of it failed with 403."""
    fake_sm = _FakeSecretManager("hang")
    fake_fs = _FakeFirestoreModule()
    monkeypatch.setattr(session_store, "secretmanager", fake_sm)
    monkeypatch.setattr(session_store, "firestore", fake_fs)
    monkeypatch.delenv("AIUI_DEV_LOCAL", raising=False)
    monkeypatch.delenv("SECRET_SERVICE_ACCOUNT", raising=False)
    monkeypatch.setenv("GCP_PROJECT", "example-dev")
    client, err = session_store.get_client({})
    assert err is None and client is not None
    assert fake_sm.built == 0 and fake_sm.requested == []   # no secret read
    assert fake_fs.calls == ["example-dev"]              # ADC, right project
