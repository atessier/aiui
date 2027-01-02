"""The API keys section of the Account page against a mock admin API.

The mock is rig-gateway's admin surface (keys, usage, revoke) on a loopback
port that the OS picks, so nothing here can touch a real gateway or the public
API on :8110. The token is a made-up string, and the tests that care about it
check that it never reaches the page or a log line.

It is a mock of the gateway's *answers*, not of its kindness: every field the
real admin API validates — the subject, the label, `days`, and anything else in
the body — is checked here with the very rule the gateway checks it with
(`python/gateway_rules.py`, read from rig-gateway's `gateway.py`, in
`RIG_GATEWAY_DIR`, when this machine has it), and refused with the gateway's own message. So a
test that sends what the gateway refuses sees what the gateway would say, and
`test_gateway_rules.py` fails if the two rules ever part company.

    .venv/bin/python -m pytest python/tests/test_keys_page.py -q
"""
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
PY = os.path.dirname(HERE)
sys.path.insert(0, PY)

import dev_local              # noqa: E402
import gateway_admin          # noqa: E402
import gateway_rules          # noqa: E402
import rig_gateway            # noqa: E402
import session_cache          # noqa: E402
import session_store          # noqa: E402

KEYS_PAGE = os.path.join(PY, "account", "app_account.py")     # its "API keys" section
HUB = os.path.join(PY, "hub.py")

ADMIN_TOKEN = "admin-token-never-on-the-page"
DEV_USER = dev_local.DEFAULT_DEV_EMAIL
OTHER_USER = "someone-else@example.com"
MAX_KEYS = 2

# Two keys already exist for the dev user: one used, one not; one revoked.
ORIGINAL = {
    "keys": {
        "brg_ab12cd": {"key_id": "brg_ab12cd", "subject": DEV_USER, "label": "laptop",
                       "created": 1766275200, "last_used": 1766361600, "status": "active",
                       "rate_limit_per_min": 60, "daily_token_budget": 200000},
        "brg_ef34gh": {"key_id": "brg_ef34gh", "subject": OTHER_USER, "label": "theirs",
                       "created": 1766275200, "last_used": 0, "status": "active",
                       "rate_limit_per_min": 5, "daily_token_budget": 1000},
        "brg_old000": {"key_id": "brg_old000", "subject": DEV_USER, "label": "old",
                       "created": 1735689600, "last_used": 1735776000, "status": "revoked",
                       "rate_limit_per_min": 60, "daily_token_budget": 200000},
    },
    "next": 1,
}


STORE = {"keys": {k: dict(v) for k, v in ORIGINAL["keys"].items()}, "next": 1}

# The usage log the mock aggregates from, in the shape rig-gateway writes its
# lines: every request is a line whatever its status, and a refusal or an
# engine failure is logged with no tokens (rig-gateway A3) — so counting all
# lines and summing their tokens gives "requests of every status, tokens only
# from the successful ones". "day" is the UTC day the line was logged.
USAGE_LOG: list = []


def seed_usage():
    USAGE_LOG.clear()
    USAGE_LOG.extend([
        # the dev user's chat today: one request that succeeded, one refused
        {"key_id": "brg_ab12cd", "end_user": DEV_USER, "day": today(),
         "status": 200, "tokens_in": 3000, "tokens_out": 900},
        {"key_id": "brg_ab12cd", "end_user": DEV_USER, "day": today(),
         "status": 403, "tokens_in": 0, "tokens_out": 0},
        # and a request logged under somebody else's address: the end_user
        # filter must leave it out of the dev user's table
        {"key_id": "brg_ab12cd", "end_user": OTHER_USER, "day": today(),
         "status": 200, "tokens_in": 100, "tokens_out": 50},
        # a request on the dev user's own key, carrying no end user: it stays
        # out of the table (which is filtered by end_user) and lands in the
        # "With your API keys" line instead
        {"key_id": "brg_ab12cd", "day": today(),
         "status": 200, "tokens_in": 1000, "tokens_out": 250},
    ])


def today() -> str:
    return time.strftime("%Y-%m-%d", time.gmtime())


def _one(query, name):
    """One query parameter, as the gateway reads it: the last value, or None."""
    values = query.get(name) or []
    return values[-1] if values else None


class Refused(Exception):
    """The mock has already answered this request with the gateway's error."""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    seen = []            # (method, path, query, body, token)
    max_keys = MAX_KEYS

    def log_message(self, *a):
        pass

    def _json(self, code, body):
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _token(self):
        header = self.headers.get("Authorization") or ""
        return header[7:].strip() if header.startswith("Bearer ") else ""

    def _guard(self):
        """The real admin API checks the token by hash and says nothing else."""
        if self._token() != ADMIN_TOKEN:
            self._json(401, {"error": {"message": "missing or invalid admin token",
                                       "type": "authentication_error",
                                       "code": "invalid_admin_token"}})
            return False
        return True

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(raw or b"{}")
        except ValueError:
            return {}

    # --- the gateway's checks, on the gateway's words ------------------------

    def _refuse(self, message, status=400, code="", type_="invalid_request_error"):
        """One error object, shaped as rig-gateway's `_error()` shapes it."""
        err = {"message": message, "type": type_}
        if code:
            err["code"] = code
        return self._json(status, {"error": err})

    def _subject(self, raw):
        """`gateway_rules.check_subject()` — the rule the gateway checks a
        subject with, whatever this machine's SOURCE says. Refuses with the
        gateway's message, quotes the value it was given, and returns the
        normalised address the gateway would store."""
        try:
            return gateway_rules.check_subject(raw)
        except ValueError as e:
            raise Refused(self._refuse(str(e)))

    def _label(self, raw):
        try:
            return gateway_rules.check_label(raw)
        except ValueError as e:
            raise Refused(self._refuse(str(e)))

    def _days(self, raw):
        try:
            days = int(raw if raw is not None else 7)
        except ValueError:
            raise Refused(self._refuse("days must be a number"))
        if not 1 <= days <= 365:
            raise Refused(self._refuse("days must be between 1 and 365"))
        return days

    def do_GET(self):
        url = urlparse(self.path)
        query = parse_qs(url.query)
        Handler.seen.append(("GET", url.path, query, None, self._token()))
        if not self._guard():
            return
        try:
            if url.path == "/admin/keys":
                subject = _one(query, "subject")
                return self._json(200, {"keys": self._rows(
                    None if subject is None else self._subject(subject))})
            if url.path == "/admin/usage":
                days = self._days(_one(query, "days"))
                subject = _one(query, "subject")
                # the gateway checks end_user with check_subject, as it does
                # the subject (rig-gateway A4); so does the mock
                end_user = _one(query, "end_user")
                if end_user is not None:
                    end_user = self._subject(end_user)
                asked = None if subject is None else self._subject(subject)
                return self._json(200, {"days": days,
                                        "keys": self._usage(asked, end_user),
                                        # and the same window per person (G4)
                                        "subjects": self._subject_usage(asked, end_user)})
        except Refused:
            return
        self._json(404, {"error": {"message": f"no route {url.path}",
                                   "type": "invalid_request_error", "code": "not_found"}})

    def do_POST(self):
        url = urlparse(self.path)
        body = self._body()
        Handler.seen.append(("POST", url.path, parse_qs(url.query), body, self._token()))
        if not self._guard():
            return
        try:
            if url.path != "/admin/keys":
                return self._json(404, {"error": {"message": f"no route {url.path}",
                                                  "type": "invalid_request_error",
                                                  "code": "not_found"}})
            # Anything but a subject and a label is refused by name: a
            # permission, a region or a limit is never asked for over HTTP.
            asked = sorted(set(body) - {"subject", "label"})
            if asked:
                raise Refused(self._refuse(
                    "a key is born with what [key_defaults] says — "
                    f"{', '.join(asked)} is not set or raised here "
                    "(only the CLI moves a limit)"))
            subject = self._subject(body.get("subject"))     # absent = None = refused
            label = self._label(body.get("label", ""))
            active = [k for k in STORE["keys"].values()
                      if k["subject"] == subject and k["status"] == "active"]
            if len(active) >= Handler.max_keys:
                raise Refused(self._refuse(f"{subject} already holds {Handler.max_keys} keys",
                                           status=409, code="too_many_keys"))
            key_id = f"brg_new{STORE['next']:04d}"
            STORE["next"] += 1
            STORE["keys"][key_id] = {
                "key_id": key_id, "subject": subject, "label": label,
                "created": int(time.time()), "last_used": 0, "status": "active",
                "rate_limit_per_min": 60, "daily_token_budget": 200000}
            return self._json(201, {"key": "brg_SECRETVALUE_only_shown_once",
                                    "warning": "this is the only time the key exists",
                                    **STORE["keys"][key_id]})
        except Refused:
            return

    def do_DELETE(self):
        url = urlparse(self.path)
        query = parse_qs(url.query)
        Handler.seen.append(("DELETE", url.path, query, None, self._token()))
        if not self._guard():
            return
        try:
            key_id = url.path[len("/admin/keys/"):]
            subject = _one(query, "subject")
            if subject is None:
                # A subject may only revoke its own key, so the gateway will not
                # revoke anything at all without one.
                raise Refused(self._refuse("revoking names its subject: a subject may only "
                                           "revoke its own key", code="subject_required"))
            subject = self._subject(subject)
            rec = STORE["keys"].get(key_id)
            if rec is None:
                return self._json(404, {"error": {"message": f"no such key: {key_id}",
                                                  "type": "invalid_request_error",
                                                  "code": "no_such_key"}})
            if rec["subject"] != subject:
                return self._json(403, {"error": {
                    "message": f"{key_id} is not {subject}'s key",
                    "type": "permission_error", "code": "subject_mismatch"}})
            rec["status"] = "revoked"
            return self._json(200, {"revoked": key_id, "status": "revoked"})
        except Refused:
            return

    # --- what the page is shown

    @staticmethod
    def _rows(subject):
        rows = [dict(k) for k in STORE["keys"].values()
                if subject is None or k["subject"] == subject]
        return sorted(rows, key=lambda r: r["created"])

    @staticmethod
    def _usage(subject, end_user=None):
        """Aggregate USAGE_LOG the way rig-gateway's usage_by_key() does: per
        key, per UTC day, every matching line a request, its tokens summed as
        logged (a refusal carries none). `end_user` keeps only the lines
        logged under that address."""
        out = []
        for r in Handler._rows(subject):
            days: dict = {}
            for line in USAGE_LOG:
                if line.get("key_id") != r["key_id"]:
                    continue
                if end_user is not None and line.get("end_user") != end_user:
                    continue
                day = days.setdefault(str(line.get("day") or ""), [0, 0, 0])
                day[0] += 1
                day[1] += int(line.get("tokens_in") or 0)
                day[2] += int(line.get("tokens_out") or 0)
            out.append({**r, "days": [{"day": d, "requests": v[0],
                                         "tokens_in": v[1], "tokens_out": v[2]}
                            for d, v in sorted(days.items(), reverse=True)]})
        return out

    @staticmethod
    def _blank_day():
        return {"requests": 0, "tokens_in": 0, "tokens_out": 0, "total": 0,
                "apps": {"requests": 0, "tokens": 0},
                "own_keys": {"requests": 0, "tokens": 0}}

    @staticmethod
    def _subject_usage(subject=None, end_user=None):
        """The same log, aggregated the way rig-gateway's usage_by_key does it
        per person: a line belongs to the end user it
        carries or, when it carries none, to the key's own subject, and it is
        counted once — in `apps` with an end user, in `own_keys` without. That
        is the split the page's two lines read.

        The budget is the person's own key's, as person_limits takes it; a key
        left unlimited (0) leaves the person unlimited too."""
        rows = Handler._rows(subject)
        owner = {r["key_id"]: r["subject"] for r in rows}
        budget = {r["subject"]: r.get("daily_token_budget") or 0 for r in rows}
        per: dict = {}
        for line in USAGE_LOG:
            end = line.get("end_user")
            who = end or owner.get(line.get("key_id"))
            if not who or (subject is not None and who != subject):
                continue
            if end_user is not None and end != end_user:
                continue
            day = per.setdefault(who, {}).setdefault(str(line.get("day") or ""),
                                                     Handler._blank_day())
            tin, tout = int(line.get("tokens_in") or 0), int(line.get("tokens_out") or 0)
            day["requests"] += 1
            day["tokens_in"] += tin
            day["tokens_out"] += tout
            day["total"] += tin + tout
            part = day["apps"] if end else day["own_keys"]
            part["requests"] += 1
            part["tokens"] += tin + tout
        out = []
        for who in sorted(set(per) | set(budget)):
            days = per.get(who, {})
            limit = budget.get(who) or 0
            used = int((days.get(today()) or {}).get("total") or 0)
            out.append({"subject": who,
                        "keys": sorted(k for k, s in owner.items() if s == who),
                        "daily_token_budget": limit,
                        "remaining_today": max(limit - used, 0) if limit else None,
                        "days": [dict(d, day=day) for day, d in
                                 sorted(days.items(), reverse=True)]})
        return out


@pytest.fixture(autouse=True)
def store():
    """The three original keys, as they were, and nothing a test made."""
    STORE["next"] = 1
    STORE["keys"] = {k: dict(v) for k, v in ORIGINAL["keys"].items()}
    Handler.seen = []
    Handler.max_keys = MAX_KEYS
    seed_usage()
    yield


@pytest.fixture
def admin(monkeypatch):
    """A mock admin API on a free loopback port, gateway mode on, dev login."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("AIUI_GATEWAY_ADMIN_URL", f"http://127.0.0.1:{server.server_address[1]}")
    monkeypatch.setenv("AIUI_GATEWAY_ADMIN_TOKEN", ADMIN_TOKEN)
    monkeypatch.delenv("AIUI_DEV_EMAIL", raising=False)   # the default identity
    monkeypatch.setenv("AIUI_GATEWAY_URL", "http://127.0.0.1:9/v1")   # gateway mode on
    monkeypatch.setenv("AIUI_DEV_LOCAL", "1")
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", "127.0.0.1")
    for var in ("K_SERVICE", "K_REVISION", "AIUI_PUBLIC_API_URL"):
        monkeypatch.delenv(var, raising=False)
    # The Account page also lists chats: no store here, and none left cached.
    monkeypatch.setattr(session_store, "firestore", None)
    session_cache.fs_client.clear()
    session_cache.invalidate()
    rig_gateway.invalidate(force=True)
    yield f"http://127.0.0.1:{server.server_address[1]}"
    session_cache.fs_client.clear()
    session_cache.invalidate()
    rig_gateway.invalidate(force=True)
    server.shutdown()
    server.server_close()


def run_page():
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(KEYS_PAGE, default_timeout=60)
    # no toggle: a new session is user mode, and the page is open to it
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def shown(at):
    """Every piece of text the page put on the screen."""
    parts = []
    for name in ("title", "markdown", "caption", "code", "error", "warning", "success", "text"):
        parts += [str(getattr(e, "value", "")) for e in getattr(at, name)]
    return "\n".join(parts)


def button(at, label):
    for b in at.button:
        if b.label == label:
            return b
    raise AssertionError(f"no {label!r} button; there are {[b.label for b in at.button]}")


def calls(method=None):
    return [s for s in Handler.seen if method is None or s[0] == method]


# --- the list ----------------------------------------------------------------

def test_your_keys_are_listed_with_their_limits(admin):
    at = run_page()
    text = shown(at)
    assert "brg_ab12cd" in text and "laptop" in text
    assert "60 /min" in text and "200,000 /day" in text
    # the revoked one is listed as revoked; somebody else's key is not here at all
    assert "old" in text and "revoked" in text
    assert "brg_ef34gh" not in text and "theirs" not in text
    # ... and the page never asked for anybody's keys but its own
    assert {s[2]["subject"][0] for s in calls("GET")} == {DEV_USER}


def test_the_subject_is_the_signed_in_user_and_nothing_else(admin):
    """A crafted subject — anything already sitting in the session — is ignored."""
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(KEYS_PAGE, default_timeout=60)
    for key in ("keys_subject", "subject", "keys_user", "gw_subject"):
        at.session_state[key] = OTHER_USER
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert DEV_USER in shown(at) and OTHER_USER not in shown(at)
    assert {s[2]["subject"][0] for s in calls("GET")} == {DEV_USER}


# --- create ------------------------------------------------------------------

def test_a_new_key_stays_until_it_is_saved_and_is_then_gone(admin):
    at = run_page()
    assert "brg_SECRETVALUE_only_shown_once" not in shown(at)

    at.session_state["keys_new_label"] = "phone"
    button(at, "Create key").click()
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    text = shown(at)
    assert "brg_SECRETVALUE_only_shown_once" in text          # on the screen
    assert "curl" in text and "OpenAI(" in text
    assert "Authorization: Bearer brg_SECRETVALUE_only_shown_once" in text
    post = calls("POST")[-1]
    assert post[3] == {"subject": DEV_USER, "label": "phone"}  # no limit, no permission
    assert "subject" not in post[2]                            # in the body, not the URL

    # whatever else is clicked, it stays
    at.run()
    button(at, "Revoke").click()
    at.run()
    button(at, "Cancel").click()
    at.run()
    assert "brg_SECRETVALUE_only_shown_once" in shown(at)
    assert len(calls("POST")) == 1

    # and once saved there is nothing left of it anywhere
    button(at, "I've saved it").click()
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert "I've saved it" not in [b.label for b in at.button]
    assert "brg_SECRETVALUE_only_shown_once" not in shown(at)
    assert "brg_SECRETVALUE_only_shown_once" not in json.dumps(
        {str(k): str(v) for k, v in at.session_state.items()}, default=str)


def test_a_second_key_does_not_push_the_first_off_the_screen(admin):
    Handler.max_keys = 5
    at = run_page()
    button(at, "Create key").click()
    at.run()
    button(at, "Create key").click()
    at.run()
    text = shown(at)
    assert "**brg_new0001** created" in text and "**brg_new0002** created" in text
    button(at, "I've saved it").click()         # the first one's
    at.run()
    text = shown(at)
    assert "**brg_new0001** created" not in text and "**brg_new0002** created" in text


def test_an_unsaved_key_stays_when_the_key_service_stops_answering(admin, monkeypatch):
    at = run_page()
    button(at, "Create key").click()
    at.run()
    monkeypatch.setenv("AIUI_GATEWAY_ADMIN_URL", "http://127.0.0.1:9")
    at.run()
    assert at.error and "brg_SECRETVALUE_only_shown_once" in shown(at)


def test_an_unsaved_key_is_shown_to_its_owner_only(admin, monkeypatch):
    at = run_page()
    button(at, "Create key").click()
    at.run()
    monkeypatch.setattr(session_store, "require_login", lambda cfg: OTHER_USER)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert "brg_SECRETVALUE_only_shown_once" not in shown(at)


def test_the_snippets_use_the_public_api_url(admin, monkeypatch):
    monkeypatch.setenv("AIUI_PUBLIC_API_URL", "https://gateway.example/v1")
    at = run_page()
    at.session_state["keys_new_label"] = "phone"
    button(at, "Create key").click()
    at.run()
    text = shown(at)
    # curl takes the address from the environment it prints; the SDK takes it whole
    assert "export AIUI_PUBLIC_API_URL=https://gateway.example/v1" in text
    assert 'base_url="https://gateway.example/v1"' in text
    assert "127.0.0.1:8110" not in text


def test_the_snippets_default_to_an_example_address(admin):
    assert gateway_admin.public_url() == "https://gateway.example.com/v1"
    assert "https://gateway.example.com/v1" in gateway_admin.curl_snippet("brg_x")


def test_a_full_handful_of_keys_is_refused_clearly(admin):
    Handler.max_keys = 1          # the dev user already holds one active key
    at = run_page()
    at.session_state["keys_new_label"] = "one too many"
    button(at, "Create key").click()
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    errors = " ".join(e.value for e in at.error)
    assert "already holds 1 keys" in errors
    assert "maximum number of keys" in errors
    assert "brg_SECRETVALUE_only_shown_once" not in shown(at)


# --- usage -------------------------------------------------------------------

def test_the_usage_table_shows_requests_tokens_and_budget_left(admin):
    at = run_page()
    text = shown(at)
    assert "Your chat usage (last 7 days)" in text
    # the seeded lines under the dev user: one 200 (3,000/900) and one 403
    assert "| 2 |" in text and "3,000" in text and "900" in text
    # 200,000 - (3,000 + 900) left of today's budget, on today's row
    assert f"{200000 - 3900:,} of 200,000" in text
    # the gateway counts days of UTC: they begin and end in the evening before
    assert f"| {gateway_admin.fmt_day(today())} |" in text and today() not in text
    assert calls("GET")[-1][1] == "/admin/usage"
    assert calls("GET")[-1][2]["days"] == [str(gateway_admin.USAGE_DAYS)]


def test_the_chat_usage_is_filtered_by_the_signed_in_user(admin):
    """The page asks the admin API to filter by end_user, and the table shows
    only the lines logged under the signed-in address — the other user's
    request and tokens stay out."""
    at = run_page()
    usage_calls = [s for s in calls("GET") if s[1] == "/admin/usage"]
    assert usage_calls and usage_calls[-1][2].get("end_user") == [DEV_USER]
    text = shown(at)
    assert "| 2 |" in text              # both of the dev user's lines count
    # the other user's 100 + 50 stay out of the table: the dev user's row
    # reads 3,000 / 900, not 3,100 / 950.
    assert "3,000" in text and "3,100" not in text


def test_every_request_counts_whatever_its_status(admin):
    """The 7-day table's semantics: a refusal or an engine failure is a line
    too, logged with no tokens (rig-gateway A3) — so the request count rises
    and the token totals do not."""
    USAGE_LOG.append({"key_id": "brg_ab12cd", "end_user": DEV_USER,
                      "day": today(), "status": 502, "tokens_in": 0, "tokens_out": 0})
    at = run_page()
    text = shown(at)
    assert "| 3 |" in text              # the 200, the 403 and the 502
    assert "3,000" in text and "900" in text   # still only the successful one's


# --- the two window lines --------------------------------

def test_the_window_lines_say_where_the_spending_came_from(admin):
    """Above the per-key table: what the apps that carried this address spent
    against them, what their own keys spent, and how much of today's limit
    that is. The seeded lines are two app requests (3,000/900 and a 403) and
    one request on the dev user's own key (1,000/250)."""
    at = run_page()
    text = shown(at)
    assert "In the app: 2 requests, 3,900 tokens." in text
    assert "With your API keys: 1 request, 1,250 tokens." in text
    assert "Today: 5,150 of 200,000 tokens." in text


def test_the_window_call_asks_for_the_person_not_for_an_end_user(admin):
    """The table is filtered by end_user, which would drop every line a key
    wrote without one — so the two lines come from a second /admin/usage call
    that names the subject and no end user."""
    run_page()
    usage = [s for s in calls("GET") if s[1] == "/admin/usage"]
    assert len(usage) == 2, usage
    person, table = usage
    assert person[2].get("subject") == [DEV_USER] and "end_user" not in person[2]
    assert table[2].get("end_user") == [DEV_USER]


def test_a_person_the_gateway_has_no_row_for_is_not_an_error(admin):
    """A subject with no key and no line comes back with no row: the page says
    there is no usage, and the admin token still never leaves with it."""
    row, err = gateway_admin.person_usage("nobody-here@example.com")
    assert err is None and row is None


def test_today_against_no_limit_says_so_rather_than_of_zero(admin):
    line = gateway_admin.today_line({"daily_token_budget": 0,
                                     "days": [{"day": today(), "total": 4300}]})
    assert line == "Today: 4,300 tokens — no daily limit."
    assert gateway_admin.window_split(None) == {"apps": [0, 0], "keys": [0, 0],
                                                "today": 0, "today_day": today()}
    # a day from another date is in the window but not in "today"
    split = gateway_admin.window_split(
        {"daily_token_budget": 200000,
         "days": [{"day": "2020-01-01", "total": 7, "apps": {"requests": 1, "tokens": 7},
                   "own_keys": {"requests": 0, "tokens": 0}},
                  {"day": today(), "total": 9, "apps": {"requests": 0, "tokens": 0},
                   "own_keys": {"requests": 1, "tokens": 9}}]})
    assert split["apps"] == [1, 7] and split["keys"] == [1, 9] and split["today"] == 9


def test_the_admin_api_refuses_a_bad_end_user(admin):
    """The gateway checks end_user with check_subject (rig-gateway A4); the
    mock refuses it the same way, with the gateway's own sentence."""
    resp = requests.get(admin + "/admin/usage?end_user=not-an-email",
                        headers={"Authorization": f"Bearer {ADMIN_TOKEN}"})
    assert resp.status_code == 400
    assert resp.json()["error"]["message"] == gateway_rules.refuses("not-an-email")


def test_the_rate_column_reads_what_the_gateway_sends():
    """The gateway stores rate_limit_per_min as a float (KeyDefaults keeps it
    with float()) and serialises it as one, so a real key's 60 arrives as
    60.0 — the old isinstance(int) test made every key read "—" here."""
    assert gateway_admin.fmt_rate({"rate_limit_per_min": 60.0}) == "60 /min"
    assert gateway_admin.fmt_rate({"rate_limit_per_min": 60}) == "60 /min"
    assert gateway_admin.fmt_rate({"rate_limit_per_min": 2.5}) == "2.5 /min"
    assert gateway_admin.fmt_rate({"rate_limit_per_min": 0}) == "—"
    assert gateway_admin.fmt_rate({"rate_limit_per_min": None}) == "—"
    assert gateway_admin.fmt_rate({}) == "—"
    header, body = gateway_admin.keys_table(
        [{"key_id": "brg_x", "rate_limit_per_min": 60.0, "daily_token_budget": 200000}])
    assert body[0][header.index("Rate")] == "60 /min"


# --- revoke ------------------------------------------------------------------

def test_revoke_asks_first_and_then_revokes_the_page_owners_key(admin):
    at = run_page()
    assert not calls("DELETE")
    button(at, "Revoke").click()          # the ask, not the delete
    at.run()
    assert not calls("DELETE"), "a click on Revoke deleted a key"
    assert "cannot be restored" in shown(at)

    button(at, "Yes, revoke").click()
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    deleted = calls("DELETE")[-1]
    assert deleted[1] == "/admin/keys/brg_ab12cd"
    assert deleted[2]["subject"] == [DEV_USER]      # the session's address, always
    assert STORE["keys"]["brg_ab12cd"]["status"] == "revoked"
    at.run()
    assert "Yes, revoke" not in [b.label for b in at.button]


def test_keep_it_changes_nothing(admin):
    at = run_page()
    button(at, "Revoke").click()
    at.run()
    button(at, "Cancel").click()
    at.run()
    assert not calls("DELETE")
    assert STORE["keys"]["brg_ab12cd"]["status"] == "active"


def test_a_key_that_is_not_mine_cannot_be_revoked(admin):
    """The subject check is the gateway's, and a mismatch is said plainly."""
    ok, err = gateway_admin.revoke_key(DEV_USER, "brg_ef34gh")
    assert not ok
    assert "not " in str(err) and "subject_mismatch" == err.code
    assert ADMIN_TOKEN not in str(err)


# --- the page's two off states -----------------------------------------------

def test_without_the_admin_variables_the_page_says_only_that(admin, monkeypatch):
    monkeypatch.delenv("AIUI_GATEWAY_ADMIN_TOKEN")
    at = run_page()
    text = shown(at)
    assert gateway_admin.NOTICE in text
    # nothing else of the section but that line
    assert "Your keys" not in text and "Make a key" not in text
    assert not calls()


def test_outside_gateway_mode_the_page_is_hidden(admin, monkeypatch):
    monkeypatch.delenv("AIUI_GATEWAY_URL")
    at = run_page()
    assert not at.exception, [e.value for e in at.exception]
    assert gateway_admin.NOTICE not in shown(at)
    assert "Your keys" not in shown(at)
    assert not calls()


def test_the_hub_offers_the_page_only_when_it_can_answer(admin):
    from streamlit.testing.v1 import AppTest

    def hub_apps():
        at = AppTest.from_file(HUB, default_timeout=60)
        # user mode (a new session, no toggle): API keys are offered there too
        at.run()
        assert not at.exception, [e.value for e in at.exception]
        return [str(p.label) for p in at.page_link]

    assert any("API keys" in label for label in hub_apps())

    os.environ.pop("AIUI_GATEWAY_ADMIN_TOKEN", None)
    try:
        assert not any("API keys" in label for label in hub_apps())
    finally:
        os.environ["AIUI_GATEWAY_ADMIN_TOKEN"] = ADMIN_TOKEN


# --- what the real admin API refuses, refused the same way --------------------

# The identity this page used to sign everyone in as. It is not an email
# address by the gateway's rule, which is why it is gone; here it stands for
# "a subject rig-gateway would not take".
REFUSED_SUBJECT = "dev@localhost"


def test_the_mock_refuses_a_subject_the_gateway_refuses(admin):
    """On every route that names a subject — list, create, revoke — the answer
    is the gateway's own sentence, and no key is made or touched."""
    expected = gateway_rules.refuses(REFUSED_SUBJECT)
    assert expected, "the rule under test must refuse this address"

    keys, err = gateway_admin.list_keys(REFUSED_SUBJECT)
    assert keys == [] and err is not None and str(err) == expected and err.status == 400

    view, key, cerr = gateway_admin.create_key(REFUSED_SUBJECT, "phone")
    assert (view, key) == (None, None) and str(cerr) == expected

    ok, rerr = gateway_admin.revoke_key(REFUSED_SUBJECT, "brg_ab12cd")
    assert not ok and str(rerr) == expected

    assert sorted(STORE["keys"]) == ["brg_ab12cd", "brg_ef34gh", "brg_old000"]
    assert STORE["keys"]["brg_ab12cd"]["status"] == "active"


def test_the_page_shows_that_refusal_as_it_came(admin, monkeypatch):
    """A signed-in address the gateway refuses, on the page.

    Dev mode now stops before such an identity can sign in (see
    `test_dev_local.py`), but the page must not paper over one that arrives
    anyway — an older session, or an account on a domain the rule will not
    take. What it shows is the gateway's sentence, verbatim, and no token with
    it. `require_login` is patched because it is the page's only source of a
    subject: that is the point of the page, and the reason this test exists.
    """
    monkeypatch.setattr(session_store, "require_login",
                        lambda cfg, title=None: REFUSED_SUBJECT)
    at = run_page()
    assert not at.exception, [e.value for e in at.exception]

    text = shown(at)
    assert gateway_rules.refuses(REFUSED_SUBJECT) in text
    assert ADMIN_TOKEN not in text
    assert "brg_SECRETVALUE_only_shown_once" not in text
    assert {s[2]["subject"][0] for s in calls("GET")} == {REFUSED_SUBJECT}


def test_a_label_the_gateway_would_refuse_is_refused_by_the_mock(admin):
    """The label is the other field the admin API validates: `check_label`, the
    gateway's rule, the gateway's sentence."""
    too_long = "x" * 121
    view, key, err = gateway_admin.create_key(DEV_USER, too_long)
    assert (view, key) == (None, None)
    assert str(err) == gateway_rules.label_problem(too_long)
    assert "120 characters or fewer" in str(err)

    with_tab = "my\tlabel"
    _view, _key, err = gateway_admin.create_key(DEV_USER, with_tab)
    assert str(err) == gateway_rules.label_problem(with_tab)
    assert "control characters" in str(err)


def test_the_mock_refuses_what_the_real_admin_api_refuses(admin):
    """Three refusals the page never asks for, so that the mock stays the
    gateway's admin surface and does not turn into a friendlier one: a
    permission in the body, a request with no subject, and a window of days."""
    hdr = {"Authorization": f"Bearer {ADMIN_TOKEN}"}

    r = requests.post(admin + "/admin/keys", json={"subject": DEV_USER, "restricted": True},
                      headers=hdr, timeout=10)
    assert r.status_code == 400
    assert "only the CLI moves a limit" in r.json()["error"]["message"]

    r = requests.post(admin + "/admin/keys", json={"label": "no subject"}, headers=hdr,
                      timeout=10)
    assert r.status_code == 400
    assert "must be an email address" in r.json()["error"]["message"]

    r = requests.delete(admin + "/admin/keys/brg_ab12cd", headers=hdr, timeout=10)
    assert r.status_code == 400 and r.json()["error"]["code"] == "subject_required"
    assert STORE["keys"]["brg_ab12cd"]["status"] == "active"

    r = requests.get(admin + "/admin/usage", params={"days": 999}, headers=hdr, timeout=10)
    assert r.status_code == 400
    assert "days must be between 1 and 365" in r.json()["error"]["message"]


# --- the token never leaves --------------------------------------------------

def test_the_token_is_never_rendered_or_logged(admin, capfd):
    at = run_page()
    at.session_state["keys_new_label"] = "phone"
    button(at, "Create key").click()
    at.run()
    button(at, "Revoke").click()
    at.run()
    button(at, "Yes, revoke").click()
    at.run()
    out, err = capfd.readouterr()
    assert ADMIN_TOKEN not in shown(at)
    assert ADMIN_TOKEN not in out + err
    # and a message that did carry it would have it taken out on the way
    assert gateway_admin._scrub(f"boom {ADMIN_TOKEN}") == "boom ‹redacted›"


def test_the_confirm_slot_cannot_revoke_somebody_elses_key(admin):
    """Even with another key's id planted in the session, the request names the
    signed-in user — and the gateway refuses it."""
    from streamlit.testing.v1 import AppTest
    at = AppTest.from_file(KEYS_PAGE, default_timeout=60)
    at.session_state["keys_confirm_revoke"] = "brg_ef34gh"
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    button(at, "Yes, revoke").click()
    at.run()
    deleted = calls("DELETE")[-1]
    assert deleted[1] == "/admin/keys/brg_ef34gh"
    assert deleted[2]["subject"] == [DEV_USER]
    assert STORE["keys"]["brg_ef34gh"]["status"] == "active"     # untouched
    assert "Could not revoke" in shown(at)


def test_a_refused_token_is_reported_without_it(admin, monkeypatch):
    monkeypatch.setenv("AIUI_GATEWAY_ADMIN_TOKEN", "wrong-token")
    at = run_page()
    text = shown(at)
    assert "wrong-token" not in text
    assert "admin token" in text           # the gateway's own 401, and nothing of ours


# --- the module's own arithmetic ---------------------------------------------

def test_formatting_helpers():
    assert gateway_admin.fmt_when(0) == "never"
    assert gateway_admin.fmt_when(None) == "never"
    assert gateway_admin.fmt_when(1766361600) == '<span title="EST">Dec 21 2025, 19:00</span>'
    header, body = gateway_admin.keys_table(
        [{"key_id": "brg_a", "label": "", "status": "active", "created": 0,
          "last_used": 0, "rate_limit_per_min": 0, "daily_token_budget": None}])
    assert header[0] == "Key id"
    assert body == [["brg_a", "—", "never", "never", "active", "—", "unlimited"]]

    header, body = gateway_admin.usage_table(
        [{"key_id": "brg_a", "label": "x", "daily_token_budget": 1000,
          "days": [{"day": today(), "requests": 2, "tokens_in": 100, "tokens_out": 50}]}])
    row = [r for r in body if r[2] == gateway_admin.fmt_day(today())][0]
    assert row[3:] == ["2", "100", "50", "850 of 1,000"]
    total = [r for r in body if "total" in r[2]][0]
    assert total[3:] == ["2", "100", "50", "850 of 1,000"]

    header, body = gateway_admin.usage_table([{"key_id": "brg_b", "days": []}])
    assert body[0][2] == "no requests"


def test_every_call_goes_to_the_admin_api_with_the_token(admin):
    run_page()
    assert calls(), "the page made no call at all"
    assert all(s[4] == ADMIN_TOKEN for s in calls())
    assert all(s[1].startswith("/admin/") for s in calls())
    # and the page's own key never appears in a request it did not need
    assert "brg_SECRETVALUE_only_shown_once" not in json.dumps(Handler.seen, default=str)