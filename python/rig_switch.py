"""Client for the rig-switch HTTP API — backs model auto-switch in the UI.

rig-switch (a small service beside the model servers, at RIG_SWITCH_URL) changes
which model the graphics card runs. Without that address there is none. Its API:

  GET  /api/status                  -> machine state (Bearer token required)
  POST /api/switch {"to": ..., "keep_default": bool}
                                   -> 202 {"job": {...}} or 409 refusal
  GET  /api/job                    -> {"job": {...}} current/last job

`keep_default: true` means "only stop and start — leave the boot defaults
alone", which is what the UI uses so a temporary switch does not change what
the rig boots into. There is no force path: a 409 refusal is always shown as
a refusal.

Every signed-in user may trigger a switch by picking a main-rig model
(RIG_SWITCH_TOKEN, env or Secret Manager, is the server-side Bearer token;
it is never logged or sent to the browser). RIG_SWITCH_OWNERS (env, or a
Secret Manager secret of the same name) lists the emails allowed to *see*
the restricted models; everyone else has them hidden.

Safeguards:
  * one switch at a time in this process — a module lock makes concurrent
    callers wait, so a pick never posts twice (nothing else is timed here),
  * the server owns the hold window (min_hold_s in its config, default 600):
    a 409 {"error": "hold", "until": <epoch>, "running": <name>} is shown as
    "running X until HH:MM", and /api/status carries hold_until,
  * a 409 {"error": "confirm"} (chat in progress) is shown as
    "rig busy, try in a minute" with the running model offered. It is never
    resent — there is no force path,
  * every switch is logged (who, from, to, when, result) to the file in
    RIG_SWITCH_LOG (env or cfg `rig_switch_log`), default
    logs/rig_switch.log in the app folder, and to stdout.

Restricted models are classified by their id from each backend's
/v1/models against a configurable pattern list (RIG_SWITCH_UNC_PATTERNS or
cfg `rig_switch_unc_patterns`; default restricted, abliterated, heretic, unc)
— not by the backend's label or URL.

Several rig-switch instances can be configured (RIG_SWITCHES_JSON env or cfg
`rig_switches`: a JSON list of {"name", "url"} entries, or plain URL strings).
The UI then offers a Backend dropdown of machine · engine pairs from each
instance's GET /api/catalog and a Model dropdown of that machine's catalogue.
A model whose unit is not installed shows state "missing" — broken and
non-switchable. Picking an inactive model switches that instance
(do_switch(inst=...)); every safeguard above applies per instance.

Dev-mode guard: when dev_local is enabled the client may only talk to a test
rig-switch instance on loopback (e.g. http://127.0.0.1:8603, its
mock) — never a real service on 8093/8098.
"""
import json
import os
import threading
import time
from datetime import datetime
from urllib.parse import urlparse

import requests

try:
    from google.cloud import secretmanager
except ImportError:
    secretmanager = None

import dev_local
import times

DEV_TEST_URL = "http://127.0.0.1:8603"   # the --mock test instance only
FORBIDDEN_PORTS = {8093, 8098}           # the real service / its Caddy mirror
JOB_TIMEOUT_SECONDS = 1500               # a cold Strata load can take minutes
POLL_SECONDS = 2
# "unc" also matches the ids of engines and files that were named before "restricted" was the word.
DEFAULT_UNC_PATTERNS = ("restricted", "abliterated", "heretic", "unc")
DEFAULT_LOG_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "logs", "rig_switch.log")
DEFAULT_INSTANCE_NAME = "main-rig"    # the instance base_url() points at
CATALOG_TTL_SECONDS = 30              # /api/catalog cache lifetime

_secret_cache = {}
_switch_lock = threading.Lock()          # one switch per process; others wait
_catalog_cache = {}                      # url -> (monotonic, catalog dict or None)


def _access_secret(project, name):
    client = secretmanager.SecretManagerServiceClient()
    path = f"projects/{project}/secrets/{name}/versions/latest"
    return client.access_secret_version(request={"name": path}).payload.data.decode("utf-8")


def _cached_secret(project, name):
    key = (project, name)
    if key not in _secret_cache:
        _secret_cache[key] = _access_secret(project, name)
    return _secret_cache[key]


def _parse_csv(raw):
    """Parse a list secret: a JSON array or a plain comma-separated string."""
    text = str(raw).strip()
    for candidate in (text, f"[{text}]"):
        try:
            values = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(values, list):
            return [str(v).strip() for v in values if str(v).strip()]
    return [v.strip().strip('"').strip("'") for v in text.split(",") if v.strip()]


def base_url(cfg=None):
    cfg = cfg or {}
    url = (os.environ.get("RIG_SWITCH_URL") or cfg.get("rig_switch_url") or "").strip()
    return (url or (DEV_TEST_URL if dev_local.enabled() else "")).rstrip("/")


def instances(cfg=None):
    """The rig-switch instances the UI may talk to, in order.

    RIG_SWITCHES_JSON (env, JSON list of {"name", "url"} objects or plain
    URL strings) wins, then cfg `rig_switches` (same shape), then the single
    default instance at base_url(cfg) named DEFAULT_INSTANCE_NAME, or none. Entries
    may carry `token_env` — the name of an env var holding that instance's
    Bearer token. Malformed config falls back to the default; never raises.
    """
    cfg = cfg or {}
    for src in (os.environ.get("RIG_SWITCHES_JSON"), cfg.get("rig_switches")):
        if not src:
            continue
        try:
            data = json.loads(src) if isinstance(src, str) else src
        except ValueError:
            continue
        if isinstance(data, dict):
            data = data.get("instances")
        if not isinstance(data, list):
            continue
        out = []
        for item in data:
            if isinstance(item, str) and item.strip():
                out.append({"name": "", "url": item.strip()})
            elif isinstance(item, dict) and str(item.get("url") or "").strip():
                entry = {"name": str(item.get("name") or "").strip(),
                         "url": str(item["url"]).strip()}
                env_name = str(item.get("token_env") or "").strip()
                if env_name:
                    entry["token_env"] = env_name
                out.append(entry)
        if out:
            return out
    url = base_url(cfg)
    return [{"name": DEFAULT_INSTANCE_NAME, "url": url}] if url else []


def token_for(inst, cfg=None):
    """Bearer token for one instance: its token_env env var when set, else
    the global RIG_SWITCH_TOKEN. Never log the result."""
    env_name = str((inst or {}).get("token_env") or "").strip()
    if env_name:
        raw = os.environ.get(env_name, "").strip()
        if raw:
            return raw
    return token(cfg)


def invalidate_catalogs():
    """Drop the /api/catalog cache (after a switch or a re-check)."""
    _catalog_cache.clear()


def catalog_for(inst, cfg=None, force=False):
    """GET {url}/api/catalog for one instance, cached for CATALOG_TTL_SECONDS.

    Returns the catalog dict ({"machine", "engines", "models", "hold_until",
    optionally "warnings"}) or None when the dev guard refuses the URL, no
    token is available, or the instance does not answer. Catalog `models`
    entries carry id, label, engine, unit, gpu, port, is_chat, restricted
    and state ("active", "inactive" or "missing").
    """
    inst = inst or {}
    url = str(inst.get("url") or "").strip() or base_url(cfg)
    if not url or dev_guard(url):
        return None
    hit = _catalog_cache.get(url)
    if hit is not None and not force and time.monotonic() - hit[0] < CATALOG_TTL_SECONDS:
        return hit[1]
    tok = token_for(inst, cfg)
    data = None
    if tok:
        try:
            r = http_get(f"{url}/api/catalog", {"Authorization": f"Bearer {tok}"},
                         timeout=10)
            if r.status_code == 200:
                data = r.json()
        except Exception:
            data = None
    _catalog_cache[url] = (time.monotonic(), data)
    return data


def owners(cfg=None):
    cfg = cfg or {}
    raw = os.environ.get("RIG_SWITCH_OWNERS")
    if raw:
        return _parse_csv(raw)
    name = (cfg.get("secret_rig_switch_owners") or "RIG_SWITCH_OWNERS").strip()
    project = cfg.get("gcp_project") or ""
    if project and secretmanager is not None:
        try:
            return _parse_csv(_cached_secret(project, name))
        except Exception:
            pass
    return _parse_csv(cfg.get("rig_switch_owners") or "")


def token(cfg=None):
    """The Bearer token for rig-switch. Never log the returned value."""
    cfg = cfg or {}
    raw = os.environ.get("RIG_SWITCH_TOKEN")
    if raw and raw.strip():
        return raw.strip()
    name = (cfg.get("secret_rig_switch_token") or "RIG_SWITCH_TOKEN").strip()
    project = cfg.get("gcp_project") or ""
    if project and secretmanager is not None:
        try:
            return (_cached_secret(project, name) or "").strip()
        except Exception:
            pass
    if dev_local.enabled():
        # Dev mode talks only to the local test rig-switch, which authenticates
        # against the file RIG_SWITCH_TEST_TOKEN names. Read it (never print/log
        # it); absent => no token.
        path = os.environ.get("RIG_SWITCH_TEST_TOKEN", "")
        try:
            with open(path, "r", encoding="utf-8") as f:
                return f.read().strip()
        except OSError:
            return ""
    return ""


def dev_guard(url):
    """Reason the URL may not be used in dev mode, or None when it is fine."""
    if not dev_local.enabled():
        return None
    try:
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return f"dev mode: malformed rig-switch URL {url!r}"
    if host not in ("127.0.0.1", "localhost", "::1"):
        return "dev mode: rig-switch must be a loopback test instance (127.0.0.1:8603)"
    if port in FORBIDDEN_PORTS:
        return f"dev mode: refusing the real rig-switch on :{port} — use the test instance"
    return None


def can_switch(email, cfg=None):
    """(show_button, reason) — the owner gate for the switch button."""
    owner_list = [o.lower() for o in owners(cfg)]
    if not owner_list:
        return False, "RIG_SWITCH_OWNERS is not configured"
    if (email or "").lower() not in [o.lower() for o in owner_list]:
        return False, "not a rig-switch owner"
    if not token(cfg):
        return False, "RIG_SWITCH_TOKEN is not set"
    if not base_url(cfg):
        return False, "RIG_SWITCH_URL is not set"
    reason = dev_guard(base_url(cfg))
    if reason:
        return False, reason
    return True, None


def is_owner(email, cfg=None):
    """True when the email is in RIG_SWITCH_OWNERS (no token needed)."""
    owner_list = [o.lower() for o in owners(cfg)]
    return bool(owner_list) and (email or "").lower() in [o.lower() for o in owner_list]


def restricted_patterns(cfg=None):
    """The model-id substrings that mark a model restricted.

    RIG_SWITCH_UNC_PATTERNS (env, CSV or JSON list) wins, then cfg
    `rig_switch_unc_patterns`, else DEFAULT_UNC_PATTERNS:
    restricted, abliterated, heretic, unc.
    """
    cfg = cfg or {}
    raw = os.environ.get("RIG_SWITCH_UNC_PATTERNS")
    if raw is None:
        raw = cfg.get("rig_switch_unc_patterns")
    if raw is None:
        return list(DEFAULT_UNC_PATTERNS)
    if isinstance(raw, (list, tuple)):
        pats = [str(p).strip().lower() for p in raw if str(p).strip()]
    else:
        pats = [p.strip().lower() for p in _parse_csv(raw) if p.strip()]
    return pats or list(DEFAULT_UNC_PATTERNS)


def is_restricted(model_id, cfg=None):
    """True when a model id from a backend's /v1/models matches the
    restricted pattern list. Substring match, case-insensitive."""
    text = (model_id or "").lower()
    return any(p in text for p in restricted_patterns(cfg))


def entry_restricted(entry):
    """What a catalogue entry says of itself: restricted, unless `restricted` is false.
    An entry without it is from a rig-switch or gateway that still uses the field's
    older name, so what it flags cannot be known: it counts as restricted."""
    return (entry or {}).get("restricted") is not False


def models_restricted(models, cfg=None):
    """True when any of a backend's model ids is restricted — the backend is
    then hidden from everyone not in RIG_SWITCH_OWNERS, whatever its label
    or url says (a backend can serve restricted models under a clean label)."""
    return any(is_restricted(m, cfg) for m in (models or []))


def can_auto_switch(cfg=None):
    """True when this process may switch the rig: token available and, in
    dev mode, the URL passes the loopback guard. No owner requirement —
    every signed-in user may pick a main-rig model and have it started."""
    if not token(cfg) or not base_url(cfg):
        return False
    return dev_guard(base_url(cfg)) is None


def current(cfg=None, inst=None):
    """What one instance's machine runs now — the id of the active chat model
    ('qwen', 'strata', 'unc', …) or None when status cannot be read.
    Without `inst`, the default instance."""
    cfg = cfg or {}
    inst = inst or {}
    url = str(inst.get("url") or "").strip() or base_url(cfg)
    if not url or dev_guard(url):
        return None
    try:
        r = http_get(f"{url}/api/status", {"Authorization": f"Bearer {token_for(inst, cfg)}"},
                     timeout=10)
    except Exception:
        return None
    if r.status_code != 200:
        return None
    try:
        return (r.json() or {}).get("on_4060")
    except ValueError:
        return None


def switch_locked():
    """True while another switch is running (callers of do_switch wait)."""
    return _switch_lock.locked()


def log_path(cfg=None):
    cfg = cfg or {}
    raw = (os.environ.get("RIG_SWITCH_LOG") or cfg.get("rig_switch_log") or "").strip()
    return os.path.expanduser(raw or DEFAULT_LOG_PATH)


def log_switch(who, frm, to, result, cfg=None):
    """Append one switch attempt to the log file AND to stdout. Never raises."""
    line = (f"{datetime.now().strftime('%Y-%m-%dT%H:%M:%S')} "
            f"who={(who or '?').strip() or '?'} from={frm or '?'} to={to} result={result}")
    path = log_path(cfg)
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def target_for_label(label, url=""):
    """Map a backend's label/url to a rig-switch `to` value, or None."""
    text = f"{label or ''} {url or ''}".lower()
    if "strata" in text:
        return "strata"
    if "unc" in text or "restricted" in text:
        return "unc"
    if "qwen" in text or "8090" in text:
        return "qwen"
    return None


# --- HTTP helpers (the seams tests patch) -----------------------------------

def http_post(url, headers, body, timeout=15):
    return requests.post(url, json=body, headers=headers, timeout=timeout)


def http_get(url, headers, timeout=15):
    return requests.get(url, headers=headers, timeout=timeout)


def refusal_view(body, raw_text="", frm=None):
    """Shape a 409 refusal body into the message the UI shows.

      hold    -> "running X until HH:MM" — rig-switch's min_hold_s window,
                 from the epoch in `until` and the last switch target in
                 `running`;
      confirm -> "rig busy, try in a minute" — a chat is in progress; the
                 running model goes out as `running` so the UI offers it;
      others  -> verbatim (job_running, ...).

    A refusal is never re-sent: there is no force path.
    """
    err = (body or {}).get("error")
    if err == "hold":
        running = body.get("running") or frm or "a model"
        try:
            until = times.clock(float(body.get("until"))) or None
        except (TypeError, ValueError):
            until = None
        message = (f"running {running} until {until}" if until
                   else f"rig is held; {running} was just switched")
        return {"error": "hold", "message": message, "running": running,
                "until": body.get("until")}
    if err == "confirm":
        view = {"error": "confirm", "message": "rig busy, try in a minute"}
        if body.get("warnings"):
            view["warnings"] = body["warnings"]
        return view
    if err:
        return body
    return {"error": "refused",
            "message": (raw_text or "rig-switch refused the switch")[:200]}


def do_switch(to, cfg=None, keep_default=True, progress=None, who=None, inst=None):
    """Switch one instance's machine, then follow /api/job until it finishes.

    One switch per process at a time: concurrent callers wait on the module
    lock, so two picks never double-post. Hold timing is rig-switch's job —
    its min_hold_s window refuses with 409 "hold" (shown as "running X
    until HH:MM") and a busy chat refuses with 409 "confirm" (shown as
    "rig busy, try in a minute"). Refusals are never re-sent.

    Returns one of:
      {"job": job_dict}             — finished job (state "ok" or "failed")
      {"refused": view, "code": 409, "running": on_4060_or_None}
                                   — rig-switch refused (hold, busy chat,
                                     job already running); `view` carries
                                     the message to show
      {"error": str}               — anything else (unreachable, bad token, ...)

    `progress` is an optional callable invoked with the job dict while it
    runs, so the UI can show progress; it never sees the token. `who` is the
    signed-in user's email, logged with every switch. `inst` picks the
    instance to switch ({"name", "url", optional "token_env"} from
    instances()); without it the default instance is switched. The catalog
    cache is invalidated once the job finishes.
    """
    cfg = cfg or {}
    inst = inst or {}
    url = str(inst.get("url") or "").strip() or base_url(cfg)
    reason = dev_guard(url) if url else "RIG_SWITCH_URL is not set"
    if reason:
        return {"error": reason}
    tok = token_for(inst, cfg)
    if not tok:
        return {"error": "rig-switch token is not available (RIG_SWITCH_TOKEN)"}
    headers = {"Authorization": f"Bearer {tok}"}

    with _switch_lock:
        frm = current(cfg, inst)
        try:
            r = http_post(f"{url}/api/switch", headers,
                          {"to": to, "keep_default": bool(keep_default)})
        except Exception as e:
            out = {"error": f"rig-switch not reachable at {url}: {e}"}
            log_switch(who, frm, to, "error:unreachable", cfg)
            return out
        if r.status_code == 409:
            try:
                body = r.json() or {}
            except ValueError:
                body = {}
            view = refusal_view(body, r.text[:200], frm)
            log_switch(who, frm, to, f"refused:{view.get('error') or 'unknown'}", cfg)
            return {"refused": view, "code": 409, "running": frm or view.get("running")}
        if r.status_code != 202:
            out = {"error": f"rig-switch rejected the switch (HTTP {r.status_code})"}
            log_switch(who, frm, to, f"error:http{r.status_code}", cfg)
            return out
        job = (r.json() or {}).get("job") or {}

        deadline = time.monotonic() + JOB_TIMEOUT_SECONDS
        reported = False
        while job.get("state") == "running" and time.monotonic() < deadline:
            time.sleep(POLL_SECONDS)
            try:
                jr = http_get(f"{url}/api/job", headers, timeout=10)
                job = (jr.json() or {}).get("job") or job
            except Exception:
                break  # keep the last job dict; the error surfaces below
            if progress:
                try:
                    progress(job)
                except Exception:
                    pass
                reported = True
        if progress and not reported and job.get("state") != "running":
            try:
                progress(job)
            except Exception:
                pass
        invalidate_catalogs()  # the machine's state just changed; re-probe next time
        state = job.get("state")
        if state == "running":
            out = {"error": "lost track of the job (no answer from /api/job)", "job": job}
            log_switch(who, frm, to, "lost", cfg)
            return out
        log_switch(who, frm, to, state or "unknown", cfg)
        return {"job": job}