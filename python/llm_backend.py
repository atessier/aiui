"""Shared LLM backend selection for the aiui apps.

Targets are OpenAI-compatible `/v1` endpoints (llama-server, for example). The
endpoint list, in priority order, comes from config.json (`llm_backends`) or the
LLM_BACKENDS environment variable (a JSON list). There is no default: with
neither, setup_problem() says what to set.

Each backend entry:

  label    — display name shown in the UI
  url      — base URL including the /v1 prefix, e.g. http://127.0.0.1:8080/v1
  key_env  — optional; NAME of an environment variable holding the Bearer key.
             The key itself never lives in config.json or code. When the
             variable is unset the request goes out without an Authorization
             header, which is what the rigs want when no --api-key is set.
  secret   — optional; NAME of a Google Secret Manager secret holding the key,
             used when key_env yields nothing (same pattern as the SECRET_*
             auth keys in session_store).

Selection: backends are health-checked in order (GET {url}/models, 3 s
timeout); the first that answers wins, and the choice is cached for
CACHE_SECONDS so a rerun does not re-probe the whole list.

Only `requests` is imported at module level so the CLI apps can use this
without streamlit/langchain installed; `openai` and `httpx` are imported
lazily by the client helpers.
"""

import fnmatch
import json
import os
import time

import requests

# What the pages and the CLI apps say when there is nothing to talk to. No address
# is guessed: a server is one that was named.
SETUP = ("No model server is set up yet. Set `LLM_BACKENDS` to the address of an "
         "OpenAI-compatible server, or `AIUI_GATEWAY_URL` and `AIUI_GATEWAY_KEY` for a "
         "rig-gateway, and start the app again. The README's quick start has an example.")
BAD_LIST = ("`LLM_BACKENDS` cannot be read: it must be a JSON list, such as "
            '`[{"label": "my-server", "url": "http://127.0.0.1:8080/v1"}]`.')

CACHE_SECONDS = 60      # how long a chosen backend stays chosen
HEALTH_TIMEOUT = 3      # seconds for the /v1/models probe
REQUEST_TIMEOUT = 900   # seconds for a generation request (cold model loads)

_secret_cache = {}
_cache = {"key": None, "backends": None, "backend": None, "err": None, "at": 0.0}
_status_cache = {"key": None, "rows": None, "at": 0.0}
_detail_cache = {"key": None, "details": {}, "at": 0.0}


# --- configuration --------------------------------------------------------

def load_backends(cfg):
    """The endpoint list: config.json, then the LLM_BACKENDS env. Empty when neither
    names one: setup_problem() then says what to do."""
    backends = cfg.get("llm_backends") or _env_backends() or []
    # Accept a plain list of URLs too, for quick overrides.
    return [b if isinstance(b, dict) else {"label": str(b), "url": str(b)} for b in backends]


def _env_backends():
    """LLM_BACKENDS as a list; None when it is set and is not one."""
    raw = os.environ.get("LLM_BACKENDS", "").strip()
    try:
        found = json.loads(raw) if raw else []
    except json.JSONDecodeError:
        return None
    return found if isinstance(found, list) else None


def setup_problem(cfg):
    """What to do when no server is configured, for the page; None when one is."""
    if load_backends(cfg):
        return None
    return BAD_LIST if _env_backends() is None else SETUP


def proxies(cfg):
    """requests `proxies=` for rig traffic; None when no proxy is configured.

    Cloud Run reaches the tailnet through the Tailscale sidecar's local HTTP
    proxy (LLM_PROXY); locally this is unset and everything goes direct.
    The old OLLAMA_PROXY key is still honoured so an un-redeployed service
    keeps working during the transition.
    """
    proxy = cfg.get("llm_proxy") or cfg.get("ollama_proxy")
    return {"http": proxy, "https": proxy} if proxy else None


def _access_secret(project, name):
    from google.cloud import secretmanager
    client = secretmanager.SecretManagerServiceClient()
    path = f"projects/{project}/secrets/{name}/versions/latest"
    return client.access_secret_version(request={"name": path}).payload.data.decode("utf-8")


def api_key(backend, cfg):
    """The Bearer key for a backend, from env or Secret Manager. "" when none.

    The key is returned to the caller only — it is never logged, cached in
    config, or written anywhere.
    """
    key_env = (backend.get("key_env") or "").strip()
    if key_env:
        value = os.environ.get(key_env, "").strip()
        if value:
            return value
    secret = (backend.get("secret") or "").strip()
    project = cfg.get("gcp_project") or ""
    if secret and project:
        cache_key = (project, secret)
        if cache_key not in _secret_cache:
            try:
                _secret_cache[cache_key] = _access_secret(project, secret).strip()
            except Exception as e:
                _secret_cache[cache_key] = ""
                raise RuntimeError(f"cannot read backend key secret {secret}: {e}")
        return _secret_cache[cache_key]
    return ""


# --- HTTP helpers (patched by the tests) -----------------------------------

def http_get(url, timeout, proxies=None, headers=None):
    """One seam for every request, so tests can replace the network."""
    return requests.get(url, timeout=timeout, proxies=proxies, headers=headers)


def _auth_headers(backend, cfg):
    key = api_key(backend, cfg)
    return {"Authorization": f"Bearer {key}"} if key else {}


def _models_url(backend):
    return backend["url"].rstrip("/") + "/models"


# --- selection --------------------------------------------------------------

def health_check(backend, cfg, timeout=HEALTH_TIMEOUT):
    """(ok, [model names], error) for one backend's GET /v1/models."""
    try:
        resp = http_get(_models_url(backend), timeout, proxies=proxies(cfg),
                        headers=_auth_headers(backend, cfg))
    except Exception as e:
        return False, [], str(e)
    if resp.status_code != 200:
        return False, [], f"HTTP {resp.status_code}"
    try:
        names = [m.get("id", "") for m in resp.json().get("data", [])]
    except Exception as e:
        return False, [], f"bad /v1/models body: {e}"
    return True, [n for n in names if n], None


def pick(cfg, force=False):
    """(backend|None, error). First healthy backend in priority order.

    The choice (and a failure) is cached for CACHE_SECONDS; `force=True`
    re-probes now, which is what the UI's refresh button uses.
    """
    backends = load_backends(cfg)
    key = json.dumps(backends, sort_keys=True)
    now = time.monotonic()
    if (not force and _cache["key"] == key
            and now - _cache["at"] < CACHE_SECONDS):
        return _cache["backend"], _cache["err"]

    backend, problems = None, []
    for b in backends:
        ok, _names, err = health_check(b, cfg)
        if ok:
            backend = b
            break
        problems.append(f"{b.get('label') or b.get('url')}: {err}")

    err = None if backend else (setup_problem(cfg)
                                or "no backend answered — " + "; ".join(problems))
    _cache.update(key=key, backends=backends, backend=backend, err=err, at=now)
    return backend, err


def status_lines(cfg, force=False):
    """[(label, url, ok|error)] for every backend — what the UI shows.

    Probes the whole list rather than stopping at the first hit, so a dead
    Strata is visibly dead next to the qwen that answered.
    """
    out = []
    for b in load_backends(cfg):
        ok, _names, err = health_check(b, cfg)
        out.append((b.get("label") or b.get("url", "?"), b.get("url", "?"), ok, err))
    return out


def backend_status(cfg, force=False, timeout=HEALTH_TIMEOUT):
    """Probe every backend: [{"label", "url", "backend", "ok", "models", "err"}].

    Same shape of caching as pick(): the rows are cached for CACHE_SECONDS and
    `force` (the UI's refresh button, or after a rig-switch) re-probes now.
    Unlike status_lines() this also carries the model list per backend.
    """
    backends = load_backends(cfg)
    key = json.dumps(backends, sort_keys=True)
    now = time.monotonic()
    if (not force and _status_cache["key"] == key
            and now - _status_cache["at"] < CACHE_SECONDS):
        return _status_cache["rows"]
    rows = []
    for b in backends:
        ok, names, err = health_check(b, cfg, timeout=timeout)
        rows.append({"label": b.get("label") or b.get("url") or "?", "url": b.get("url") or "",
                     "backend": b, "ok": ok, "models": names, "err": err})
    _status_cache.update(key=key, rows=rows, at=now)
    return rows


def model_detail(cfg, backend, model_id, timeout=HEALTH_TIMEOUT):
    """The engine's own /v1/models entry for one model, or None.

    health_check() keeps the model names only; the raw data entries carry
    more — the context window the chat page's meter reads ("context_length"
    and friends, via rig_gateway.context_of). Cached for CACHE_SECONDS per
    backend like the rows: a failed probe caches an empty map too, so a dead
    engine is probed at most once per TTL and never stalls the page.
    """
    if not backend:
        return None
    key = json.dumps(backend, sort_keys=True)
    now = time.monotonic()
    if key != _detail_cache["key"] or now - _detail_cache["at"] >= CACHE_SECONDS:
        details = {}
        try:
            resp = http_get(_models_url(backend), timeout, proxies=proxies(cfg),
                            headers=_auth_headers(backend, cfg))
            if resp.status_code == 200:
                for m in resp.json().get("data") or []:
                    if isinstance(m, dict) and m.get("id"):
                        details[str(m["id"])] = m
        except Exception:
            details = {}
        _detail_cache.update(key=key, details=details, at=now)
    return _detail_cache["details"].get(str(model_id))


def invalidate_all():
    """Forget the picked backend, the status rows and the model details
    (after a switch)."""
    _cache.update(key=None, backends=None, backend=None, err=None, at=0.0)
    _status_cache.update(key=None, rows=None, at=0.0)
    _detail_cache.update(key=None, details={}, at=0.0)


def _invalidate_cache():
    _cache.update(key=None, backend=None, err=None, at=0.0)
    _status_cache.update(key=None, rows=None, at=0.0)
    _detail_cache.update(key=None, details={}, at=0.0)


# --- models & capabilities ---------------------------------------------------

def model_caps(cfg, name):
    """Capabilities of a model: cfg["model_capabilities"] pattern → list.

    /v1/models has no capability metadata (that was an Ollama thing), so the
    apps declare what their models can do in config.json, e.g.
    {"*vl*": ["vision"], "qwen4*": ["thinking", "vision"]}. First matching
    pattern wins; no match means [], i.e. text-only, no thinking.
    """
    for pattern, caps in (cfg.get("model_capabilities") or {}).items():
        if fnmatch.fnmatch(name, pattern):
            return list(caps)
    return []


def list_models(cfg, backend=None):
    """([{name, capabilities}], error) from a backend's /v1/models.

    `backend` is the explicit choice (the UI's backend picker); without it the
    first healthy backend from pick() is used.
    """
    err = None
    if backend is None:
        backend, err = pick(cfg)
    if backend is None:
        return [], err
    ok, names, err = health_check(backend, cfg, timeout=10)
    if not ok:
        return [], err
    models = [{"name": n, "capabilities": model_caps(cfg, n)} for n in names]
    models.sort(key=lambda m: m["name"])
    return models, None


# --- clients ------------------------------------------------------------------

def chat_client(cfg, backend=None):
    """(openai.OpenAI, backend, error) for /v1/chat/completions.

    `backend` is the explicit choice (the UI's backend picker); without it the
    first healthy backend from pick() is used.
    """
    err = None
    if backend is None:
        backend, err = pick(cfg)
    if backend is None:
        return None, None, err
    import openai
    kwargs = {
        "base_url": backend["url"],
        "api_key": api_key(backend, cfg) or "EMPTY",  # header unused by keyless rigs
        "timeout": REQUEST_TIMEOUT,
        "max_retries": 0,
    }
    proxy = proxies(cfg)
    if proxy:
        import httpx
        kwargs["http_client"] = httpx.Client(proxy=proxy["http"], timeout=REQUEST_TIMEOUT)
    return openai.OpenAI(**kwargs), backend, None


def chat_openai_kwargs(cfg, backend=None):
    """Kwargs for langchain_openai.ChatOpenAI aimed at the chosen backend."""
    client_kwargs = {}
    proxy = proxies(cfg)
    if proxy:
        import httpx
        client_kwargs["http_client"] = httpx.Client(proxy=proxy["http"], timeout=REQUEST_TIMEOUT)
    err = None
    if backend is None:
        backend, err = pick(cfg)
    if backend is None:
        return None, err
    return {
        "base_url": backend["url"],
        "api_key": api_key(backend, cfg) or "EMPTY",
        **client_kwargs,
    }, None