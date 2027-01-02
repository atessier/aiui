"""Customer API keys — the gateway's admin API, for the one user who is signed in.

rig-gateway listens twice: the public API (what the apps already talk to, in
gateway mode) and an **admin API** on its own port that makes, lists, revokes and
counts *customer* keys. This module is the page's side of that second listener.

Two rules shape everything here:

* **The subject is the signed-in email, and nothing else.** Every call names the
  user `require_login()` returned; no form field, no query parameter and no
  session key can put another address in that slot, so one user can only ever
  see and revoke their own keys. The gateway checks the same thing (a subject
  may only revoke its own key) — this is the first of the two checks.
* **The admin token is environment only.** `AIUI_GATEWAY_ADMIN_URL` and
  `AIUI_GATEWAY_ADMIN_TOKEN`, never a file, never config.json, never Secret
  Manager, and never in a message: `_scrub()` takes the token out of anything
  that could end up on the page or in a log, so even a library that echoed its
  request would not print it.

The key *value* is more fragile still: `create_key()` returns it once and
nothing stores it — not here, not in the page, not in `st.session_state`. The
gateway keeps only its sha256, so a key that is not copied down when it is
shown is gone for good (that is the point of the warning on the page).

Formatting helpers (`keys_table`, `usage_table`, the two snippets) are plain
functions on plain data, so the page is thin and the tests do not need a
browser to check what a user is told.

Streamlit is never imported here (the same discipline as `rig_gateway.py`).
"""
from __future__ import annotations

import html
import os
import time
from datetime import timedelta
from urllib.parse import quote

import requests

import rig_gateway
import times

ENV_ADMIN_URL = "AIUI_GATEWAY_ADMIN_URL"
ENV_ADMIN_TOKEN = "AIUI_GATEWAY_ADMIN_TOKEN"
ENV_PUBLIC_URL = "AIUI_PUBLIC_API_URL"

# What a customer points an OpenAI client at when AIUI_PUBLIC_API_URL is unset.
DEFAULT_PUBLIC_URL = "https://gateway.example.com/v1"

# The whole page says when the admin API is not configured — and nothing else.
NOTICE = "API keys are not available here"

TIMEOUT = 10          # seconds; the admin API is local
USAGE_DAYS = 7        # the usage table's window
MODEL_PLACEHOLDER = "<machine>/<model>"

STATUS_ACTIVE = "active"


class AdminError(Exception):
    """A refusal from the admin API, carrying what the page needs to explain it.

    `str(err)` is the message shown; `status` and `code` let the page say more
    (a 409 `too_many_keys` is a different conversation from a dead listener).
    The message is scrubbed of the token before it is built.
    """

    def __init__(self, message: str, status: int | None = None, code: str = ""):
        self.status = status
        self.code = code or ""
        super().__init__(message)


# --- configuration -----------------------------------------------------------

def admin_url(cfg=None) -> str:
    """The admin listener's root, without a trailing slash."""
    return os.environ.get(ENV_ADMIN_URL, "").strip().rstrip("/")


def admin_token(cfg=None) -> str:
    """The admin bearer token. Environment and nowhere else."""
    return os.environ.get(ENV_ADMIN_TOKEN, "").strip()


def public_url(cfg=None) -> str:
    """What a customer's own client is pointed at, for the copy-paste snippets."""
    return (os.environ.get(ENV_PUBLIC_URL, "").strip() or DEFAULT_PUBLIC_URL).rstrip("/")


def configured(cfg=None) -> bool:
    """True when both admin variables are set — the page can do anything."""
    return bool(admin_url(cfg) and admin_token(cfg))


def available(cfg=None) -> bool:
    """True when the page has something to show: gateway mode is on *and* the
    admin API is configured. Outside gateway mode the page is hidden entirely;
    with gateway mode on and no admin variables it says `NOTICE` and stops."""
    return bool(rig_gateway.enabled(cfg) and configured(cfg))


def _scrub(msg) -> str:
    """Take the token out of anything about to be shown or logged."""
    text = str(msg)
    token = admin_token()
    return text.replace(token, "‹redacted›") if token else text


# --- the one network seam ----------------------------------------------------

def _headers() -> dict:
    """Bearer token for the admin listener, plus the signed-in address as
    X-Rig-End-User when the session has one that is an email (rig_gateway
    validates it; the admin API may ignore it, but the call is a gateway call
    and carries the same identity as every other one)."""
    out = {"Authorization": f"Bearer {admin_token()}"}
    out.update(rig_gateway.end_user_header())
    return out


def _failure(status: int, data) -> AdminError:
    """The gateway's own words when it sent any, scrubbed; a plain line when not."""
    err = data.get("error") if isinstance(data, dict) else None
    if isinstance(err, dict):
        message, code = str(err.get("message") or ""), str(err.get("code") or "")
    elif isinstance(err, str):
        message, code = err, ""
    else:
        message, code = "", ""
    if not message:
        message = {
            401: "the key service rejected the admin token (HTTP 401)",
            403: "the key service is not permitted to manage keys for this account",
            404: "the key service has no such route",
            409: "the key service refused the request (HTTP 409) — it may already exist",
        }.get(status, f"the key service returned HTTP {status}")
    return AdminError(_scrub(message), status=status, code=code)


def _request(method: str, path: str, params: dict | None = None, body: dict | None = None,
             timeout: float = TIMEOUT):
    """(status, data, error). `error` is an AdminError or None; never None-with-a
    message that carries the token."""
    url = admin_url() + path
    try:
        resp = requests.request(method, url, params=params, json=body,
                                headers=_headers(), timeout=timeout,
                                proxies=rig_gateway.proxies())
    except Exception as e:
        # The type only: a connection error can quote the request, and the
        # request carries a header we would rather not see printed anywhere.
        return None, {}, AdminError(_scrub(f"cannot reach the key service at {url} ({type(e).__name__})"))
    try:
        data = resp.json()
    except Exception:
        data = None
    data = data if isinstance(data, dict) else {}
    if resp.status_code in (200, 201):
        return resp.status_code, data, None
    return resp.status_code, data, _failure(resp.status_code, data)


def _mine(rows, subject) -> list[dict]:
    """Drop anything the admin API sent that is not this subject's. The request
    named the signed-in user, so a stray row is a bug — and a bug we would
    rather hide than display someone else's key."""
    want = str(subject).strip().lower()
    return [r for r in rows
            if isinstance(r, dict) and r.get("key_id")
            and str(r.get("subject") or want).strip().lower() == want]


# --- the calls the page makes ------------------------------------------------

def list_keys(subject: str) -> tuple[list[dict], AdminError | None]:
    """The user's keys, oldest first, as the admin API lists them (no hashes)."""
    _status, data, err = _request("GET", "/admin/keys", params={"subject": subject})
    if err is not None:
        return [], err
    return _mine(data.get("keys") or [], subject), None


def create_key(subject: str, label: str):
    """(view, key, error). `key` exists here and nowhere else — show it once.

    A 409 (the user already holds max_keys_per_subject keys) comes back as an
    error carrying the gateway's message and the code `too_many_keys`.
    """
    _status, data, err = _request("POST", "/admin/keys",
                                  body={"subject": subject, "label": label})
    if err is not None:
        return None, None, err
    key = str(data.get("key") or "")
    if not key:
        return None, None, AdminError("the admin API answered without a key")
    view = {k: v for k, v in data.items() if k not in ("key", "warning")}
    return view, key, None


def revoke_key(subject: str, key_id: str):
    """(True, None) when revoked, (False, AdminError) otherwise. The subject
    goes with the request: a user may only revoke their own key."""
    _status, _data, err = _request("DELETE", f"/admin/keys/{quote(str(key_id), safe='')}",
                                   params={"subject": subject})
    return (False, err) if err is not None else (True, None)


def usage(subject: str, days: int = USAGE_DAYS,
          end_user: str | None = None) -> tuple[list[dict], AdminError | None]:
    """Per key, per UTC day over the last `days`: requests, tokens in and out.

    With `end_user` set, the gateway counts only the usage lines logged for
    that end user (rig-gateway's X-Rig-End-User attribution) — the page uses
    it to show *your chat* usage: the requests this signed-in user made,
    whatever key carried them. The gateway validates `end_user` with its own
    email rule and answers 400 on anything else.
    """
    params = {"subject": subject, "days": days}
    if end_user:
        params["end_user"] = end_user
    _status, data, err = _request("GET", "/admin/usage", params=params)
    if err is not None:
        return [], err
    return _mine(data.get("keys") or [], subject), None


def person_usage(subject: str, days: int = USAGE_DAYS, timeout: float = TIMEOUT):
    """(row | None, error) for this subject's own window — the same
    `/admin/usage` answer, read per person instead of per key.

    No `end_user` on the request: the point of the row is the split between
    what the apps that carried this person spent against them and what their
    own keys spent, and a key's lines carry no end user. A person the gateway
    has never heard of comes back as `(None, None)` — nothing spent, not an
    error — and the page then simply says so.
    """
    _status, data, err = _request("GET", "/admin/usage",
                                  params={"subject": subject, "days": days}, timeout=timeout)
    if err is not None:
        return None, err
    want = str(subject).strip().lower()
    for row in data.get("subjects") or []:
        if isinstance(row, dict) and str(row.get("subject") or "").strip().lower() == want:
            return row, None
    return None, None


SEND_TIMEOUT = 4        # seconds a message may wait for the answer below
RETRY_S = 60            # after a failure, how long messages go without asking
_no_answer_until = 0.0


def remaining_today(subject: str) -> int | None:
    """The tokens this person may still use today, or None when there is no limit or it
    cannot be known: the gateway then has the last word, as it has in any case.

    The owner key can have terms of its own, which this API does not tell. A session on
    it is held to the person's figure only where the gateway counts its chats against the
    person, which its own usage lines show."""
    global _no_answer_until
    if not available() or time.monotonic() < _no_answer_until:
        return None
    row, err = person_usage(subject, timeout=SEND_TIMEOUT)
    if err is not None:
        _no_answer_until = time.monotonic() + RETRY_S
        return None
    left = (row or {}).get("remaining_today")
    if isinstance(left, bool) or not isinstance(left, (int, float)):
        return None
    if rig_gateway.using_owner_key() and not window_split(row)["apps"][0]:
        return None
    return int(left)


def _utc_day(now: float | None = None) -> str:
    """Today in the gateway's own counting: the UTC date its day rows are
    named by, so "today" here and there are the same day."""
    return time.strftime("%Y-%m-%d", time.gmtime(now if now else time.time()))


def window_split(row) -> dict:
    """What a person's row adds up to over the window it covers.

    `{"apps": [requests, tokens], "keys": [requests, tokens], "today": tokens}`
    — the gateway counts every line once, in `apps` when it carried an
    X-Rig-End-User and in `own_keys` when it did not, so the two halves add up
    to what the person was limited by. A missing or malformed day counts as
    nothing rather than raising.
    """
    out = {"apps": [0, 0], "keys": [0, 0], "today": 0, "today_day": _utc_day()}
    today = out["today_day"]
    for day in (row or {}).get("days") or []:
        if not isinstance(day, dict):
            continue
        for field, slot in (("apps", "apps"), ("own_keys", "keys")):
            part = day.get(field)
            if isinstance(part, dict):
                out[slot][0] += int(part.get("requests") or 0)
                out[slot][1] += int(part.get("tokens") or 0)
        if str(day.get("day")) == today:
            out["today"] += int(day.get("total") or 0)
    return out


def today_line(row) -> str:
    """"Today: 4,300 of 200,000 tokens" — and what to say when there is no
    daily limit to be of."""
    used = window_split(row)["today"]
    budget = (row or {}).get("daily_token_budget")
    if not isinstance(budget, int) or budget <= 0:
        return f"Today: {fmt_count(used)} tokens — no daily limit."
    return f"Today: {fmt_count(used)} of {fmt_count(budget)} tokens."


def _requests(count: int) -> str:
    """One request is not two, and a line that reads "1 requests" is a bug a
    user can see."""
    return f"{fmt_count(count)} request{'s' if count != 1 else ''}"


def usage_summary(row) -> list[str]:
    """The two window lines the page shows above the table: where a person's
    usage came from — the apps that carried them, or their own keys."""
    split = window_split(row)
    return [f"In the app: {_requests(split['apps'][0])}, "
            f"{fmt_count(split['apps'][1])} tokens.",
            f"With your API keys: {_requests(split['keys'][0])}, "
            f"{fmt_count(split['keys'][1])} tokens."]


# --- what the page shows -----------------------------------------------------

def fmt_when(epoch) -> str:
    """A timestamp as the table shows it, as HTML: `never` before the first request."""
    try:
        value = int(epoch or 0)
    except (TypeError, ValueError):
        return "—"
    if value <= 0:
        return "never"
    return times.tagged(value)


def fmt_count(value) -> str:
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return "—"


def fmt_rate(row) -> str:
    """The Rate column. The gateway stores `rate_limit_per_min` as a float
    (KeyDefaults: `max(float(...), 0.0)`) and serialises it as one, so a real
    key's 60 arrives as 60.0 — testing for `int` made every key read "—" here.
    int and float both count; 0 (or nothing) means unlimited, and reads "—"."""
    rate = (row or {}).get("rate_limit_per_min")
    if isinstance(rate, bool) or not isinstance(rate, (int, float)) or rate <= 0:
        return "—"
    return f"{rate:g} /min"


def fmt_budget(row) -> str:
    budget = (row or {}).get("daily_token_budget")
    return f"{fmt_count(budget)} /day" if isinstance(budget, int) and budget > 0 else "unlimited"


def status_label(row) -> str:
    status = str((row or {}).get("status") or "")
    return {"active": "active", "revoked": "revoked"}.get(status, status or "—")


def _cell(value) -> str:
    """What somebody typed, or the gateway says, in a table that is drawn as HTML."""
    return html.escape(str(value or "—"))


def fmt_day(day) -> str:
    """A day of the gateway's count, which is one of UTC, by when it begins and ends for the user."""
    begins = times.read(f"{day}T00:00:00+00:00")
    if not begins:
        return _cell(day)
    return f"{times.tagged(begins)} to {times.tagged(begins + timedelta(days=1))}"


def keys_table(rows) -> tuple[list[str], list[list[str]]]:
    """(header, rows) for the key list."""
    header = ["Key id", "Label", "Created", "Last used", "Status", "Rate", "Budget"]
    body = [[_cell(r.get("key_id")), _cell(r.get("label")), fmt_when(r.get("created")),
             fmt_when(r.get("last_used")), status_label(r), fmt_rate(r), fmt_budget(r)]
            for r in rows]
    return header, body


def _left_today(budget, day: dict) -> str:
    """What is left of today's token budget after `day`."""
    if not isinstance(budget, int) or budget <= 0:
        return "unlimited"
    used = int(day.get("tokens_in") or 0) + int(day.get("tokens_out") or 0)
    return f"{fmt_count(max(budget - used, 0))} of {fmt_count(budget)}"


def usage_table(entries, now: float | None = None) -> tuple[list[str], list[list[str]]]:
    """(header, rows) for the last USAGE_DAYS days: one row per day a key was
    used, then its total, and what is left of today's budget on today's row."""
    today = time.strftime("%Y-%m-%d", time.gmtime(now if now else time.time()))
    header = ["Key id", "Label", "Day", "Requests", "Tokens in", "Tokens out",
              "Budget left today"]
    body = []
    for e in entries or []:
        budget = e.get("daily_token_budget")
        key, label = _cell(e.get("key_id")), _cell(e.get("label"))
        days = [d for d in (e.get("days") or []) if isinstance(d, dict)]
        if not days:
            body.append([key, label, "no requests", "0", "0", "0", ""])
            continue
        total = [0, 0, 0]
        for d in days:
            req = int(d.get("requests") or 0)
            tin, tout = int(d.get("tokens_in") or 0), int(d.get("tokens_out") or 0)
            total[0] += req
            total[1] += tin
            total[2] += tout
            body.append([key, label, fmt_day(d.get("day")), fmt_count(req),
                         fmt_count(tin), fmt_count(tout),
                         _left_today(budget, d) if str(d.get("day")) == today else ""])
        body.append([key, label, f"{USAGE_DAYS}-day total", fmt_count(total[0]),
                     fmt_count(total[1]), fmt_count(total[2]),
                     _left_today(budget, {"tokens_in": total[1], "tokens_out": total[2]})
                     if today else ""])
    return header, body


def md_table(header, body) -> str:
    """A markdown table — small, and no chart library anywhere near it."""
    lines = ["| " + " | ".join(header) + " |",
             "|" + "|".join("---" for _ in header) + "|"]
    lines += ["| " + " | ".join("" if c is None else str(c) for c in row) + " |"
              for row in body]
    return "\n".join(lines)


def curl_snippet(key: str, model: str | None = None) -> str:
    """A ready curl, with the key in it — on this screen, once."""
    return (
        f"export AIUI_PUBLIC_API_URL={public_url()}\n"
        "\n"
        "curl -s \"$AIUI_PUBLIC_API_URL/chat/completions\" \\\n"
        f"  -H \"Authorization: Bearer {key}\" \\\n"
        "  -H \"Content-Type: application/json\" \\\n"
        f"  -d '{{\"model\": \"{model or MODEL_PLACEHOLDER}\", "
        "\"messages\": [{\"role\": \"user\", \"content\": \"hello\"}]}}'"
    )


def python_snippet(key: str, model: str | None = None) -> str:
    """The same call with the OpenAI SDK."""
    return (
        "from openai import OpenAI\n"
        "\n"
        "client = OpenAI(\n"
        f"    base_url=\"{public_url()}\",   # AIUI_PUBLIC_API_URL\n"
        f"    api_key=\"{key}\",\n"
        ")\n"
        "\n"
        f"reply = client.chat.completions.create(\n"
        f"    model=\"{model or MODEL_PLACEHOLDER}\",\n"
        "    messages=[{\"role\": \"user\", \"content\": \"hello\"}],\n"
        ")\n"
        "print(reply.choices[0].message.content)"
    )

# --- machines: in service or out (rig-gateway M1) ------------------------------
#
# GET /admin/machines lists every machine's state; POST /admin/machines/<name>
# takes one out ({"in_service": false, "note": ...}) or brings it back
# ({"in_service": true}). The gateway keeps the mark; this page only asks.

NOTE_LIMIT = 200      # the gateway's own bound on a note


def list_machines() -> tuple[list[dict], AdminError | None]:
    """Every machine's state as the admin API lists it: name (the display
    name), in_service, note, since."""
    _status, data, err = _request("GET", "/admin/machines")
    if err is not None:
        return [], err
    rows = data.get("machines")
    return [r for r in rows if isinstance(r, dict) and r.get("name")] if isinstance(rows, list) else [], None


def set_machine(name: str, in_service: bool, note: str | None = None):
    """(record, error): take a machine out of service with a note, or bring it
    back (no note is sent then — the gateway drops it anyway)."""
    body = {"in_service": bool(in_service)}
    if not in_service:
        body["note"] = str(note or "").strip()
    _status, data, err = _request("POST", f"/admin/machines/{quote(str(name), safe='')}", body=body)
    if err is not None:
        return None, err
    return data, None


def _toggle_key(name: str) -> str:
    return f"machine_in_{name}"


def _note_key(name: str) -> str:
    return f"machine_note_{name}"


def _asked_key(name: str) -> str:
    return f"_machine_asked_out_{name}"     # switched off here, but no note yet


def _apply(name: str, in_service: bool, note: str = "") -> None:
    """Ask the gateway. Its answer is what the next run shows."""
    import streamlit as st
    _rec, err = set_machine(name, in_service, note)
    if err is not None:
        st.session_state["_machines_flash"] = f"{name}: {err}"
        return
    st.session_state.pop(_asked_key(name), None)
    rig_gateway.invalidate(force=True)   # the menu shows the new state at once


def _flip_machine(name: str) -> None:
    """The switch's callback. Off only asks for the note: the gateway takes no
    machine out without one. On again before that has nothing to undo there."""
    import streamlit as st
    if not st.session_state.get(_toggle_key(name)):
        st.session_state[_asked_key(name)] = True
    elif st.session_state.pop(_asked_key(name), None) is None:
        _apply(name, True)


def _note_given(name: str) -> None:
    """The note's callback: takes the machine out, or changes the note of one
    that is out."""
    import streamlit as st
    note = str(st.session_state.get(_note_key(name)) or "").strip()
    if note:
        _apply(name, False, note)


def render_machines() -> None:
    """Admin mode's "SERVICE" fold: one In service switch per machine and,
    for one that is switched off, the note users are shown while it is out."""
    import streamlit as st
    import theme
    problem = st.session_state.pop("_machines_flash", None)
    with theme.fold("service"):
        if not configured():
            st.caption("The gateway's admin API is not configured here.")
            return
        rows, err = list_machines()
        for r in rows:
            _machine_switch(r)
    # Not in the fold, where nobody would see it.
    if err is not None:
        problem = f"Cannot list the machines: {err}"
    if problem:
        st.error(problem)


def _machine_switch(r: dict) -> None:
    import streamlit as st
    name = str(r["name"])
    # the gateway's state is the truth on every run
    out = not r.get("in_service", True)
    if out:
        st.session_state.pop(_asked_key(name), None)
    asked = _asked_key(name) in st.session_state
    st.session_state[_toggle_key(name)] = not (out or asked)
    st.toggle(f"{name} — in service", key=_toggle_key(name),
              on_change=_flip_machine, args=(name,),
              help="Off: chats to this machine are refused and its models are "
                   "greyed out for users, with the note you write.")
    if out:
        since = f" · since {r['since']}" if r.get("since") else ""
        st.caption(f"{name} is out of service: {r.get('note') or ''}{since}")
    elif asked:
        st.caption(f"{name} is still in service: write a note to take it out. "
                   "It is what users are shown.")
    if out or asked:
        if _note_key(name) not in st.session_state:
            st.session_state[_note_key(name)] = str(r.get("note") or "") if out else ""
        st.text_input(f"Note for {name}", key=_note_key(name), max_chars=NOTE_LIMIT,
                      on_change=_note_given, args=(name,),
                      placeholder="why it is out, e.g. disk swap until 14:00")
