"""Gateway mode — one rig-gateway in front of every machine, for every app.

Set `AIUI_GATEWAY_URL` (and `AIUI_GATEWAY_KEY`) and the Chat page,
and the two CLI apps all talk to that single
OpenAI-compatible endpoint instead of reaching engines directly. Gateway mode
is a *mode*, not an extra backend: while it is on nothing here reads
`llm_backends`, `RIG_SWITCHES`, a rig-switch token or an engine URL, and the
old paths stay exactly as they were for when it is off.

What the gateway tells us, and what we do with it:

  * `/catalog` lists the machines this key may use, each with its chat models
    (state: active / inactive / missing) and its families. The gateway already
    applied the key's permissions, so nothing here filters a listing again —
    what is listed is what may be asked for.
  * `vision` (and `thinking`, when a catalogue ever carries it) is a
    capability. An app offers an image upload only for a model that has it.
    When the catalogue says nothing about a model, the name patterns in
    config.json (`model_capabilities`) are the fallback — and only then.
  * `/v1/chat/completions` takes the full id, `main/strata`. A model that is
    not running is started by the gateway (about two minutes) or refused with
    409; `Refused` carries that reply through, `offer_running()` puts the
    models that *are* running one click away.

`sidebar()` is the one picker of admin mode, and it keeps the
choice in `st.session_state`, so changing pages keeps the machine and the model.
The module never imports streamlit at module level (the CLI apps use it too);
the functions that render import it inside themselves.

Two keys, one per kind of session. `AIUI_GATEWAY_KEY` is the shared key
every session carries unless the deployment mounts `AIUI_GATEWAY_OWNER_KEY`
— the key of the gateway identity created with `--switch` —
and the signed-in address is listed in `AIUI_OWNERS`; everyone else (and
the CLI apps, which have no signed-in session) falls back to the shared
key. A session on a key without --switch may not ask for a stopped model
to start — the gateway refuses it with "may not switch it" — so the
pickers grey a stopped model out for those sessions and the pages never
send such a request. Both keys are read from the environment and put in a
request header, nowhere else: never in config, never in a log line, never
in an error message.
"""
from __future__ import annotations

import datetime
import fnmatch
import hashlib
import math
import os
import re
import time

import requests

import times
import ui_mode

ENV_URL = "AIUI_GATEWAY_URL"
ENV_KEY = "AIUI_GATEWAY_KEY"
ENV_KEY_OWNER = "AIUI_GATEWAY_OWNER_KEY"   # the --switch identity; mounted only where its secret exists
ENV_PROXY = "AIUI_RIG_PROXY"

CATALOG_TIMEOUT = 10        # seconds for /catalog
REQUEST_TIMEOUT = 900       # a cold model takes ~2 min to load before a token
SWITCH_HINT = "starts in ~2 min"
# What the Model box says for a stopped model on a session whose key may not
# start it: the gateway would refuse the request, so it is not offered.
NOT_AVAILABLE = "not available right now"
# The session key require_login() stashes the signed-in address under: the
# one thing that decides whether a session's requests carry the owner key,
# and — through end_user_header() — the address X-Rig-End-User names.
SESSION_EMAIL_KEY = "signed_in_email"

# The gateway's email rule (rig-gateway's check_subject): a stashed address is
# only ever sent as X-Rig-End-User when it looks like an email address.
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")

# A machine's catalogue name -> what the picker shows. Anything else is shown
# as the gateway named it.
MACHINE_LABELS = {"main": "Main rig", "main-rig": "Main rig", "rig": "Main rig"}

# rig-switch states -> what the Model dropdown says next to the model.
STATE_LABELS = {"active": "running", "starting": "starting", "inactive": "available",
                "missing": "not installed", "out_of_service": "out of service"}

# A machine the admin took out of service (rig-gateway M1/M2): its models are
# listed with this state and the admin's note, and a chat to one is refused
# with a 503 carrying this code.
OOS_STATE = "out_of_service"
OOS_CODE = "machine_out_of_service"

_cache = {"key": None, "cat": None, "err": None, "at": 0.0}


# --- mode --------------------------------------------------------------------

def enabled(cfg=None) -> bool:
    """Gateway mode is on when AIUI_GATEWAY_URL is set."""
    return bool(os.environ.get(ENV_URL, "").strip())


def base_url(cfg=None) -> str:
    """The gateway's root, without a trailing slash and without /v1."""
    url = os.environ.get(ENV_URL, "").strip().rstrip("/")
    return url[:-3].rstrip("/") if url.endswith("/v1") else url


def v1_url(cfg=None) -> str:
    """What an OpenAI client is pointed at."""
    return base_url(cfg) + "/v1"


def owner_key() -> str:
    """The owner identity's key (AIUI_GATEWAY_OWNER_KEY), or "" where the
    deployment mounts no such secret — every session then rides
    AIUI_GATEWAY_KEY, exactly as before the owner key existed."""
    return os.environ.get(ENV_KEY_OWNER, "").strip()


def signed_in_email() -> str:
    """The address require_login() stashed for this session, or "" outside a
    Streamlit run: the CLI apps have no signed-in session and never carry the
    owner key."""
    try:
        import streamlit as st
        return str(st.session_state.get(SESSION_EMAIL_KEY) or "").strip().lower()
    except Exception:
        return ""


def using_owner_key(email=None) -> bool:
    """True when this session's requests carry the owner key: the signed-in
    address is listed in AIUI_OWNERS *and* the deployment mounts
    AIUI_GATEWAY_OWNER_KEY. The owner identity is the one created with
    --switch, so only these sessions may ask for a stopped
    model to start; every other session falls back to AIUI_GATEWAY_KEY."""
    e = (email if email is not None else signed_in_email()).strip().lower()
    return bool(e) and e in ui_mode.owners() and bool(owner_key())


def can_switch() -> bool:
    """May this session ask for a stopped model to start? Only a session on
    the owner key carries --switch; the gateway refuses every other key with
    "may not switch it", so the pickers grey stopped models out for the rest."""
    return using_owner_key()


def send_block(model_id, state) -> str | None:
    """Why a request for this model must not leave the app, or None: a stopped
    model on a session whose key cannot start it. The pages stop here instead
    of sending a request the gateway would refuse with "may not switch it"."""
    if str(state) == "inactive" and not using_owner_key():
        return (f"`{model_id}` is {NOT_AVAILABLE} — this key cannot start a "
                "stopped model. Select a running model.")
    return None


def api_key(cfg=None) -> str:
    """The key this session's requests carry: the owner key when the
    signed-in address is in AIUI_OWNERS and the deployment mounts
    AIUI_GATEWAY_OWNER_KEY, AIUI_GATEWAY_KEY for everyone else. Read from the
    environment and put in a request header, nowhere else: never in config,
    never in a log line, never in an error message."""
    if using_owner_key():
        return owner_key()
    return os.environ.get(ENV_KEY, "").strip()


def end_user_header(email=None) -> dict:
    """The X-Rig-End-User header for this session: the signed-in address, so
    the gateway logs every chat under the user who is really driving — but
    only when it is one. Outside a signed-in Streamlit run (the CLI apps),
    or for an address that is not an email, the header is absent and the
    request goes exactly as it went before. The gateway decides what to do
    with a header it recognises; nothing here trusts it."""
    try:
        text = str(email if email is not None else signed_in_email()).strip()
    except Exception:
        return {}
    if not text or not EMAIL_RE.match(text) or len(text) > 200:
        return {}
    return {"X-Rig-End-User": text}


def headers() -> dict:
    key = api_key()
    out = dict(end_user_header())
    if key:
        out["Authorization"] = f"Bearer {key}"
    return out


def proxy(cfg=None) -> str:
    """The sidecar's HTTP proxy for every call to the rig (AIUI_RIG_PROXY).

    On Cloud Run the rig is only reachable through the Tailscale sidecar
    sharing the pod's network namespace, whose outbound proxy (localhost:1055)
    is the one door — the same mechanism llm_backend.proxies() applies in
    direct mode. Empty means "direct": a dev machine already on the tailnet.
    """
    return os.environ.get(ENV_PROXY, "").strip()


def proxies(cfg=None) -> dict | None:
    """The requests-style proxy mapping, or None when no proxy is set."""
    p = proxy(cfg)
    return {"http": p, "https": p} if p else None


_httpx_clients: dict = {}


def _proxy_http_clients(timeout: float):
    """(sync, async) httpx clients pointed at the sidecar proxy, one pair per
    timeout so a rerun reuses the connection pool instead of leaking one.
    (None, None) when no proxy is set."""
    p = proxy()
    if not p:
        return None, None
    import httpx
    pair = _httpx_clients.get((p, timeout))
    if pair is None:
        pair = (httpx.Client(proxy=p, timeout=timeout),
                httpx.AsyncClient(proxy=p, timeout=timeout))
        _httpx_clients[(p, timeout)] = pair
    return pair


def invalidate(force: bool = False) -> None:
    """Drop the cached catalogue (the refresh button, and after a refusal)."""
    if force:
        _cache.update(key=None, cat=None, err=None, at=0.0)


# --- the one network seam, so tests can replace it ---------------------------

def http_get(url, timeout, headers=None, proxies=None):
    return requests.get(url, timeout=timeout, headers=headers, proxies=proxies)


def get_json(path, timeout=CATALOG_TIMEOUT):
    """(parsed body | None, error). The error never carries the key."""
    try:
        resp = http_get(base_url() + path, timeout, headers(), proxies=proxies())
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"
    if resp.status_code != 200:
        return None, f"HTTP {resp.status_code} from {path}"
    try:
        return resp.json(), None
    except Exception as e:
        return None, f"bad JSON from {path}: {e}"


def count_request() -> bool:
    """Put one request on this person's daily usage; False when that failed.

    The gateway counts what it is asked: any request with X-Rig-End-User is one line of
    its usage log, and one of the person's requests that day. It has no route for work
    done elsewhere, so this is a listing, never the cached one. It adds no tokens."""
    return get_json("/catalog")[1] is None


def catalog(force: bool = False):
    """(catalogue | None, error). Cached for CATALOG_TIMEOUT seconds.

    The cache is keyed on the URL and on a hash of the key, so switching keys
    or gateways never serves one machine's listing for another.
    """
    now = time.monotonic()
    want = hashlib.sha256((base_url() + "\0" + api_key()).encode()).hexdigest()
    if not force and _cache["key"] == want and now - _cache["at"] < CATALOG_TIMEOUT:
        return _cache["cat"], _cache["err"]
    cat, err = get_json("/catalog")
    if err is None and not isinstance(cat, dict):
        cat, err = None, "the gateway sent no catalogue"
    _cache.update(key=want, cat=cat if err is None else None, err=err, at=now)
    return _cache["cat"], _cache["err"]


# --- what the catalogue says -------------------------------------------------

def machine_label(name) -> str:
    return MACHINE_LABELS.get(str(name).strip().lower(), str(name))


def machines(cat=None) -> list[dict]:
    """The machines this key may use, in the gateway's order."""
    cat = cat if cat is not None else _cache["cat"]
    out = []
    for m in (cat or {}).get("machines") or []:
        if isinstance(m, dict) and m.get("name"):
            out.append(m)
    return out


def machine(name, cat=None) -> dict | None:
    for m in machines(cat):
        if str(m.get("name")) == str(name):
            return m
    return None


def chat_models(m) -> list[dict]:
    """One machine's models, as listed. The gateway lists chat models only."""
    return [x for x in (m or {}).get("models") or [] if isinstance(x, dict) and x.get("id")]


def families(m) -> list[dict]:
    """One machine's families, with the vision each one has.

    A family is one id that whichever member runs answers; the gateway says
    whether *all* its members see, so the picker can say so too.
    """
    sees = (m or {}).get("family_vision") or {}
    return [{"id": f"{m.get('name')}/{name}", "name": str(name),
             "vision": bool(sees.get(name))}
            for name in ((m or {}).get("families") or []) if name]


def model_by_id(m, model_id):
    for x in chat_models(m):
        if str(x.get("id")) == str(model_id):
            return x
    return None


def state_of(model) -> str:
    return str((model or {}).get("state") or "?")


def state_label(model, switch=None) -> str:
    """What the dropdown puts next to a model: running, available (switch ~2
    min), not available right now, starting, or not installed.

    `switch` says whether this session's key may start a stopped model (only
    the owner key carries --switch): a session it cannot gets "not available
    right now" instead of "available · switch ~2 min", because offering it
    would be offering a request the gateway refuses. `None` keeps the words
    as they were (the CLI apps read states their own way)."""
    state = state_of(model)
    if state == "active":
        return "running"
    if state == OOS_STATE:
        return "out of service"
    if state == "missing":
        return "not installed"
    if state == "inactive":
        return NOT_AVAILABLE if switch is False else f"available · {SWITCH_HINT}"
    return STATE_LABELS.get(state, state)


def caps_of(model, cfg=None) -> list:
    """["vision", "thinking", …] for one listed model — the same shape the
    direct-backend mode's `model_caps()` returns, so a page reads capabilities
    one way either way.

    The catalogue decides. A field it does not carry falls back to the name
    patterns in config.json (`model_capabilities`, as the direct mode has
    always used) — the gateway has the last word whenever it speaks.
    """
    listed = _caps_from_name(cfg, str((model or {}).get("id") or ""))
    out = [cap for cap in ("vision", "thinking")
           if bool((model or {}).get(cap, cap in listed))]
    return out


def _caps_from_name(cfg, model_id) -> list:
    """The config's name patterns, for a model the catalogue says nothing about."""
    if not cfg or not model_id:
        return []
    for pattern, caps in (cfg.get("model_capabilities") or {}).items():
        if fnmatch.fnmatch(model_id, pattern) or fnmatch.fnmatch(model_id.split("/")[-1], pattern):
            return list(caps)
    return []


def _selectable(entry, switch) -> bool:
    """May this session ask for this entry? A stopped model needs --switch,
    which only the owner key carries; every other listed state stays
    selectable (the gateway answers a refusal with its own words)."""
    if (entry or {}).get("state") == OOS_STATE:
        return False            # the machine is out of service: never a pick
    return switch is not False or (entry or {}).get("state") != "inactive"


def out_of_service_message(entry) -> str | None:
    """"CA-1 is out of service: <note>" for a menu entry on a machine that is
    out, the sentence the gateway itself answers with; None otherwise."""
    if (entry or {}).get("state") != OOS_STATE:
        return None
    who = str(entry.get("group") or entry.get("machine") or "This machine")
    note = str(entry.get("note") or "").strip()
    return f"{who} is out of service: {note}" if note else f"{who} is out of service"


def default_model(m, preferred=None, switch=None):
    """The id to open on: the preferred one when listed *and* selectable by
    this session, else the running one, else the first. Never a model the
    gateway did not list, and never a stopped one on a key that cannot start
    it — that would be a request the gateway refuses."""
    models = chat_models(m)
    if not models:
        return None
    if preferred:
        for x in models:
            if (str(x.get("id")) == str(preferred) or str(x.get("label")) == str(preferred)) \
                    and _selectable(x, switch):
                return str(x["id"])
    for x in models:
        if state_of(x) == "active":
            return str(x["id"])
    return str(models[0]["id"])


def default_choice(cfg=None, preferred=None) -> tuple[str | None, str | None]:
    """(model_id, error) for an app with no picker: the terminal ones.

    The preferred model when the gateway lists it (config.json's `model`, as
    "<machine>/<id>" or a bare id); else the running model of the first machine
    that has one; else the first model listed. Never anything the gateway did
    not list, and never a machine's name the key cannot use.
    """
    cat, err = catalog()
    if cat is None:
        return None, err or "the gateway listed nothing"
    listed = machines(cat)
    if not listed:
        return None, "this key may use no machine"
    want = str(preferred or "").strip()
    for m in listed:
        for model in chat_models(m):
            mid = str(model.get("id"))
            if want and (want == mid or want == f"{m.get('name')}/{model.get('label')}"):
                return mid, None
    for m in listed:
        for model in chat_models(m):
            if state_of(model) == "active":
                return str(model["id"]), None
    first = chat_models(listed[0])
    return (str(first[0]["id"]), None) if first else (None, "no chat models listed")


# --- clients -----------------------------------------------------------------

def client(cfg=None, timeout=REQUEST_TIMEOUT):
    """(openai.OpenAI | None, error) aimed at the gateway's /v1."""
    if not enabled(cfg):
        return None, "gateway mode is off (set AIUI_GATEWAY_URL)"
    try:
        import openai
    except ImportError as e:
        return None, f"openai is not installed: {e}"
    http_client, _ = _proxy_http_clients(timeout)
    extra = {"http_client": http_client} if http_client is not None else {}
    end = end_user_header()
    if end:
        extra["default_headers"] = end
    return openai.OpenAI(base_url=v1_url(cfg), api_key=api_key(cfg) or "EMPTY",
                         timeout=timeout, max_retries=0, **extra), None


def chat_openai_kwargs(cfg=None) -> tuple[dict | None, str | None]:
    """Kwargs for langchain_openai.ChatOpenAI pointed at the gateway."""
    if not enabled(cfg):
        return None, "gateway mode is off (set AIUI_GATEWAY_URL)"
    # No retries, as in client(): the library would sit out a 429's Retry-After,
    # up to two minutes each time, before the page could say what the limit is.
    kwargs = {"base_url": v1_url(cfg), "api_key": api_key(cfg) or "EMPTY", "max_retries": 0}
    end = end_user_header()
    if end:
        kwargs["default_headers"] = end
    http_client, http_async_client = _proxy_http_clients(REQUEST_TIMEOUT)
    if http_client is not None:
        # Through the sidecar proxy like every other rig call (AIUI_RIG_PROXY).
        kwargs["http_client"] = http_client
        kwargs["http_async_client"] = http_async_client
    return kwargs, None


# --- counting tokens -----------------------------------------------------------

COUNT_TIMEOUT = 20              # the engine takes under a second; the text has to get there
NO_ROUTE_S, NO_ANSWER_S = 600, 60       # how long the route is not tried again
_no_count_until = 0.0


def count_tokens(model_id, text, cfg=None) -> int | None:
    """The tokens this model's engine makes of `text`, by the gateway's POST /v1/tokenize;
    None when that cannot be had: a gateway without the route, a model that is not
    running, a limit. The caller then estimates, so nothing is raised or shown."""
    global _no_count_until
    if not enabled(cfg) or time.monotonic() < _no_count_until:
        return None
    try:
        r = requests.post(v1_url(cfg) + "/tokenize", json={"model": str(model_id), "content": text},
                          headers=headers(), proxies=proxies(cfg), timeout=COUNT_TIMEOUT)
        body = r.json()
    except requests.RequestException:       # what is not JSON is one of these too
        _no_count_until = time.monotonic() + NO_ANSWER_S
        return None
    body = body if isinstance(body, dict) else {}
    error = body.get("error") if isinstance(body.get("error"), dict) else {}
    if r.status_code == 404 and not error.get("code"):      # not "model_not_found"
        _no_count_until = time.monotonic() + NO_ROUTE_S
    count = body.get("count")
    return count if r.status_code == 200 and type(count) is int and count > 0 else None


# --- the context window --------------------------------------------------------

# The fields a catalogue entry or the engine's own /v1/models entry may
# declare the context window under, in the order they are read. A gateway
# catalogue entry carries the window the model *runs with* under `context`
# (rig-gateway reads it from that engine's /props); an engine answering
# /v1/models directly uses "context_length". `context_window()` puts the
# engine's own number first either way.
CONTEXT_FIELDS = ("context_length", "max_context_length", "context", "n_ctx")

# The one field that is the engine's own number, ahead of every other source.
ENGINE_CONTEXT_FIELD = "context"


def _tokens(value) -> int | None:
    """A positive token count, or None: a bool, a string and a zero or a
    negative number are not one. A float counts (an engine may send 131072.0)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = int(value)
    return value if value > 0 else None


def context_of(entry) -> int | None:
    """The context window one entry declares, in tokens, or None.

    `entry` is a catalogue model dict or the engine's /v1/models data dict —
    whichever the page has in hand. The first positive number among
    CONTEXT_FIELDS wins; a float counts (an engine may send 131072.0)."""
    for field in CONTEXT_FIELDS:
        value = _tokens((entry or {}).get(field))
        if value is not None:
            return value
    return None


def _catalog_entry(model_id) -> dict | None:
    """The cached catalogue's model entry for `model_id` (by id or live_id),
    or None when the catalogue does not list it."""
    cat = _cache["cat"] or {}
    for m in cat.get("machines") or []:
        for e in (m or {}).get("models") or []:
            if isinstance(e, dict) and (str(e.get("id")) == str(model_id)
                                        or str(e.get("live_id") or "") == str(model_id)):
                return e
    return None


def context_window(model_id, entry=None, cfg=None) -> int | None:
    """The model's context window in tokens, or None when nothing declares one.

    Sources, in order — the engine's own number always comes first, and a
    hand-written one never overrides it:

    1. `entry`, when the page has one: the engine's own /v1/models data dict
       in direct mode (llm_backend.model_detail).
    2. The cached gateway catalogue's `context` for this model — the window
       its engine *started with*, which the gateway read from that engine's
       /props (n_ctx). Only the running model carries it, and only when the
       engine answered; this is the number the meter is drawn against.
    3. Anything else the catalogue entry declares (CONTEXT_FIELDS) — an older
       gateway, or a rig-switch field passed through as it came.
    4. config.json's `model_context` map — `{"<model id or pattern>": tokens}`,
       fnmatch against the full id and its bare name, first match wins. Last
       because it is a guess about the server, written down beside it: with no
       engine to ask, it is the only number there is, and the page puts
       a dash in its meter when nothing at all answers.
    """
    listed = _catalog_entry(model_id)
    found = context_of(entry) if entry is not None else None
    if found is None:
        # What the gateway read from that engine's own /props: the window the
        # model runs with, ahead of any number written down beside the rig.
        found = _tokens((listed or {}).get(ENGINE_CONTEXT_FIELD))
    if found is None:
        found = context_of(listed)         # anything else the catalogue lists
    if found is not None:
        return found
    table = (cfg or {}).get("model_context") or {}
    if not isinstance(table, dict):
        return None
    bare = str(model_id or "").split("/", 1)[-1]
    for key, value in table.items():
        value = _tokens(value)
        if value is None:
            continue
        if fnmatch.fnmatch(str(model_id or ""), str(key)) \
                or fnmatch.fnmatch(bare, str(key)):
            return value
    return None


# --- loading a stopped model on purpose ----------------------------------------

LOAD_MSG_KEY = "gw_load_started"     # (model, wait seconds) carried over one rerun
LOAD_NOTE = ("For best results, start a new session after changing models. "
             "Models differ in context length and behaviour.")


def start_timeout_of(entry) -> int | None:
    """The seconds the catalogue says starting this model takes, or None when
    it does not say. A rig-switch field, passed through as it came."""
    value = (entry or {}).get("start_timeout")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = int(value)
    return value if value > 0 else None


def _wait_phrase(wait: int | None) -> str:
    """The expected-wait words: the catalogue's own seconds when it gives
    any, a plain "a few minutes" when it does not."""
    if not wait:
        return " — this usually takes a few minutes"
    minutes = max(1, round(wait / 60))
    return f" — usually ready in about {minutes} minute{'s' if minutes != 1 else ''}"


def load_model(model_id, cfg=None):
    """Start a stopped model now, through the gateway's /switch door.

    (body, error): the 202's {"job": …} and None when the gateway accepted;
    None and the gateway's own words on a refusal (a key without --switch, a
    hold, a busy rig). Never raises — an unreachable gateway is just another
    error string, like every other failure here.
    """
    try:
        r = requests.post(base_url(cfg) + "/switch",
                          json={"model": str(model_id)},
                          headers=headers(), proxies=proxies(cfg),
                          timeout=60)
    except requests.RequestException as e:
        return None, f"the gateway did not answer ({type(e).__name__})"
    body = None
    try:
        body = r.json()
    except ValueError:
        pass
    if r.status_code in (200, 201, 202):
        return (body if isinstance(body, dict) else {}), None
    message = ""
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            message = str(err.get("message") or err.get("code") or "")
        elif isinstance(err, str):
            message = err
    return None, message or f"the gateway refused the request (HTTP {r.status_code})"


def render_load_panel(pick, cfg=None, conversation_tokens=None) -> None:
    """The Load model panel beside a stopped pick: the note, the target's
    context length (with a warning when the conversation already outgrows
    it), and the button that starts the model now instead of on the next
    send. Renders nothing when the pick runs, is a family with no state of
    its own, or this key may not switch — those keep the picker's own
    "not available right now" wording and stay unselectable.
    """
    import streamlit as st
    if pick is None or not pick.starting or not can_switch():
        return
    entry = _catalog_entry(pick.model) or {}
    wait = start_timeout_of(entry)
    st.caption(LOAD_NOTE)
    ctx = context_window(pick.model, cfg=cfg)
    if ctx:
        st.caption(f"Context window: {ctx:,} tokens.")
        if conversation_tokens and conversation_tokens > ctx:
            st.warning(f"This conversation is already about {conversation_tokens:,} "
                       f"tokens — more than the {ctx:,}-token window of "
                       f"`{pick.model}`. Start a new session, or compact first.")
    started = st.session_state.pop(LOAD_MSG_KEY, None)
    if started:
        model, wait = started
        st.success(f"`{model}` is loading{_wait_phrase(wait)}.")
    if st.button("Load model", key="gw_load_model", type="primary",
                 help=f"Start `{pick.model}` now{_wait_phrase(wait)}"):
        with st.spinner(f"Starting `{pick.model}`…"):
            _body, err = load_model(pick.model, cfg)
        if err:
            st.error(f"The model could not be started: {err}")
        else:
            invalidate(force=True)
            st.session_state[LOAD_MSG_KEY] = (pick.model, wait)
            st.rerun()


# --- refusals ----------------------------------------------------------------

class Refused(Exception):
    """A 409 from the gateway: hold, busy, or a model this key may not start.

    `body` is the gateway's own error object, kept as it came: the page shows
    its message as-is rather than rewording a refusal it does not understand.
    """

    def __init__(self, status: int, body: dict | None, raw: str = ""):
        self.status = status
        self.body = body if isinstance(body, dict) else {}
        self.error = self.body          # refusal_from() already unwrapped the envelope
        self.raw = raw
        super().__init__(self.message)

    @property
    def message(self) -> str:
        return str(self.error.get("message") or self.error.get("code") or self.raw
                   or "the gateway refused")

    @property
    def code(self) -> str:
        return str(self.error.get("code") or "")

    @property
    def running(self) -> list:
        """Full ids that are running on the machine, as the gateway lists them."""
        out = self.error.get("running")
        return [str(x) for x in out] if isinstance(out, list) else []

    @property
    def hold_until(self):
        return self.error.get("hold_until")


def refusal_from(exc) -> Refused | None:
    """A gateway reply carried as an error: a 409 hold, a 403, a 503 that ran
    out of time — or None when the failure never reached the gateway.

    The OpenAI client hands over the *inner* error object (`{"message", "code",
    "running", ...}`); a raw HTTP body carries the `{"error": {...}}` envelope.
    Both are unwrapped here so a page shows one shape either way.
    """
    status = getattr(exc, "status_code", None)
    if status is None:
        status = getattr(getattr(exc, "response", None), "status_code", None)
    if status is None:
        return None
    body = getattr(exc, "body", None)
    if not isinstance(body, dict):
        resp = getattr(exc, "response", None)
        try:
            body = resp.json()
        except Exception:
            body = {}
    if isinstance(body.get("error"), dict):
        body = body["error"]
    if int(status) == 429 and body.get("retry_after_s") is None:
        after = getattr(getattr(exc, "response", None), "headers", None) or {}
        after = str(after.get("Retry-After") or "").strip()
        if after.isascii() and after.isdigit():
            body = {**body, "retry_after_s": int(after)}
    return Refused(int(status), body, raw=str(exc))


def refusal_lines(ref: Refused) -> list[str]:
    """The refusal as the page shows it: the gateway's words, then what runs."""
    lines = [_without_iso(ref.message) if ref.status == 429 else ref.message]
    if ref.running:
        lines.append("Currently running: " + ", ".join(ref.running)
                     + " — select one of those, or wait for the hold to lift.")
    if ref.hold_until is not None:
        held = _seconds_until(ref.hold_until)       # a number long gone by is no time
        until = times.shown(time.time() + held) if held is not None and held > -86400 else ref.hold_until
        lines.append(f"Held until {until}.")
    return lines


# --- the 429s: which limit said no, and in whose words ------------------------
#
# The gateway measures a chat against more than one thing at once — the app's
# own window and the person behind it — and names the one that refused in
# `error.code`. What a user is told depends on which it was: a person's own
# limit is theirs and worth saying out loud ("you have reached your limit of
# 60 requests per minute"), while the app's shared ceiling belongs to nobody in
# particular and reads as a busy service. The gateway's own sentence is kept as
# the fallback, so a code this module has never seen still says something true.

PERSON_RATE_CODE = "person_rate_limited"
PERSON_TOKENS_CODE = "person_daily_tokens"
PERSON_CODES = (PERSON_RATE_CODE, PERSON_TOKENS_CODE)
# The app identity's own counters, and a rig key's: shared ceilings, not the
# user's doing.
BUSY_CODES = ("app_rate_limited", "app_daily_tokens", "rate_limit_exceeded",
              "quota_exceeded")
BUSY_MESSAGE = "The service is busy right now. Please try again shortly."

# Older gateways say it in the message only: "(60 per minute), resets in 42.5s"
# for a rate, "(200000 tokens), resets at <time>" for a day.
_RATE_RE = re.compile(r"\(\s*([0-9][0-9,]*(?:\.[0-9]+)?)\s*per minute", re.I)
_WAIT_RE = re.compile(r"resets in\s+([0-9][0-9,]*(?:\.[0-9]+)?)\s*s", re.I)
_TOKENS_RE = re.compile(r"\(\s*([0-9][0-9,]*)\s*tokens", re.I)
_ISO_RE = re.compile(r"\d{4}-\d\d-\d\d[T ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:Z|[+-]\d\d:?\d\d)?")


def _fmt_number(raw) -> str:
    """"200000" as "200,000"; anything else as it came."""
    text = str(raw or "").strip()
    return f"{int(text):,}" if text.isascii() and text.isdigit() else text


def _limit_number(ref: Refused, said: re.Pattern) -> str:
    """How big the limit is: the `limit` field, else the message's; "" if neither."""
    limit = ref.error.get("limit")
    if isinstance(limit, (int, float)) and not isinstance(limit, bool) and 0 < limit < 1e15:
        return _fmt_number(f"{limit:.15g}")
    found = said.search(str(ref.error.get("message") or ""))
    return _fmt_number(found.group(1)) if found else ""


def _seconds_until(value) -> float | None:
    """From now to a time given as an epoch or as ISO 8601; None if it is neither."""
    try:
        if isinstance(value, bool) or not value:
            return None
        text = str(value).strip()
        if re.fullmatch(r"\d+(\.\d+)?", text):
            at = float(text)
        else:
            when = datetime.datetime.fromisoformat(text)
            at = (when if when.tzinfo else when.replace(tzinfo=datetime.timezone.utc)).timestamp()
        return at - time.time()
    except (ValueError, OverflowError):
        return None


def _wait_s(ref: Refused) -> float | None:
    """Seconds until the limit is back, from the first place that says so."""
    wait = ref.error.get("retry_after_s")
    if isinstance(wait, (int, float)) and not isinstance(wait, bool) and 0 <= wait < 1e9:
        return float(wait)
    said = str(ref.error.get("message") or "")
    stamp = _ISO_RE.search(said)
    for value in (ref.error.get("resets_at"), ref.error.get("reset_time"),
                  stamp and stamp.group(0)):
        left = _seconds_until(value)
        if left is not None:
            return left
    found = _WAIT_RE.search(said)
    return float(found.group(1).replace(",", "")) if found else None


def _duration(seconds: float) -> str:
    """"40 seconds", "12 min", "6 h 12 min": rounded up, so nobody is told to
    come back too early, and never nothing."""
    whole = max(1, math.ceil(seconds))
    if whole <= 90:
        return f"{whole} second{'' if whole == 1 else 's'}"
    hours, minutes = divmod(math.ceil(whole / 60), 60)
    return " ".join(part for part in (f"{hours} h" if hours else "",
                                      f"{minutes} min" if minutes else "") if part)


def _without_iso(text: str) -> str:
    """The gateway's own sentence with its times as a person says them."""
    def relative(m):
        left = _seconds_until(m.group("at"))
        if left is None:
            return "later"
        return "now" if left <= 0 else f"in {_duration(left)}"
    return re.sub(rf"(?:\bat\s+)?(?P<at>{_ISO_RE.pattern})", relative, text)


def oos_message(ref: Refused) -> str | None:
    """A 503 machine_out_of_service as the page says it: the gateway's own
    sentence ("CA-1 is out of service: <note>"), or None for any other refusal."""
    if str(getattr(ref, "code", "") or "") != OOS_CODE:
        return None
    return str(ref.error.get("message") or "").strip() or "This machine is out of service."


def limit_message(ref: Refused) -> str | None:
    """A 429 in words a person can act on, or None when this is not a limit.

    The number and the wait come from the gateway's fields (`limit`, `window`,
    `retry_after_s`, `resets_at`), or from an older gateway's message; when it
    says neither, the sentence falls back to what the code alone can honestly
    claim. Times are relative: the reader need not know the gateway's clock.
    """
    if getattr(ref, "status", None) != 429:
        return None
    code = str(ref.code or "")
    if code in BUSY_CODES:
        if ref.error.get("retry_after_s") is None:
            return BUSY_MESSAGE
        wait = _wait_s(ref)
        return (BUSY_MESSAGE if wait is None else
                f"The service is busy right now. Try again in {_duration(wait)}.")
    if code not in PERSON_CODES:
        return None
    wait = _wait_s(ref)
    window = ref.error.get("window")
    if window not in ("minute", "day"):
        window = "day" if code == PERSON_TOKENS_CODE else "minute"
    if window == "day":
        used = _limit_number(ref, _TOKENS_RE)
        line = (f"You have used today's {used} tokens." if used
                else "You have used today's token allowance.")
        if wait is None:
            return line
        return line + (f" The limit resets in {_duration(wait)}." if wait > 0
                       else " The limit has just reset: try again.")
    rate = _limit_number(ref, _RATE_RE)
    line = (f"You have reached your limit of {rate} "
            f"request{'' if rate == '1' else 's'} per minute." if rate else
            "You have reached your request limit for this minute.")
    return line + (" Try again in a moment." if wait is None else
                   f" Try again in {_duration(wait)}.")


# --- the user-mode picker: the chat menu, one entry per machine that runs a model --

def machine_group(m) -> str:
    """How the menu names a machine: its display name, and nothing else —
    "CA-1", never "CA-1 · Montréal".

    The catalogue's `name` is already the display name (the gateway never sends
    a machine's internal one). The location is the map's business — server_map
    reads `location_label` off the catalogue itself — and a menu line has room
    for the model's label, the machine and its state, not a fourth thing.
    """
    m = m or {}
    return str(m.get("display_name") or m.get("name") or "").strip()


def model_entries(cat=None) -> list:
    """The chat menu's list: every machine's chat models, in the catalogue's
    machine order, each entry on the machine that runs it.

    A family is never an entry of its own. `any/<family>` says which models
    *may* answer, not where the answer comes from, and a pick has to name one
    machine (P3) — the same model on two machines is therefore two entries,
    each under its own machine.

    Each entry: id (what a request carries, "<machine>/<model>"), label,
    state, vision, kind ("model"), machine, group (the machine's display name,
    as the line names it) and the catalogue entry itself.
    """
    cat = cat if cat is not None else _cache["cat"]
    out = []
    for m in machines(cat):
        group = machine_group(m)
        for x in chat_models(m):
            out.append({"id": str(x["id"]), "label": str(x.get("label") or x["id"]),
                        "state": state_of(x), "vision": bool(x.get("vision")),
                        "kind": "model", "machine": str(m.get("name")),
                        "group": group, "entry": x,
                        # why the machine is out: the model's note, else the machine's
                        "note": x.get("note") or m.get("note")})
    return out


def duplicate_labels(entries) -> list:
    """Labels two entries *on one machine* would show alike — reported, never
    papered over with an invented name. (The box appends the id only so the
    widget stays unambiguous; the report is the honest fix. Two machines may
    list the same label without a clash: the group tells them apart.)"""
    seen = {}
    for e in entries:
        key = (str(e.get("group") or ""), e["label"])
        seen[key] = seen.get(key, 0) + 1
    return sorted({label for (_group, label), n in seen.items() if n > 1})


def model_options(entries, switch=None) -> list:
    """The Model box's options, one line per entry: the catalogue's label, the
    machine that runs it, then its state —
    "Qwen4 · 1M context · CA-1 — running". The machine comes after the label
    because the label is what a person picked last time and the machine is
    what tells two of them apart; the state closes the line. A line with no
    machine to name shows its label alone.

    The id is appended only where two entries *on one machine* would show the
    same text (duplicate_labels). `switch` says whether this session may start
    a stopped model: for one that may not, a stopped model reads
    "not available right now" instead of "available · switch ~2 min"."""
    dupes = set(duplicate_labels(entries))
    out = []
    for e in entries:
        head = " · ".join(part for part in (e["label"], str(e.get("group") or "")) if part)
        if e["state"] == OOS_STATE:
            # greyed out: "<label> · CA-1 — out of service: <note>"
            note = str(e.get("note") or "").strip()
            text = f"{head} — out of service" + (f": {note}" if note else "")
        else:
            text = f"{head} — {state_label({'state': e['state']}, switch=switch)}"
        out.append(f"{text} ({e['id']})" if e["label"] in dupes else text)
    return out


def default_entry(entries, preferred=None, switch=None) -> str:
    """The entry to open on: the configured model when listed *and selectable
    by this session*, else the first running one, else the first — in the
    catalogue's machine order, so the first running entry is the first machine
    that has one. A configured name that named a family (`any/…`, or a bare
    label) no longer matches: the menu offers machines' models only."""
    want = str(preferred or "").strip()
    for e in entries:
        if want and (want == e["id"] or want == e["label"]) and _selectable(e, switch):
            return e["id"]
    for e in entries:
        if e["state"] == "active":
            return e["id"]
    for e in entries:
        if _selectable(e, switch):
            return e["id"]
    return entries[0]["id"] if entries else None


def gateway_stream(client, **kwargs):
    """(stream, machine): a streaming completion through the gateway, and the
    machine that answered — the X-Rig-Machine header the gateway puts on every
    chat reply ("" when there is none). The key never leaves the client."""
    raw = client.chat.completions.with_raw_response.create(**kwargs)
    machine = ""
    try:
        machine = str(raw.headers.get("X-Rig-Machine") or "")
    except Exception:
        pass
    return raw.parse(), machine


def speed_part(speed) -> str:
    """The rate and the wait, as they follow the machine's name:
    " · 92 t/s · ttft 1.4 s". A count that came from deltas rather
    than the engine's usage carries the ≈ the estimate deserves. Empty when
    the turn measured nothing (no tokens, or a zero-length span)."""
    if not speed:
        return ""
    out = ""
    tps = speed.get("tps")
    if tps:
        out += " · " + (f"{'≈' if speed.get('approx') else ''}{tps:.0f} t/s"
                        if tps >= 10 else f"{'≈' if speed.get('approx') else ''}{tps:.1f} t/s")
    first = speed.get("first_word_s")
    if first is not None:
        out += f" · ttft {first:.1f} s"
    return out


def answered_caption(machine, cat=None, speed=None, model="", usage=None,
                     limit=None) -> str:
    """The line under an answer, "CA-1 · <model> · 12.4K / 1M ctx · 92 t/s · ttft 1.4 s":
    which machine gave it, which model answered (the catalogue's name for it,
    when one is stored with the turn), how much of the context the turn filled
    (`usage`, what the engine counted; `limit`, the model's window as stored with
    the turn, which older turns lack), and how fast the answer came.

    The gateway names the machine in X-Rig-Machine under its display name, so
    the value is used exactly as it stands — no lookup by internal name (there
    is none to look up). `model` is the catalogue label stored with the turn
    at answer time, so a reloaded session shows the model that answered then,
    not today's pick. `speed` is `tool_loop`'s done-event summary for the
    same turn: the final round's tokens per second and the wait to the first
    word, both measured here in aiui. Empty when the gateway did not say which
    machine answered, there is no model stored, and no rate either."""
    used = context_used(usage)
    of = f" / {short_count(limit)}" if limit else ""
    who = [str(machine or ""), str(model or ""), f"{short_count(used)}{of} ctx" if used else ""]
    return (" · ".join(p for p in who if p) + speed_part(speed)).removeprefix(" · ")


def context_used(usage) -> int:
    """The tokens a turn left in the model's window: its prompt and its reply."""
    usage = usage if isinstance(usage, dict) else {}
    return int(usage.get("prompt_tokens") or 0) + int(usage.get("completion_tokens") or 0)


def short_count(n) -> str:
    """950, 12.4K, 1.2M."""
    for size, unit, least in ((1_000_000, "M", 999_950), (1000, "K", 1000)):
        if n >= least:          # what would round to 1000K is 1M
            return f"{n / size:.1f}".removesuffix(".0") + unit
    return str(n)


def machine_cards(cat=None) -> list:
    """What the sidebar's machine cards say: per machine its name, the model it
    runs (or why there is none) and "ok", "warn" or "off" for the dot."""
    out = []
    for m in machines(cat):
        models = chat_models(m)
        by_state = {}
        for x in models:
            by_state.setdefault(state_of(x), str(x.get("label") or x["id"]))
        if m.get("reachable") is False:
            state, text = "warn", "unreachable"
        elif "active" in by_state:
            state, text = "ok", by_state["active"]
        elif "starting" in by_state:
            state, text = "warn", f"{by_state['starting']} (starting)"
        elif models and set(by_state) == {OOS_STATE}:
            state, text = "warn", "out of service"
        else:
            state, text = "off", "no model running"
        out.append({"name": machine_group(m), "text": text, "state": state})
    return out


def answered_tooltip(speed) -> str:
    """What the line does not have room for, in its tooltip: how long the
    whole answer took — every tool round included, which is why the rate above
    is the final round's — over how many tokens and requests."""
    if not speed:
        return ""
    out = []
    total = speed.get("total_s")
    if total is not None:
        out.append(f"{total:.1f} s for the whole answer")
    n = speed.get("requests")
    if n:
        out.append(f"{n} request" + ("" if n == 1 else "s"))
    tokens = speed.get("tokens")
    if tokens:
        out.append(f"{'≈ ' if speed.get('approx') else ''}{tokens} tokens out"
                   " (reasoning counts)")
    first = speed.get("first_word_s")
    if first is not None:
        out.append(f"first word after {first:.1f} s")
    return " · ".join(out) + "." if out else ""


# The display name that answered the last gateway reply in this session (the
# X-Rig-Machine value): the map's fallback when the pick names no machine.
ANSWERED_KEY = "gw_answered_machine"


def answered_machine(listing, answered="") -> str:
    """The display name to highlight on the map for what the sidebar settled
    on: the model's own machine. Every menu entry names one, so that is the
    answer; `answered` — the machine that gave the last reply, as the gateway
    named it — is the fallback for a listing that names none."""
    entry = (listing or {}).get("entry") or {}
    return str(entry.get("machine") or "") or str(answered or "")


def label_of_model(model_id) -> str:
    """The catalogue's name for a model id — the label a person reads — never
    the internal id.

    Resolved from the cached gateway catalogue: the machines' models first,
    then the families it still lists (a turn saved while the menu offered
    `any/<family>` carries that id, and it is named as well). An id the
    catalogue does not list comes back "" and the answer line shows the
    machine alone, as older saved turns do."""
    want = str(model_id or "").strip()
    if not want:
        return ""
    for e in model_entries():
        if str(e.get("id")) == want:
            return str(e.get("label") or "")
    entry = _catalog_entry(want)
    if isinstance(entry, dict):
        return str(entry.get("label") or "")
    cat = _cache["cat"] or {}
    for f in cat.get("families") or []:
        if isinstance(f, dict) and str(f.get("id") or "") == want:
            # The gateway's family label, or the family name it stands for.
            return str(f.get("label") or f.get("family") or "")
    return ""


def sidebar_user(cfg=None, alert=None) -> Pick:
    """The user-mode picker: one Model list, grouped by machine, and nothing
    else. Every entry is a model on the machine that runs it — the pick says
    where the request goes, and what comes back is attributed to that machine.
    A family is never an entry: `any/<family>` names who *may* answer, not
    where, so it has no place in a menu a person reads as a choice of server.
    The word "family" never appears. `alert` is where an error that stops the page
    goes: the picker itself may sit in a closed fold."""
    import streamlit as st
    alert = alert or st

    cat, err = catalog(force=st.session_state.pop("_gw_refresh", False))
    if st.button("Re-check gateway", icon=":material/refresh:", width="stretch",
                 key="gw_recheck_user"):
        invalidate(force=True)
        st.session_state["_gw_refresh"] = True
        st.rerun()
    if cat is None:
        # No tunnel (sidecar down, bad TS_AUTHKEY, gateway offline) lands
        # here: say "rigs unreachable" plainly and stop the page — never
        # crash, never retry-loop.
        alert.error(f"Cannot reach the gateway at {base_url()}: {err}")
        st.stop()

    entries = model_entries(cat)
    if not entries:
        alert.error("No chat models are listed for this key.")
        st.stop()

    st.caption(f"Gateway: `{base_url()}`")

    # Whether this session's key may start a stopped model: only the owner
    # identity carries --switch. A session without it greys every stopped
    # model out ("not available right now") and never sends a request the
    # gateway would refuse with "may not switch it".
    switch = can_switch()

    # --- Model: every machine's models, each line under its machine
    ids = [e["id"] for e in entries]
    options = model_options(entries, switch=switch)
    current = st.session_state.get(MODEL_KEY)
    # An earlier run ended on a pick this session's key cannot start: put the
    # box back before the widget is instantiated (a widget's session state
    # cannot be modified after instantiation).
    reset_to = st.session_state.pop("_gw_reset_model", None)
    if reset_to is not None and reset_to in ids:
        current = reset_to
        st.session_state["gw_user_model_box"] = options[ids.index(current)]
    cur_entry = next((e for e in entries if e["id"] == current), None)
    if current not in ids or not _selectable(cur_entry, switch):
        # Not listed any more, or stopped on a key that cannot start it:
        # open on a model this session may actually ask for.
        current = default_entry(entries, cfg.get("model") if cfg else None, switch=switch)
    st.session_state[MODEL_KEY] = current
    chosen = st.selectbox("Model", options, index=ids.index(current), key="gw_user_model_box")
    chosen_id = ids[options.index(chosen)]
    if not _selectable(next(e for e in entries if e["id"] == chosen_id), switch):
        # Picked a stopped model anyway: say why, and make sure the request
        # never goes out — the box is put back on the next run.
        blocked = chosen_id
        why = out_of_service_message(next(e for e in entries if e["id"] == blocked))
        chosen_id = default_entry(entries, switch=switch)
        st.session_state[MODEL_KEY] = chosen_id
        st.session_state["_gw_reset_model"] = chosen_id
        if why:
            st.warning(why)
        else:
            st.warning(f"`{blocked}` is {NOT_AVAILABLE} — this key cannot start a "
                       "stopped model.")
    if chosen_id != st.session_state.get(MODEL_KEY):
        st.session_state[MODEL_KEY] = chosen_id
    entry = next(e for e in entries if e["id"] == st.session_state[MODEL_KEY])

    # One machine per entry: the id already names it, so the request goes
    # exactly where the line says and nothing is routed on its behalf.
    model_id = entry["id"]
    state = state_of(entry["entry"])
    caps = caps_of(entry["entry"], cfg)

    st.caption(f"`{model_id}`" + (f" · {state_label({'state': state}, switch=switch)}"
                                  if state else ""))
    if "thinking" in caps:
        st.caption("thinking")
    if state and state != "active" and switch:
        st.caption("Not running — the first message will start it "
                     "(about 2 minutes).")

    return Pick(entry["machine"], entry["label"], model_id, "model", state, caps,
                {"entries": entries, "entry": entry})


# --- the shared picker -------------------------------------------------------

BACKEND_KEY = "gw_backend"      # the machine's catalogue name
MODEL_KEY = "gw_model"          # the full id, "main/strata"
FAMILY_KEY = "gw_family"        # a family name on that machine, or ""


class Pick:
    """What the sidebar settled on: one machine, one listed id, its capabilities."""

    def __init__(self, machine: str, label: str, model: str, kind: str,
                 state: str, caps: dict, listing: dict):
        self.machine = machine
        self.label = label
        self.model = model          # the full id every request uses
        self.kind = kind            # "model" or "family"
        self.state = state
        self.caps = list(caps)      # ["vision", "thinking"], as model_caps() gives
        self.listing = listing      # the machine's catalogue entry, for the caption

    @property
    def vision(self) -> bool:
        return "vision" in self.caps

    @property
    def thinking(self) -> bool:
        return "thinking" in self.caps

    @property
    def starting(self) -> bool:
        """Not running yet: asking for it starts it, or the gateway refuses.

        A family has no state of its own (whichever member runs answers), and a
        missing model cannot be started at all, so neither counts as starting.
        """
        return self.state not in ("active", "", "missing")

    def __repr__(self):
        return f"Pick({self.machine}, {self.model}, state={self.state})"


def sidebar(cfg=None, alert=None) -> Pick:
    """The Backend + Model picker of admin mode.

    Renders into the sidebar and stops the script when the gateway cannot be
    reached: in gateway mode there is no direct backend to fall back to, and a
    page that silently talked to an engine instead would be worse than a page
    that says so. The choice lives in st.session_state, so switching pages
    keeps it. `alert` as in sidebar_user().
    """
    import streamlit as st
    alert = alert or st

    cat, err = catalog(force=st.session_state.pop("_gw_refresh", False))
    if st.button("Re-check gateway", icon=":material/refresh:", width="stretch",
                 key="gw_recheck"):
        invalidate(force=True)
        st.session_state["_gw_refresh"] = True
        st.rerun()
    if cat is None:
        # No tunnel (sidecar down, bad TS_AUTHKEY, gateway offline) lands
        # here: say "rigs unreachable" plainly and stop the page — never
        # crash, never retry-loop.
        alert.error(f"Cannot reach the gateway at {base_url()}: {err}")
        st.stop()

    listed = machines(cat)
    if not listed:
        alert.error("The gateway listed no machines for this key.")
        st.stop()

    st.caption(f"Gateway: `{base_url()}`")

    # --- Backend: one machine per entry the gateway lists
    names = [str(m["name"]) for m in listed]
    if st.session_state.get(BACKEND_KEY) not in names:
        st.session_state[BACKEND_KEY] = names[0]
    labels = [machine_label(n) for n in names]
    picked = st.selectbox("Server", labels, index=names.index(st.session_state[BACKEND_KEY]),
                          key="gw_backend_box")
    name = names[labels.index(picked)]
    if st.session_state.get("_gw_seen_machine") != name:
        # A different machine: the model and family boxes belong to the old one,
        # so their widgets are dropped and this machine's default takes over
        # (its running model, else the first it lists).
        st.session_state["_gw_seen_machine"] = name
        for key in (MODEL_KEY, FAMILY_KEY, "gw_model_box", "gw_family_box"):
            st.session_state.pop(key, None)
    st.session_state[BACKEND_KEY] = name
    m = machine(name, cat)

    models = chat_models(m)
    if not models:
        alert.error(f"No chat models are listed on **{machine_label(name)}**.")
        st.stop()

    # Whether this session's key may start a stopped model: only the owner
    # identity carries --switch, so every other session greys a stopped model
    # out ("not available right now") and never sends the request the gateway
    # would refuse with "may not switch it".
    switch = can_switch()

    # --- Model: every listed model, with what will happen if it is not running
    ids = [str(x["id"]) for x in models]
    options = [f"{x.get('label') or x['id']} — {state_label(x, switch=switch)}" for x in models]
    current = st.session_state.get(MODEL_KEY)
    # An earlier run ended on a pick this session's key cannot start: put the
    # box back before the widget is instantiated.
    reset_to = st.session_state.pop("_gw_reset_model", None)
    if reset_to is not None and reset_to in ids:
        current = reset_to
        st.session_state["gw_model_box"] = options[ids.index(current)]
    cur_model = model_by_id(m, current)
    if current not in ids or not _selectable(cur_model, switch):
        current = default_model(m, cfg.get("model") if cfg else None, switch=switch)
        st.session_state[FAMILY_KEY] = ""
    st.session_state[MODEL_KEY] = current
    chosen = st.selectbox("Model", options, index=ids.index(current), key="gw_model_box")
    chosen_id = ids[options.index(chosen)]
    if not _selectable(model_by_id(m, chosen_id), switch):
        # Picked a stopped model anyway: say why, and make sure the request
        # never goes out — the box is put back on the next run.
        blocked = chosen_id
        chosen_id = default_model(m, switch=switch)
        st.session_state[MODEL_KEY] = chosen_id
        st.session_state["_gw_reset_model"] = chosen_id
        st.session_state[FAMILY_KEY] = ""
        st.warning(f"`{blocked}` is {NOT_AVAILABLE} — this key cannot start a "
                 "stopped model.")
    if chosen_id != st.session_state.get(MODEL_KEY):
        st.session_state[MODEL_KEY] = chosen_id
        st.session_state[FAMILY_KEY] = ""   # a family belongs to the old machine only
    model_id = st.session_state[MODEL_KEY]

    # --- Families, listed separately: one id, answered by whichever member runs
    fams = families(m)
    family_id = ""
    if fams:
        seen = {f["name"]: f for f in fams}
        if st.session_state.get(FAMILY_KEY) not in seen:
            st.session_state[FAMILY_KEY] = ""
        labels = ["— a model above —"] + [
            f"{f['name']} — {'every member sees images' if f['vision'] else 'text only'}"
            for f in fams]
        names_only = [""] + [f["name"] for f in fams]
        box = st.selectbox("Family", labels, index=names_only.index(st.session_state[FAMILY_KEY]),
                           key="gw_family_box")
        if names_only[labels.index(box)] != st.session_state.get(FAMILY_KEY):
            st.session_state[FAMILY_KEY] = names_only[labels.index(box)]
        family_id = seen.get(st.session_state[FAMILY_KEY], {}).get("id", "")
    if family_id:
        model_id = family_id
        # a family's capabilities: the gateway's family_vision, and no
        # thinking field to fall back on — the catalogue did not name one model.
        # Its state is unknown (whichever member runs answers), so none is shown.
        fam = seen.get(st.session_state[FAMILY_KEY]) or {}
        state, caps = "", (["vision"] if fam.get("vision") else [])
    else:
        entry = model_by_id(m, model_id) or {}
        state, caps = state_of(entry), caps_of(entry, cfg)

    badges = " · ".join(label for cap, label in (("vision", "vision"),
                                                 ("thinking", "thinking")) if cap in caps)
    st.caption(f"**{machine_label(name)}** · `{model_id}`"
               + (f" · {state_label({'state': state}, switch=switch)}" if state else " · a family"))
    st.caption(badges or "text only")
    if "vision" not in caps:
        st.caption("No image upload for this model — the gateway says it cannot see.")
    if state and state != "active" and switch:
        st.caption("Not running — the first message will start it "
                     "(about 2 minutes).")

    return Pick(name, machine_label(name), model_id,
                "family" if family_id else "model", state, caps,
                {"machine": m, "models": models, "families": fams})


def offer_running(ref: Refused) -> None:
    """Show a 409 as the gateway wrote it, with the running models one click away.

    The button moves the picker to the first running model on that machine and
    reruns, so the next message goes somewhere that answers.
    """
    import streamlit as st

    st.error("The gateway refused the request: " + " — ".join(refusal_lines(ref)))
    running = ref.running
    if not running:
        return
    if st.button(f"Use {running[0]}", key=f"gw_use_{running[0]}"):
        machine_name, _, _model = str(running[0]).partition("/")
        st.session_state[BACKEND_KEY] = machine_name
        st.session_state[MODEL_KEY] = str(running[0])   # the full id, as both pickers keep it
        st.session_state[FAMILY_KEY] = ""
        st.session_state.pop("gw_backend_box", None)
        st.session_state.pop("gw_model_box", None)
        st.session_state.pop("gw_family_box", None)
        st.session_state.pop("gw_user_model_box", None)   # user mode's own box
        invalidate(force=True)
        st.rerun()


def show_refusal(ref: Refused, draft: str = "") -> None:
    """A gateway refusal, as the page shows it.

    A 429 is a limit, not a wrong turn: it gets `limit_message()` — the person
    their own allowance, the service busy when the ceiling was never theirs —
    and nothing else, because no other model would have answered. Everything
    else keeps the gateway's own words and the running models one click away.

    `draft` is what the user typed for the refused message. Streamlit's
    chat_input clears itself on submit and cannot be refilled (it takes no
    value and ignores a session_state write), so the draft is named under the
    error rather than lost: the message stays in the chat above.
    """
    import streamlit as st

    oos = oos_message(ref)
    if oos is not None:
        # the machine is out of service: the sentence, and nothing generic
        st.error(oos)
        return
    message = limit_message(ref)
    if message is None:
        offer_running(ref)
        return
    st.error(message)
    if draft and str(draft).strip():
        st.caption("Your message is still in the chat above — send it again "
                   "once the limit lifts.")