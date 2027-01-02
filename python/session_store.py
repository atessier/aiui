"""Google sign-in gate + Firestore-backed chat session storage.

Credentials come from Google Secret Manager (accessed via Application Default
Credentials — `gcloud auth application-default login`). Config keys in the
app's config.json:

  gcp_project            — GCP project hosting the secrets, and the project the
                           Firestore/Storage clients run in. Cloud Run sets
                           GOOGLE_CLOUD_PROJECT for us and cloudbuild.yaml
                           passes GCP_PROJECT; both name the deployment project
                           (one project, its (default) database, and a
                           bucket granted to the runtime account).
  secret_service_account — OPT-IN legacy only: secret name holding a service
                           account JSON used to build the Firestore/Storage
                           clients (the old two-project design; default name
                           FIREBASE_SERVICE_ACCOUNT). Unset — the default —
                           means those clients use Application Default
                           Credentials exclusively and read no such secret.
  secret_firebase_config — secret name holding the Firebase web config JSON; its
                           projectId selects the Firestore project, but only on
                           the opt-in secret_service_account path
                           (default: FIREBASE_CONFIG)
  secret_auth            — secret name holding the Google OAuth credentials
                           (default: auth_genchat)
  secret_allowed_emails  — secret name holding the CSV access list
                           (default: auth_allowemail)
  secret_serper_key      — secret name holding the Serper.dev API key
                           (default: SERPER_KEY)
  secret_owner_hmac      — secret name holding the key that makes the owner id
                           out of an address, owner_id() below
                           (default: aiui-owner-hmac)
  secret_agent_key       — secret name holding the key that the agents' briefs are
                           encrypted with, agents_store.py (default: aiui-agent-key)
  gcs_bucket             — bucket holding chat attachments (see attachments.py).
                           Unset means attachments live only in the browser
                           session and are dropped when it ends.
  auth                   — optional per-app overrides for the auth secret, e.g.
                           a different redirect_uri when two apps share a client
  allowed_emails         — optional fallback list, used only when the access
                           list secret cannot be read

Sessions are stored per user in a per-app collection (`aiui_<app>_sessions`), a
document per chat and one per message under it, encrypted with the user's data
key (vault.py); "a chat in the store" below says how.
A profile is also upserted to `users/<owner>` on login: when that was, and nothing
that Google says about the person.

The owner is an HMAC of the signed-in email (from Streamlit's Google OIDC login,
`st.user`), which itself is not stored. Firestore is reached with credentials that bypass security rules
(the runtime service account on Cloud Run, your ADC locally, or the opt-in
legacy service-account secret), so every read/write here filters on that
owner explicitly.
"""

import hashlib
import hmac
import json
import os
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import NamedTuple

import streamlit as st

import dev_local
import rig_gateway
import tab_key
import theme
import vault

try:
    from google.cloud import firestore
    from google.cloud import secretmanager
except ImportError:
    firestore = None
    secretmanager = None

try:
    from google.cloud import storage
except ImportError:
    storage = None

DEFAULT_SA_SECRET = "FIREBASE_SERVICE_ACCOUNT"
DEFAULT_CONFIG_SECRET = "FIREBASE_CONFIG"
DEFAULT_AUTH_SECRET = "auth_genchat"
DEFAULT_EMAILS_SECRET = "auth_allowemail"
DEFAULT_SERPER_SECRET = "SERPER_KEY"
DEFAULT_OWNER_SECRET = "aiui-owner-hmac"

_secret_cache = {}

# A secret lookup that finds no usable credentials must not stall a page
# render: measured, the client build + RPC took ~13 s before erroring. Every
# lookup gets a hard CRED_TIMEOUT_S deadline, and a failure is remembered for
# _CRED_RETRY_S so repeated reruns fail fast instead of re-spawning stuck
# worker threads.
CRED_TIMEOUT_S = 3.0
_CRED_RETRY_S = 30.0
_cred_failures = {}   # (project, name) -> monotonic time of the last failure

# config.json keys that an environment variable may supply or override. Cloud Run
# has no config.json (it is gitignored, so it never reaches the image) and passes
# these instead; locally the file wins unless the variable is set.
ENV_OVERRIDES = {
    "llm_proxy": "LLM_PROXY",
    "model": "MODEL",
    "serper_key": "SERPER_KEY",
    "gcp_project": "GCP_PROJECT",
    "secret_auth": "SECRET_AUTH",
    "secret_allowed_emails": "SECRET_ALLOWED_EMAILS",
    "secret_service_account": "SECRET_SERVICE_ACCOUNT",
    "secret_firebase_config": "SECRET_FIREBASE_CONFIG",
    "secret_serper_key": "SECRET_SERPER_KEY",
    "secret_owner_hmac": "SECRET_OWNER_HMAC",
    "secret_agent_key": "SECRET_AGENT_KEY",
    "gcs_bucket": "GCS_BUCKET",
    "stored_in": "AIUI_STORED_IN",      # where the Account page says the chats are saved
}


def load_config(app_dir):
    """Load an app's config.json if present, then apply environment overrides."""
    cfg = {}
    path = os.path.join(app_dir, "config.json")
    if os.path.exists(path):
        with open(path) as f:
            cfg = json.load(f)

    for key, env in ENV_OVERRIDES.items():
        value = os.environ.get(env)
        if value:
            cfg[key] = value

    # A list, so it can't go through ENV_OVERRIDES. Space- or comma-separated;
    # use spaces from cloudbuild, where commas split --set-env-vars.
    allowed_models = os.environ.get("ALLOWED_MODELS")
    if allowed_models:
        cfg["allowed_models"] = allowed_models.replace(",", " ").split()

    # Cloud Run sets GOOGLE_CLOUD_PROJECT for us
    if not cfg.get("gcp_project"):
        cfg["gcp_project"] = os.environ.get("GOOGLE_CLOUD_PROJECT", "")

    # The OAuth redirect must match wherever the app is actually served
    redirect_uri = os.environ.get("AUTH_REDIRECT_URI")
    if redirect_uri:
        cfg["auth"] = {**(cfg.get("auth") or {}), "redirect_uri": redirect_uri}

    return cfg


# Backend endpoint selection and the Cloud Run Tailscale-proxy plumbing live
# in llm_backend.py — import that module, not this one, for anything that
# talks to a model server. (On Cloud Run the rig is only reachable through the
# Tailscale sidecar's HTTP proxy; llm_backend.proxies() applies it per client
# rather than via HTTP_PROXY so that Serper, Firestore, Secret Manager and the
# Google OAuth endpoints keep using the ordinary internet path.)


class CredTimeout(RuntimeError):
    """A secret that did not come in time, or that was asked for again too soon."""


def _cred_error(project, name, detail=""):
    return CredTimeout(
        f"cannot read secret {name} in project {project} within "
        f"{CRED_TIMEOUT_S:.0f} s — no usable Google credentials available"
        + (f" ({detail})" if detail else ""))


def _access_secret(project, name, version="latest"):
    """Read one secret, giving up after CRED_TIMEOUT_S seconds.

    The Secret Manager client build (an ADC lookup) and the RPC can each stall
    for many seconds when no credentials are reachable; the lookup therefore
    runs on a worker thread with a hard deadline. A failure is remembered
    briefly (_CRED_RETRY_S) so a page that reruns often fails fast instead of
    spawning a new stuck thread each time.
    """
    key = (project, name)
    failed_at = _cred_failures.get(key)
    if failed_at is not None:
        ago = time.monotonic() - failed_at
        if ago < _CRED_RETRY_S:
            raise _cred_error(project, name, f"last attempt failed {ago:.0f} s ago")
        _cred_failures.pop(key, None)

    box = {}

    def work():
        try:
            client = secretmanager.SecretManagerServiceClient()
            path = f"projects/{project}/secrets/{name}/versions/{version}"
            box["value"] = (client.access_secret_version(request={"name": path})
                            .payload.data.decode("utf-8"))
        except BaseException as e:      # re-raised on the calling thread
            box["error"] = e

    t = threading.Thread(target=work, name=f"secret-{name}", daemon=True)
    t.start()
    t.join(CRED_TIMEOUT_S)
    if t.is_alive():
        _cred_failures[key] = time.monotonic()
        raise _cred_error(project, name, "the lookup did not finish in time")
    if "error" in box:
        _cred_failures[key] = time.monotonic()
        raise box["error"]
    _cred_failures.pop(key, None)
    return box["value"]


def _cached_secret(project, name):
    """_access_secret, fetched once per process — these are read on every rerun."""
    key = (project, name)
    if key not in _secret_cache:
        _secret_cache[key] = _access_secret(project, name)
    return _secret_cache[key]


def _parse_csv_secret(raw):
    """Parse a CSV secret into a list: `a@x.com, "b@y.com"` → ['a@x.com', 'b@y.com']."""
    try:
        values = json.loads(f"[{raw}]")
        if isinstance(values, list):
            return [str(v).strip() for v in values if str(v).strip()]
    except json.JSONDecodeError:
        pass
    return [v.strip().strip('"').strip("'") for v in raw.split(",") if v.strip()]


def _parse_auth_secret(raw):
    """Parse the OAuth secret, which may be a whole JSON object or just the
    `"auth": { ... }` fragment meant to be pasted into config.json."""
    for candidate in (raw, f"{{{raw}}}"):
        try:
            data = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data.get("auth", data)
    return {}


def get_auth_config(cfg):
    """OAuth credentials from Secret Manager, overlaid with config.json's `auth`.

    The overlay is what lets two apps share one OAuth client but listen on
    different ports (each sets its own redirect_uri).
    """
    auth = {}
    project = cfg.get("gcp_project") or ""
    name = cfg.get("secret_auth") or DEFAULT_AUTH_SECRET
    if project and secretmanager is not None:
        try:
            auth = dict(_parse_auth_secret(_cached_secret(project, name)))
        except Exception:
            auth = {}
    auth.update(cfg.get("auth") or {})
    return auth


def get_allowed_emails(cfg):
    """Return (emails, error) for the access list secret.

    On error the caller must deny access rather than fall open: an empty list
    means "no allowlist configured", which lets any Google account in.
    """
    project = cfg.get("gcp_project") or ""
    name = cfg.get("secret_allowed_emails") or DEFAULT_EMAILS_SECRET
    if project and secretmanager is not None:
        try:
            return _parse_csv_secret(_cached_secret(project, name)), None
        except Exception as e:
            fallback = cfg.get("allowed_emails") or []
            if fallback:
                return list(fallback), None
            return [], f"cannot read access list secret {name}: {e}"
    return list(cfg.get("allowed_emails") or []), None


def get_serper_key(cfg):
    """Return (key, error) for the Serper.dev API key.

    Read from Secret Manager like the other credentials, so nothing but the
    secret's *name* lives in config.json or the Cloud Run env. A literal
    `serper_key` in config.json (or the SERPER_KEY env var) still wins when
    set — that is the escape hatch for a run without ADC.

    A failure is not kept: each call asks again, also one made in the seconds in which
    _access_secret() would not. So only call this when there is something to search.
    The error is for the page and the model: the secret's name, and no more of what the
    service said than the kind of error.
    """
    key = (cfg.get("serper_key") or "").strip()
    if key:
        return key, None
    project = cfg.get("gcp_project") or ""
    name = cfg.get("secret_serper_key") or DEFAULT_SERPER_SECRET
    if not project or secretmanager is None:
        return "", "gcp_project not set / google-cloud-secret-manager not installed"
    _cred_failures.pop((project, name), None)
    try:
        key = _cached_secret(project, name).strip()
    except Exception as e:
        why = "no answer in time" if isinstance(e, CredTimeout) else type(e).__name__
        return "", f"cannot read secret {name} ({why})"
    if not key:
        _secret_cache.pop((project, name), None)        # to be looked at again
        return "", f"secret {name} is empty"
    return key, None


def get_service_account(cfg):
    """Return (sa_info, project_id, error) for the Firebase service account.

    Shared by the Firestore and Cloud Storage clients so both reach Google with
    the same identity — one account to grant bucket access to, and the same
    behaviour locally as on Cloud Run.

    LEGACY / OPT-IN ONLY: get_client() and get_bucket() call this only when
    `secret_service_account` is explicitly set (_sa_secret_optin). By default
    both clients use Application Default Credentials and never read this
    secret — the deployed revision has none, and reading a secret that does
    not exist in the project fails with 403.
    """
    if secretmanager is None:
        return None, None, "google-cloud-secret-manager not installed"
    project = cfg.get("gcp_project") or ""
    if not project:
        return None, None, "gcp_project not set in config.json"
    try:
        sa_info = json.loads(_cached_secret(project, cfg.get("secret_service_account") or DEFAULT_SA_SECRET))
    except Exception as e:
        return None, None, f"cannot read service account secret: {e}"
    project_id = sa_info.get("project_id")
    try:
        fb = json.loads(_cached_secret(project, cfg.get("secret_firebase_config") or DEFAULT_CONFIG_SECRET))
        project_id = fb.get("projectId") or project_id
    except Exception:
        pass  # FIREBASE_CONFIG is optional; the service account's project_id is the fallback
    return sa_info, project_id, None


def _sa_secret_optin(cfg):
    """The legacy service-account-JSON path is opt-in: it runs only when
    SECRET_SERVICE_ACCOUNT (or config.json's `secret_service_account`) names a
    secret. Unset — the default — the Firestore/Storage clients use Application
    Default Credentials exclusively. The secret path was the old two-project
    design (data pinned to a service-account secret copied between projects);
    on the deployed revision it fails with 403 because the deployment project
    has no such secret."""
    return (cfg.get("secret_service_account") or "").strip()


def _adc_project(cfg):
    """Project for the ADC clients: the GCP_PROJECT env var first (what
    cloudbuild.yaml sets on Cloud Run), then config.json's `gcp_project` —
    which load_config() already fills from Cloud Run's GOOGLE_CLOUD_PROJECT.
    The database is the (default) one in that project."""
    return (os.environ.get("GCP_PROJECT", "").strip()
            or (cfg.get("gcp_project") or "").strip())


def get_client(cfg):
    """Return (client, error). client is None when Firestore is unavailable.

    The Firestore client uses Application Default Credentials exclusively,
    unless SECRET_SERVICE_ACCOUNT explicitly opts into the legacy
    service-account path (_sa_secret_optin). On Cloud Run ADC is the runtime
    service account (aihub-run@<project>, granted roles/datastore.user);
    locally it is `gcloud auth application-default login`.
    The project comes from GCP_PROJECT / config.json's `gcp_project` and the
    database is the (default) one — no service-account secret is read by
    default, because the deployed revision has none (403).

    Dev mode (AIUI_DEV_LOCAL=1) keeps its own project rule — AIUI_GCP_PROJECT,
    overriding config.json's `gcp_project` — and the same ADC client. Local
    sessions are stored under the dev identity (AIUI_DEV_EMAIL), so they never
    mix with real users. Without a project the dev-mode message stays the one
    it has always been — "gcp_project not set in config.json" — and the page
    adds the line that says what to run.
    """
    if firestore is None:
        return None, "google-cloud-firestore not installed"
    if dev_local.flag_set():
        project = (os.environ.get(dev_local.PROJECT_ENV, "").strip()
                   or (cfg.get("gcp_project") or "").strip())
        if not project:
            return None, "gcp_project not set in config.json"
        try:
            return firestore.Client(project=project), None
        except Exception as e:
            return None, str(e)
    if _sa_secret_optin(cfg):
        sa_info, project_id, err = get_service_account(cfg)
        if err:
            return None, err
        try:
            return firestore.Client.from_service_account_info(sa_info, project=project_id), None
        except Exception as e:
            return None, str(e)
    project = _adc_project(cfg)
    if not project:
        return None, ("gcp_project not set — set GCP_PROJECT (Cloud Run also "
                      "provides GOOGLE_CLOUD_PROJECT) or config.json's gcp_project")
    try:
        return firestore.Client(project=project), None
    except Exception as e:
        return None, str(e)


def get_bucket(cfg):
    """Return (bucket, error) for the attachment bucket, or (None, reason).

    (None, "") means no bucket is configured — an expected state, not a
    failure: attachments then live only in the browser session.

    Same credential rule as get_client: ADC by default (the runtime
    account needs objectAdmin on the bucket), the legacy service-account
    secret only when explicitly opted into via SECRET_SERVICE_ACCOUNT.
    """
    name = (cfg.get("gcs_bucket") or "").strip()
    if not name:
        return None, ""
    if storage is None:
        return None, "google-cloud-storage not installed"
    if _sa_secret_optin(cfg):
        sa_info, project_id, err = get_service_account(cfg)
        if err:
            return None, err
        try:
            client = storage.Client.from_service_account_info(sa_info, project=project_id)
            return client.bucket(name), None
        except Exception as e:
            return None, str(e)
    project = _adc_project(cfg)
    if not project:
        return None, ("gcp_project not set — cannot build the storage client; "
                      "set GCP_PROJECT or config.json's gcp_project")
    try:
        client = storage.Client(project=project)
        return client.bucket(name), None
    except Exception as e:
        return None, str(e)


# --- whose data it is ----------------------------------------------------------------
# Firestore never holds the address of the person a chat or profile belongs to, but
# owner_id() of it: HMAC-SHA256 under a key that only Secret Manager has. Everything
# in the app says `user`, the address, and this module turns it into the owner.
# Another key (a new version of the secret) would make everybody a new person.

_OWNER_KEY_MIN = 16
_owner_key = None


def open_owner_key(cfg):
    """Have the key for owner_id(). Returns a sentence if it cannot be read, and
    the app must stay closed then; None if all is well, or if there is no project
    and so no store to write to. The key itself is in no message."""
    global _owner_key
    project = (os.environ.get(dev_local.PROJECT_ENV, "").strip() if dev_local.flag_set() else "") \
        or _adc_project(cfg)
    if firestore is None or not project:
        return None
    name = cfg.get("secret_owner_hmac") or DEFAULT_OWNER_SECRET
    try:
        key = _cached_secret(project, name).strip().encode()
        why = f"it is shorter than {_OWNER_KEY_MIN} characters"
    except Exception as e:
        key, why = b"", type(e).__name__        # not its text: it may quote the value
    if len(key) < _OWNER_KEY_MIN:
        _secret_cache.pop((project, name), None)        # to be looked at again
        return (f"The app is closed: the secret {name}, which your data is stored under, could "
                f"not be read ({why}). Nothing was opened or changed. Please tell the "
                "administrator.")
    _owner_key = key
    return None


def owner_id(user):
    """What stands for this address in Firestore. Raises, and never falls back to
    the address, without the key or for somebody Google gave no address for."""
    if _owner_key is None:
        raise RuntimeError("the key for owners has not been read")
    if not is_owner(user):
        raise ValueError("no signed-in address")
    return hmac.new(_owner_key, user.strip().lower().encode(), hashlib.sha256).hexdigest()


_auth_merged = False


def _configure_auth(cfg):
    """Publish the OAuth credentials to Streamlit's secrets store.

    st.login()/st.user read credentials from st.secrets only, so the block from
    Secret Manager (see get_auth_config) is merged in at startup — no
    .streamlit/secrets.toml needed. A secrets.toml is still honoured if one
    exists: it is loaded first, then these credentials take precedence.

    Returns True when usable credentials are in place.
    """
    global _auth_merged
    if not _auth_merged:
        auth = get_auth_config(cfg)
        if auth:
            st.secrets.load_if_toml_exists()  # keep file-based secrets, if any
            st.secrets.merge_programmatic_secrets({"auth": auth})
            _auth_merged = True
    return bool(st.secrets.load_if_toml_exists() and st.secrets.get("auth"))


def running_as_page():
    """True when this script is a page of hub.py rather than the entrypoint.

    st.set_page_config may only be called once per run, and the hub calls it,
    so pages must skip their own call.
    """
    return bool(st.session_state.get("_hub_page_config"))


def _dev_banner():
    """Red warning strip so a dev-mode page is never mistaken for production."""
    st.markdown(
        "<div style='background-color:#c0392b;color:#ffffff;padding:6px 12px;"
        "border-radius:8px;font-weight:bold;margin-bottom:0.75rem'>"
        "DEV MODE: no login &mdash; AIUI_DEV_LOCAL=1, loopback (127.0.0.1) only"
        "</div>",
        unsafe_allow_html=True,
    )


def _need_owner_key(cfg):
    problem = open_owner_key(cfg)
    if problem:
        with theme.gate():
            st.error(problem)
            st.button("Try again")
        st.stop()


def require_login(cfg, hub=False):
    """Gate the app behind Google sign-in; return the signed-in user's email.

    Halts the script (st.stop) when the visitor is not signed in, or is signed
    in with an address that is neither in the access list nor approved in
    Firestore (access.py). Both the OAuth credentials and the access list come
    from Secret Manager (`secret_auth`, `secret_allowed_emails`). Nobody gets any
    further when the key for owner_id() cannot be read.

    Local dev mode (AIUI_DEV_LOCAL=1, see dev_local.py): returns the dev
    identity — AIUI_DEV_EMAIL, default dev@example.invalid — and shows a red
    banner instead of checking Google sign-in. Refuses with a RuntimeError at
    startup when the mode's conditions do not hold (Cloud Run env vars set,
    address not 127.0.0.1, or an AIUI_DEV_EMAIL rig-gateway would refuse).

    `hub` is for hub.py, which runs this before a page that runs it again: the
    banner is then drawn by the hub alone.

    Call this before building the Firestore client so anonymous visitors never
    reach it; pass the client to record_login() afterwards.
    """
    dev_local.check_or_raise()
    if dev_local.flag_set():
        # check_or_raise() passed: the flag is set and every condition holds.
        if hub or not running_as_page():
            _dev_banner()
        _need_owner_key(cfg)
        email = dev_local.dev_email()
        _stash_email(email)
        return email

    auth_ready = _configure_auth(cfg)

    # `is_logged_in` only exists once auth credentials are in place, so read it
    # defensively rather than as an attribute.
    if not st.user.get("is_logged_in", False):
        tab_key.mount(clear=True)       # signed out: this tab forgets the user key
        with theme.gate():
            if not auth_ready:
                st.error("Google sign-in is not configured. "
                         "Please contact your administrator.")
                st.stop()
            st.write("Sign in with your Google account to continue.")
            if st.button("Log in with Google"):
                try:
                    st.login()
                except Exception as e:
                    st.error(f"Sign-in failed: {e}")
        st.stop()

    email = st.user.get("email") or "unknown"
    denied, may_ask = _denied(cfg, email)
    if denied:
        # Also for somebody who was allowed a minute ago, with chats open.
        vault.close()
        st.session_state.pop(rig_gateway.SESSION_EMAIL_KEY, None)
        with theme.gate():
            if may_ask:
                import access
                access.request_screen(cfg, email, st.user.get("name") or "")
            else:
                st.error(denied)
            if st.button("Log out"):
                st.logout()
        st.stop()

    _need_owner_key(cfg)
    _stash_email(email)
    return email


def _denied(cfg, email):
    """(why this signed-in address may not use the app, whether it may ask to).
    (None, False) when it may use it: it is in the access list secret, or approved
    in Firestore (access.py)."""
    import access       # it reaches Firestore through this module
    allowed, allowed_err = get_allowed_emails(cfg)
    if not allowed_err and (not allowed or email in allowed):
        return None, False
    try:
        if access.is_approved(cfg, email):
            return None, False
    except Exception as e:
        # Fail closed, here and for an unreadable access list.
        if not allowed_err:
            return f"Access denied for {email}: your access could not be checked ({e}).", False
    if allowed_err:     # perhaps somebody the list names: no form for them
        return f"Access denied — {allowed_err}", False
    return f"Access denied for {email}. This app is private.", bool(access.doc_id(email))


def _stash_email(email) -> None:
    """Remember the signed-in address for this session: rig_gateway reads it
    to decide whether the session's gateway calls carry the owner key (only
    for addresses listed in AIUI_OWNERS, and only where the deployment mounts
    AIUI_GATEWAY_OWNER_KEY). The address is not a secret — the pages already
    show it — but it never goes into config, logs or a URL."""
    st.session_state[rig_gateway.SESSION_EMAIL_KEY] = str(email or "").strip()


def record_login(client, email):
    """Upsert the signed-in user's profile once per session.
    No-op when Firestore is unavailable."""
    if client is None or st.session_state.get("_profile_saved_for") == email:
        return
    try:
        save_user_profile(client, email)
        st.session_state._profile_saved_for = email
    except Exception:
        pass


def new_session_id():
    return uuid.uuid4().hex[:12]


# Every app that keeps sessions: what "all of a user's chats" means.
APPS = ("chat", "search_ui")      # the second: chats of a page that is gone, kept to read


def _collection(app):
    return f"aiui_{app}_sessions"


def _profile(client, name):
    return client.collection("users").document(name)


def _fields(snap):
    return (snap.to_dict() or {}) if snap.exists else {}


# Fields a profile had before. Who somebody is comes from the sign-in (st.user), each
# time, and is not stored; the last one is what FILES_FIELD was before.
GONE_FIELDS = ("email", "name", "picture", "older_encrypted_at")


def _kept(fields, user):
    """These profile fields without GONE_FIELDS, and none that has the address in it."""
    return {k: v for k, v in fields.items() if k not in GONE_FIELDS
            and not (isinstance(v, str) and user.strip().lower() in v.lower())}


def save_user_profile(client, user):
    """Upsert the user's profile on login."""
    _profile(client, owner_id(user)).set(
        {"last_login": datetime.now(timezone.utc).isoformat()}, merge=True)


def tidy_profile(client, user):
    """Remove GONE_FIELDS from users/<owner>."""
    ref = _profile(client, owner_id(user))
    found = [k for k in GONE_FIELDS if k in _fields(ref.get())]
    if found:
        ref.update(dict.fromkeys(found, firestore.DELETE_FIELD))


# --- the encryption key's record -------------------------------------------------
# The user's data key, wrapped (vault.wrap), in the profile's `encryption_key`.
# Losing it is losing every chat, so it is only ever written where there is none,
# or in place of the very one this session was opened with.
#
# Before, the profile was users/<address> and the key was wrapped for the address.
# It is moved when its owner gives the user key (unlock.py), which that takes.

KEY_FIELD = "encryption_key"
# What this user has from before is brought up to date at an unlock (unlock.py);
# each says when all of it was, and from then on nothing looks for any.
FILES_FIELD = "files_moved_at"              # the images: attachments.update_older()
MOVED_FIELD = "messages_moved_at"           # the chats: update_older()
# What agents_store.py keeps here, all of it about the pair that comes from the data key.
AGENT_FIELDS = ("agent_results_key", "agents_unlocked_at", "agents_changed_at")


def load_key_record(client, user):
    """(the stored record, the name it was wrapped for): the owner's, or the
    address if the profile has not been moved. (None, None) when this user has no
    key yet."""
    for name in (owner_id(user), user):
        record = _fields(_profile(client, name).get()).get(KEY_FIELD)
        if record:
            return record, name
    return None, None


def move_profile(client, user, old=None, new=None):
    """Move users/<address> to users/<owner>, in one commit, with its key record
    `old` replaced by `new`, the same data key wrapped for the owner. Returns False,
    and moves nothing, if there is nothing to move or it is not as it was read."""
    mine, before = _profile(client, owner_id(user)), _profile(client, user)
    for _ in range(2):      # again if either was written in that moment
        here, there = mine.get(), before.get()
        found = _fields(there)
        if not there.exists or found.get(KEY_FIELD) != old \
                or old and _fields(here).get(KEY_FIELD):
            return False
        fields = {**_kept(found, user), **_kept(_fields(here), user)}
        if new:
            fields[KEY_FIELD] = new
        batch = client.batch()
        if here.exists:
            batch.update(mine, fields,
                         option=client.write_option(last_update_time=here.update_time))
        else:
            batch.create(mine, fields)
        batch.delete(before, option=client.write_option(last_update_time=there.update_time))
        try:
            batch.commit()
            return True
        except Exception as e:
            if not _raced(e):
                raise
    return False


def create_key_record(client, user, record):
    """Store the first record. False, and nothing written, if there is one
    already: two tabs may be setting up at once. The write is conditional on the
    profile being as it was read; other writers of the profile cost a retry."""
    ref = _profile(client, owner_id(user))
    problem = None
    for _ in range(4):
        snap = ref.get()
        found = _fields(snap).get(KEY_FIELD)
        if found:
            return found == record      # ours, if a write that "failed" arrived
        try:
            if snap.exists:
                ref.update({KEY_FIELD: record},
                           option=client.write_option(last_update_time=snap.update_time))
            else:
                ref.create({KEY_FIELD: record})
            return True
        except Exception as e:
            problem = e
    raise problem


def replace_key_record(client, user, old, new):
    """Store `new`, the same data key wrapped anew, in place of `old`. False, and
    nothing written, if the profile no longer holds `old`: another tab changed it."""
    ref = _profile(client, owner_id(user))
    problem = None
    for _ in range(4):
        try:
            snap = ref.get()
            found = _fields(snap).get(KEY_FIELD)
            if found != old:
                return found == new     # ours, if a write that "failed" arrived
            ref.update({KEY_FIELD: new},
                       option=client.write_option(last_update_time=snap.update_time))
            return True
        except Exception as e:
            problem = e
    raise problem


def delete_key_record(client, user):
    """Forget the wrapped data key: whatever it encrypted is unreadable from
    here on, for everybody. The rest of the profile stays, under the owner."""
    mine, before = _profile(client, owner_id(user)), _profile(client, user)
    here, there = mine.get(), before.get()
    if not here.exists and not there.exists:
        return
    gone = (KEY_FIELD, FILES_FIELD, MOVED_FIELD, *AGENT_FIELDS, *GONE_FIELDS)
    rest = {k: v for k, v in _kept(_fields(there), user).items()
            if k not in gone and k not in _fields(here)}
    batch = client.batch()
    if here.exists:
        batch.update(mine, {**rest, **dict.fromkeys(gone, firestore.DELETE_FIELD)})
    else:
        batch.create(mine, rest)
    if there.exists:
        batch.delete(before)
    batch.commit()


def has_mark(client, user, field):
    return bool(_fields(_profile(client, owner_id(user)).get()).get(field))


def set_mark(client, user, field):
    _profile(client, owner_id(user)).update({field: datetime.now(timezone.utc).isoformat()})


# --- per-user preferences (the Chat's "Web access" switch) ---------------------
# One boolean per signed-in user in the profile document's `prefs` field:
# remembered across sessions and machines, default ON when nothing is stored
# yet or Firestore is unreachable. The value is cached in session_state so a
# rerun neither re-reads Firestore nor re-writes on every toggle.

def _pref_cache_key(email) -> str:
    return f"_prefs_{email}"


def load_web_access(client, email, default: bool = True) -> bool:
    """The user's Web access preference (True unless they turned it off)."""
    cached = st.session_state.get(_pref_cache_key(email))
    if isinstance(cached, dict) and "web_access" in cached:
        return bool(cached["web_access"])
    value = default
    if client is not None:
        try:
            doc = _profile(client, owner_id(email)).get()
            data = (doc.to_dict() or {}) if doc.exists else {}
            stored = (data.get("prefs") or {}).get("web_access")
            if isinstance(stored, bool):
                value = stored
        except Exception:
            pass                      # unreachable profile: keep the default
    st.session_state[_pref_cache_key(email)] = {"web_access": value}
    return value


def save_web_access(client, email, value: bool) -> None:
    """Remember the Web access toggle for this user (no-op without Firestore)."""
    st.session_state[_pref_cache_key(email)] = {"web_access": bool(value)}
    if client is None:
        return
    try:
        _profile(client, owner_id(email)).set(
            {"prefs": {"web_access": bool(value)}}, merge=True)
    except Exception:
        pass                          # the switch still works for this session


def load_zone(client, email) -> dict:
    """{name, chosen}: the user's time zone, and whether they chose it on Account. {} if there is none yet."""
    if client is None:
        return {}
    zone = (_fields(_profile(client, owner_id(email)).get()).get("prefs") or {}).get("time_zone")
    return zone if isinstance(zone, dict) else {}


def save_zone(client, email, name, chosen) -> None:
    if client is not None:
        _profile(client, owner_id(email)).set({"prefs": {"time_zone": {"name": name, "chosen": bool(chosen)}}}, merge=True)


# --- a chat in the store ---------------------------------------------------------
# The chat's document holds {app, owner, updated_at, count, enc_title}, and pinned_at if
# it is pinned; message n is
# the document `messages/<n>` under it, {owner, enc}, so that no chat is too long for
# Firestore's 1 MiB a document and a save writes what is new. `owner` is owner_id(),
# and what is encrypted is tied to it. `count` is what says how many messages there
# are: a message document beyond it is of a save that did not finish, and is not part
# of the chat. Firestore does not delete the messages with their chat, so that is done
# here, the messages first.
#
# A message (its attachments' text included) that is over BODY_BYTES once encrypted is
# an object in the attachments bucket, in the folder of its chat, and its document's
# `enc` says where: {v, path, size} in place of {v, data}. It is the same ciphertext,
# tied to the same chat, place and owner. Whatever empties that folder deletes it:
# attachments.delete_chat() and delete_all().
#
# Before, a chat was one document with the address in it: {app, user, updated_at} and
# `enc` with everything in one blob, tied to the address, or `title` and `messages` in
# plain text. update_older() moves them; nothing else reads them.

MESSAGES = "messages"
_OLD_FIELDS = ("user", "enc", "title", "messages")
_COMMIT_OPS = 400               # Firestore takes 500 writes and 10 MiB in one commit
_COMMIT_BYTES = 8 << 20
BODY_BYTES = 256 << 10          # a longer message goes to the bucket
_INLINE_MAX = 1_000_000         # without a bucket: what a document has room for
BODIES = "messages/"            # their folder, inside the chat's

_CHAT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "chat")


class LostBody(vault.Unreadable):
    """A long message whose object is not in the bucket."""

    def __init__(self):
        Exception.__init__(self, "a long message of this chat is missing from storage")


def _bodies_bucket():
    """(bucket, error), as get_bucket(): the chat page's, whichever page asks."""
    import attachments      # it imports this module
    return attachments.bucket_for(load_config(_CHAT_DIR))


def is_body(path):
    """Whether an object's name is that of a long message, and not of an attached file."""
    return path.split("/")[3:4] == [BODIES.rstrip("/")]


def _body_folder(owner, session_id):
    return f"attachments/{owner}/{session_id}/{BODIES}"


def _put_body(dek, owner, session_id, n, message, enc):
    """What the document of message n holds: `enc` as it is, or, for a long one, where
    it now is in the bucket. The name says nothing of the content, and is the same if
    the save is tried again."""
    data = enc["data"]
    if len(data) <= BODY_BYTES:
        return enc
    bucket, err = _bodies_bucket()
    if bucket is None:
        if err:
            raise RuntimeError(f"a long message could not be stored: {err}")
        if len(data) <= _INLINE_MAX:
            return enc
        raise RuntimeError(f"a message of {len(data) / 1e6:.1f} MB is too long to save without "
                           "an attachments bucket (gcs_bucket)")
    name = vault.file_name(dek, f"message {n} {_digest(message).hex()}")
    path = f"{_body_folder(owner, session_id)}{_message_id(n)}-{name}.enc"
    bucket.blob(path).upload_from_string(data, content_type="application/octet-stream")
    return {"v": enc["v"], "path": path, "size": len(data)}


def _with_body(owner, session_id, enc):
    """The `enc` of a message with its data, wherever that is. Raises LostBody, never
    gives an empty message for one that is gone."""
    if not isinstance(enc, dict) or "path" not in enc:
        return enc
    path = str(enc["path"])
    if not path.startswith(_body_folder(owner, session_id)):
        raise vault.Unreadable()
    bucket, err = _bodies_bucket()
    if bucket is None:
        raise RuntimeError("a long message of this chat could not be read: "
                           + (err or "no attachments bucket is configured (gcs_bucket)"))
    try:
        data = bucket.blob(path).download_as_bytes()
    except Exception as e:
        if getattr(e, "code", None) == 404:
            raise LostBody() from None
        raise
    return {"v": enc.get("v"), "data": data}


def _body_path(doc):
    """Where the body of a stored message is, or None if it is in the document."""
    enc = (doc.to_dict() or {}).get("enc")
    return enc.get("path") if isinstance(enc, dict) else None


def _delete_bodies(paths):
    """Delete objects no message names any more. One that stays goes with its chat."""
    if not paths:
        return
    bucket, _ = _bodies_bucket()
    for path in paths if bucket is not None else ():
        try:
            bucket.blob(path).delete()
        except Exception as e:
            print(f"[aiui:sessions] an old message object was left: {type(e).__name__}", flush=True)


def _ref(client, app, session_id):
    return client.collection(_collection(app)).document(session_id)


def _message_id(n):
    return f"{n:06d}"


def _owned(query, field, value):
    """The documents of a query that are one owner's. It filters on that, and so
    does this: what comes out may be deleted."""
    docs = query.where(filter=firestore.FieldFilter(field, "==", value)).stream()
    return [d for d in docs if (d.to_dict() or {}).get(field) == value]


def _message_docs(ref, owner):
    """{id: document} of the messages this owner has under a chat."""
    return {d.id: d for d in _owned(ref.collection(MESSAGES), "owner", owner)}


def title_of(app, user, session_id, stored):
    """(title, how many messages) of a chat's document, without another read.
    Raises vault.Locked without this user's data key, vault.Unreadable if it is
    not the right one."""
    return (vault.unseal(vault.dek_for(user), app, session_id, owner_id(user),
                         stored.get("enc_title"), "title"), stored.get("count") or 0)


def _content(app, user, ref, stored):
    """({title, messages}, {n: path} of the long messages) of a chat. Raises as title_of()."""
    dek, owner = vault.dek_for(user), owner_id(user)
    title, count = title_of(app, user, ref.id, stored)
    docs = _message_docs(ref, owner) if count else {}
    messages, bodies = [], {}
    for n in range(count):
        doc = docs.get(_message_id(n))
        if doc is None:
            raise vault.Unreadable()
        enc = _with_body(owner, ref.id, doc.to_dict().get("enc"))
        messages.append(vault.unseal(dek, app, ref.id, owner, enc, n))
        if _body_path(doc):
            bodies[n] = _body_path(doc)
    return {"title": title, "messages": messages}, bodies


def _older_content(app, user, session_id, stored):
    """The same of a chat from before: one document, tied to the address."""
    if "enc" in stored:
        return vault.unseal(vault.dek_for(user), app, session_id, user, stored["enc"])
    return {"title": stored.get("title"), "messages": stored.get("messages") or []}


def list_sessions(client, app, user, limit=50):
    """The `limit` most recently updated sessions for a user in an app, and the pinned
    ones however old, as stored: still encrypted. Two queries, each of which needs its
    index (firestore.indexes.json; README, "Deploy to Google Cloud Run"). Until those are there,
    all of the user's sessions are read instead, as before."""
    mine = (client.collection(_collection(app))
            .where(filter=firestore.FieldFilter("owner", "==", owner_id(user))))
    try:
        docs = [*mine.where(filter=firestore.FieldFilter("pinned_at", ">", ""))
                .order_by("pinned_at", direction="DESCENDING").stream(),
                *mine.order_by("updated_at", direction="DESCENDING").limit(limit).stream()]
    except Exception as e:
        if not _no_index(e):
            raise
        print(f"[aiui:sessions] no index for {_collection(app)}: every session is read "
              "(deploy firestore.indexes.json, see the README)", flush=True)
        docs = mine.stream()
    sessions = list({d.id: {"id": d.id, **d.to_dict()} for d in docs}.values())
    sessions.sort(key=lambda s: s.get("updated_at") or "", reverse=True)
    return [s for n, s in enumerate(sessions) if n < limit or s.get("pinned_at")]


def _no_index(e):
    """Whether a query failed because its index is not deployed, or still being built."""
    return type(e).__name__ == "FailedPrecondition" and "index" in str(e).lower()


def _own_sessions(client, app, user):
    """Every session document of this user, however many."""
    return _owned(client.collection(_collection(app)), "owner", owner_id(user))


def _older_sessions(client, app, user):
    """Those from before, which have the address in them."""
    return _owned(client.collection(_collection(app)), "user", user)


def chat_summaries(client, user):
    """All of this user's chats in every app, newest first, as stored: still
    encrypted (session_cache.chat_summaries reads the titles)."""
    out = [{**doc.to_dict(), "id": doc.id, "app": app,
            "created_at": getattr(doc, "create_time", None)}
           for app in APPS for doc in _own_sessions(client, app, user)]
    out.sort(key=lambda s: s.get("updated_at") or "", reverse=True)
    return out


def _data_key(client, user):
    """The data key to write with. Not one that another tab has since replaced:
    what it encrypted could never be read again."""
    dek = vault.dek_for(user)
    if _fields(_profile(client, owner_id(user)).get()).get(KEY_FIELD) != vault.record_for(user):
        raise vault.Locked("your encryption key was changed in another tab; reload this page")
    return dek


def _digest(message):
    return hashlib.sha256(json.dumps(message, ensure_ascii=False).encode(
        "utf-8", "surrogatepass")).digest()


def _remember(app, user, session_id, updated_at, messages, bodies):
    """What this browser session knows to be stored of the chat it has open, so
    that its next save need not read it again."""
    st.session_state[f"_stored_{app}"] = (user, session_id, updated_at,
                                          [_digest(m) for m in messages], bodies)


def _known(app, user, ref, stored):
    """({n: digest} of the messages in the store, all ids there, {n: path} of the long
    ones). From memory if nobody else has saved the chat since."""
    memory = st.session_state.get(f"_stored_{app}")
    if memory and memory[:3] == (user, ref.id, stored.get("updated_at")) \
            and len(memory[3]) == stored.get("count"):
        return dict(enumerate(memory[3])), [], dict(memory[4])
    dek, owner, known, others, bodies = vault.dek_for(user), owner_id(user), {}, [], {}
    for doc_id, doc in _message_docs(ref, owner).items():
        others.append(doc_id)
        try:
            n = int(doc_id)
            if _body_path(doc):
                bodies[n] = _body_path(doc)
            enc = _with_body(owner, ref.id, doc.to_dict().get("enc"))
            known[n] = _digest(vault.unseal(dek, app, ref.id, owner, enc, n))
        except (ValueError, vault.Unreadable):
            pass                                # not as it should be: written again
    return known, others, bodies


def _write_chat(client, app, user, ref, snap, title, messages, updated_at):
    """Bring the store from what `snap` read to this chat: its new and changed
    messages, then, with the last of them, its document. Only if that is still as
    it was read; raises then (_raced)."""
    dek, owner = _data_key(client, user), owner_id(user)
    stored = (snap.to_dict() or {}) if snap.exists else {}
    known, others, bodies = _known(app, user, ref, stored) if snap.exists else ({}, [], {})
    unnamed = [bodies.pop(n) for n in list(bodies) if n >= len(messages)]
    head = {"app": app, "owner": owner, "updated_at": updated_at, "count": len(messages),
            "enc_title": vault.seal(dek, app, ref.id, owner, title, "title")}
    commits, size = [[]], 0
    for n, message in enumerate(messages):
        if known.get(n) == _digest(message):
            continue
        enc = _put_body(dek, owner, ref.id, n, message,
                        vault.seal(dek, app, ref.id, owner, message, n))
        before = bodies.pop(n, None)
        if "path" in enc:
            bodies[n] = enc["path"]
        if before and before != enc.get("path"):
            unnamed.append(before)
        weight = len(enc.get("data", b""))
        if commits[-1] and (len(commits[-1]) >= _COMMIT_OPS
                            or size + weight > _COMMIT_BYTES):
            commits.append([])
            size = 0
        commits[-1].append((_message_id(n), {"owner": owner, "enc": enc}))
        size += weight
    if len(commits) > 1 and not snap.exists:
        # Messages without a chat would never be found again: the chat first.
        ref.create({**head, "count": 0})
        snap = ref.get()
    for i, writes in enumerate(commits, 1):
        batch = client.batch()
        for doc_id, data in writes:
            batch.set(ref.collection(MESSAGES).document(doc_id), data)
        if i == len(commits):
            if snap.exists:
                batch.update(ref, {**head, **dict.fromkeys(_OLD_FIELDS, firestore.DELETE_FIELD)},
                             option=client.write_option(last_update_time=snap.update_time))
            else:
                batch.create(ref, head)
        batch.commit()
    _remember(app, user, ref.id, updated_at, messages, bodies)
    kept = {_message_id(n) for n in range(len(messages))}
    _delete_messages(client, ref, [d for d in others if d not in kept])
    _delete_bodies(unnamed)


def _delete_messages(client, ref, ids):
    for i in range(0, len(ids), _COMMIT_OPS):
        batch = client.batch()
        for doc_id in ids[i:i + _COMMIT_OPS]:
            batch.delete(ref.collection(MESSAGES).document(doc_id))
        batch.commit()


def _raced(e):
    """Whether a write was refused because the chat is no longer as it was read
    (400 precondition, 404 deleted, 409 created, meanwhile)."""
    return getattr(e, "code", None) in (400, 404, 409)


def save_session(client, app, user, session_id, title, messages):
    """Store a chat as it is now, in place of what is stored. Writes only the
    messages that are new or changed."""
    _data_key(client, user)
    ref = _ref(client, app, session_id)
    for last in (False, True):
        snap = ref.get()
        if snap.exists and _fields(snap).get("owner") != owner_id(user):
            raise PermissionError("this chat is not yours")
        try:
            _write_chat(client, app, user, ref, snap, title, messages,
                        datetime.now(timezone.utc).isoformat())
            break
        except Exception as e:
            if last or not _raced(e):
                raise
    mark_saved(app, session_id, messages)


def load_session(client, app, user, session_id):
    """{title, messages} of one stored session of this user, or None when it does
    not exist or is somebody else's. Raises as title_of() does."""
    if client is None or "/" in session_id:
        return None
    ref = _ref(client, app, session_id)
    seen = None
    while True:
        snap = ref.get()
        stored = _fields(snap)
        if stored.get("owner") != owner_id(user):
            return None
        try:
            data, bodies = _content(app, user, ref, stored)
        except vault.Unreadable:
            if seen == snap.update_time:
                raise
            seen = snap.update_time     # once more, if it was being saved just then
            continue
        _remember(app, user, session_id, stored.get("updated_at"), data["messages"], bodies)
        return data


def mark_saved(app, session_id, messages):
    """Remember that the store holds this chat as it is now (idle.py pauses a
    tab only when nothing would be lost). Chats only ever grow, so the length
    tells a stored chat from one with something newer."""
    st.session_state[f"_saved_{app}"] = (session_id, len(messages))


def is_saved(app, session_id, messages):
    return st.session_state.get(f"_saved_{app}") == (session_id, len(messages))


def rename_session(client, app, user, session_id, title):
    """Give a session the user owns a new title, and nothing else. Returns False
    if it isn't theirs. Raises if it is saved in that very moment."""
    ref = _ref(client, app, session_id)
    snap = ref.get()
    stored = _fields(snap)
    if stored.get("owner") != owner_id(user):
        return False
    title_of(app, user, session_id, stored)     # not one this key cannot read
    enc = vault.seal(_data_key(client, user), app, session_id, owner_id(user), title, "title")
    ref.update({"enc_title": enc},
               option=client.write_option(last_update_time=snap.update_time))
    return True


PINS_MAX = 10


class TooManyPins(Exception):
    """This user has PINS_MAX pinned chats already."""


def pin_session(client, app, user, session_id, pinned=True):
    """Pin a chat the user owns, or unpin it: `pinned_at` on its document, in clear,
    is when it was pinned, and is absent otherwise. Nothing else changes, its date
    neither. Returns False if it isn't theirs. Raises TooManyPins for one more than
    PINS_MAX, counted over all apps (two tabs in the same moment could pass it)."""
    ref = _ref(client, app, session_id)
    for last in (False, True):      # again if it was saved in that moment
        snap = ref.get()
        stored = _fields(snap)
        if stored.get("owner") != owner_id(user):
            return False
        if bool(stored.get("pinned_at")) == pinned:
            return True             # another tab did
        if pinned and sum(bool(d.to_dict().get("pinned_at")) for each in APPS
                          for d in _own_sessions(client, each, user)) >= PINS_MAX:
            raise TooManyPins(f"You already have {PINS_MAX} pinned chats (the Account page "
                              "lists them all). Unpin one to pin this one.")
        try:
            ref.update({"pinned_at": datetime.now(timezone.utc).isoformat() if pinned
                        else firestore.DELETE_FIELD},
                       option=client.write_option(last_update_time=snap.update_time))
            return True
        except Exception as e:
            if last or not _raced(e):
                raise


class Updated(NamedTuple):
    """What update_older() did."""
    encrypted: int      # chats that were still plain text
    moved: int          # encrypted chats that were one document
    messages: int       # in those
    errors: list


def update_older(client, user):
    """Bring every chat of this user from before to the present form: a document
    per message, encrypted, and the owner in place of the address. Their dates stay.
    One that fails stays as it was. One that this key cannot read keeps what it holds
    and changes owner only, so that it is still listed, as unreadable."""
    if not is_owner(user):
        return Updated(0, 0, 0, ["no signed-in address"])
    encrypted = moved = count = 0
    errors = []
    for app in APPS:
        try:
            found = [d.id for d in _older_sessions(client, app, user)]
        except Exception as e:
            errors.append(str(e))
            continue
        for sid in found:
            ref = _ref(client, app, sid)
            for last in (False, True):      # again if it was saved in that moment
                try:
                    snap = ref.get()
                    stored = _fields(snap)
                    if stored.get("user") == user:
                        try:
                            data = _older_content(app, user, sid, stored)
                        except vault.Unreadable:
                            as_read = client.write_option(last_update_time=snap.update_time)
                            ref.update({"owner": owner_id(user), "user": firestore.DELETE_FIELD},
                                       option=as_read)
                            break
                        _write_chat(client, app, user, ref, snap, data.get("title"),
                                    data["messages"], stored.get("updated_at") or "")
                        if "title" in stored or "messages" in stored or "enc" not in stored:
                            encrypted += 1
                        else:
                            moved += 1
                            count += len(data["messages"])
                    break
                except Exception as e:
                    if last:
                        errors.append(str(e))
    return Updated(encrypted, moved, count, errors)


def open_in_page(app, session_id, data):
    """Put a stored session ({title, messages}) on its page (the pages of the hub share one
    st.session_state)."""
    messages = data.get("messages") or []
    if app == "chat":
        st.session_state.pop("compact", None)       # the summary of the chat before
    st.session_state[f"{app}_messages"] = messages
    st.session_state[f"{app}_session_id"] = session_id
    st.session_state[f"{app}_name"] = data.get("title") or None
    st.session_state[f"{app}_rename_open"] = False
    mark_saved(app, session_id, messages)


def close_in_page(app, session_id=None):
    """Leave its page with an empty chat if this session is open there; without
    an id, whatever is open."""
    if session_id is not None and st.session_state.get(f"{app}_session_id") != session_id:
        return
    st.session_state[f"{app}_messages"] = []
    st.session_state[f"{app}_session_id"] = None
    st.session_state[f"{app}_name"] = None
    st.session_state[f"{app}_rename_open"] = False
    if app == "chat":
        st.session_state.pop("compact", None)       # the chat page's summary of it


def delete_session(client, app, user, session_id):
    """Delete a session the user owns, its messages first. Returns False if it
    isn't theirs."""
    ref = _ref(client, app, session_id)
    for last in (False, True):
        snap = ref.get()
        stored, owner = _fields(snap), owner_id(user)
        if stored.get("owner") != owner and stored.get("user") != user:
            return False
        _delete_messages(client, ref, list(_message_docs(ref, owner)))
        try:
            # Not if another tab saved it meanwhile: its messages would be left.
            ref.delete(option=client.write_option(last_update_time=snap.update_time))
            return True
        except Exception as e:
            if last or not _raced(e):
                raise


def is_owner(user):
    """Whether this names one person. require_login() falls back to "unknown"
    when Google sent no address, and that could be anybody."""
    return "@" in (user or "")


def delete_all_sessions(client, user):
    """Delete every session of this user in every app. Returns (how many went,
    [errors]); one that fails does not keep the others."""
    if not is_owner(user):
        return 0, ["no signed-in address"]
    deleted, errors = 0, []
    for app in APPS:
        try:
            docs = _own_sessions(client, app, user) + _older_sessions(client, app, user)
        except Exception as e:
            errors.append(str(e))
            continue
        for doc in docs:
            try:
                deleted += delete_session(client, app, user, doc.id)
            except Exception as e:
                errors.append(str(e))
    return deleted, errors


def make_title(messages, fallback="New chat"):
    """Derive a session title from the first user message.

    Falls back to the attachment names when a turn is files-only — "photo.png"
    beats "New chat" in the session list.
    """
    for m in messages:
        if m.get("role") != "user":
            continue
        text = (m.get("content") or "").strip()
        if not text:
            names = [a.get("name", "") for a in (m.get("attachments") or [])]
            text = ", ".join(n for n in names if n)
        if text:
            line = text.splitlines()[0]
            return line[:40] + ("…" if len(line) > 40 else "")
    return fallback
