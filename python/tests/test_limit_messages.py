"""The 429s: which limit said no, and in whose words.

The gateway counts a chat against the app that carries it and against the
person behind it, and answers a refusal with `error.code` naming the one that
said no. These tests pin what each code turns into on the page: the person's
own limit said out loud, a shared ceiling as a busy service, and no rewording
of anything that is not a limit.

The bodies are the ones rig-gateway builds (`_limit_error`), and the last test
drives a real refusal over HTTP through the OpenAI client so the whole path —
`refusal_from` → `limit_message` → `show_refusal` — is checked, not just the
wording. Nothing here touches a fixed port or a real gateway.

    .venv/bin/python -m pytest python/tests/test_limit_messages.py -q
"""
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

PY = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PY)

import rig_gateway                                    # noqa: E402

KEY = "aihub-dev"


# --- the gateway's own 429 bodies ---------------------------------------------

def person_rate(wait: float = 42.5) -> dict:
    return {"message": f"person rate limit reached (60 per minute), "
                       f"resets in {wait:g}s",
            "type": "rate_limit_error", "code": "person_rate_limited"}


def person_tokens(resets_at: int) -> dict:
    return {"message": "person daily token limit reached (200000 tokens), "
                       f"resets at {resets_at}",
            "type": "rate_limit_error", "code": "person_daily_tokens",
            "resets_at": resets_at,
            "reset_time": time.strftime("%Y-%m-%dT00:00:00Z",
                                        time.gmtime(resets_at))}


def refused(body: dict, status: int = 429) -> rig_gateway.Refused:
    """A Refused carrying the gateway's inner error object, as refusal_from
    hands it over after unwrapping the {"error": …} envelope."""
    return rig_gateway.Refused(status, body)


NOW = 1798134480.0          # 2026-12-24T17:48:00Z: 6 h 12 min before midnight


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    """The module's own clock, still; the rest of the process keeps real time."""
    monkeypatch.setattr(rig_gateway, "time",
                        SimpleNamespace(**{**vars(time), "time": lambda: NOW}))


def fields(code: str, **more) -> dict:
    """A 429 of a gateway that says it in fields (rig-gateway F3)."""
    day = code.endswith("daily_tokens")
    who = code.split("_")[0]
    return {"message": f"{who} daily token limit reached (200000 tokens), resets at "
                       "2026-12-25T00:00:00+0000" if day else
                       f"{who} rate limit reached (60 per minute), resets in 39.6s",
            "code": code, "window": "day" if day else "minute", "type": "rate_limit_error",
            "limit": 200000 if day else 60, "retry_after_s": 22320 if day else 40,
            "resets_at": "2026-12-25T00:00:00Z" if day else "2026-12-24T17:48:40Z",
            **({"reset_time": "2026-12-25T00:00:00+0000"} if day else {}), **more}


# --- the gateway's fields ---------------------------------------------------------

RATE = "You have reached your limit of 60 requests per minute. "
DAY = "You have used today's 200,000 tokens. "


@pytest.mark.parametrize("code, words", [
    ("person_rate_limited", RATE + "Try again in 40 seconds."),
    ("person_daily_tokens", DAY + "The limit resets in 6 h 12 min."),
    ("app_rate_limited", "The service is busy right now. Try again in 40 seconds."),
    ("app_daily_tokens", "The service is busy right now. Try again in 6 h 12 min.")])
def test_the_fields_say_it(code, words):
    assert rig_gateway.limit_message(refused(fields(code))) == words
    # and they are enough: nothing is read out of the sentence
    assert rig_gateway.limit_message(refused(fields(code, message="limit reached"))) == words


@pytest.mark.parametrize("missing", [("retry_after_s",), ("retry_after_s", "resets_at"),
                                     ("retry_after_s", "resets_at", "reset_time")])
def test_the_wait_is_found_wherever_it_is(missing):
    body = {k: v for k, v in fields("person_daily_tokens").items() if k not in missing}
    assert rig_gateway.limit_message(refused(body)) == DAY + "The limit resets in 6 h 12 min."


@pytest.mark.parametrize("at", ["2026-12-25T00:00:00Z", "2026-12-25T00:00:00+0000",
                                "2026-12-24T19:00:00-0500", "2026-12-25T00:00:00",
                                1798156800, "1798156800"])
def test_a_reset_in_any_shape(at):
    body = {"code": "person_daily_tokens", "limit": 200000, "resets_at": at}
    assert rig_gateway.limit_message(refused(body)) == DAY + "The limit resets in 6 h 12 min."


@pytest.mark.parametrize("bad", ["soon", True, -5, [], {}, "2026-99-99T00:00:00Z", 1e30,
                                 float("nan"), float("inf")])
def test_fields_that_make_no_sense_are_left_out(bad):
    body = {"code": "person_daily_tokens", "limit": bad, "resets_at": bad,
            "retry_after_s": bad, "window": bad}
    assert rig_gateway.limit_message(refused(body)) == "You have used today's token allowance."


def test_a_limit_that_has_reset_meanwhile():
    body = fields("person_daily_tokens", resets_at="2026-12-24T17:00:00Z")
    del body["retry_after_s"]
    assert rig_gateway.limit_message(refused(body)) == \
        DAY + "The limit has just reset: try again."


@pytest.mark.parametrize("seconds, words", [
    (0, "1 second"), (0.4, "1 second"), (39.2, "40 seconds"), (60, "60 seconds"),
    (90, "90 seconds"), (91, "2 min"), (3599, "1 h"), (3600, "1 h"), (3601, "1 h 1 min"),
    (22320, "6 h 12 min"), (86400, "24 h")])
def test_a_duration_is_rounded_up(seconds, words):
    assert rig_gateway._duration(seconds) == words


def test_the_header_is_used_when_the_body_does_not_say():
    response = SimpleNamespace(status_code=429, headers={"Retry-After": "40"},
                               json=lambda: {"error": {"code": "person_rate_limited"}})
    ref = rig_gateway.refusal_from(SimpleNamespace(response=response))
    assert rig_gateway.limit_message(ref).endswith("Try again in 40 seconds.")


def test_no_iso_time_reaches_the_page_even_for_an_unknown_limit(tmp_path):
    for code in ("some_new_limit", "person_daily_tokens", "app_daily_tokens"):
        for body in (fields(code, message=fields("person_daily_tokens")["message"]),
                     {"code": code, "message": fields("person_daily_tokens")["message"]}):
            at = render_app(tmp_path, 429, body)
            words = " ".join(e.value for e in [*at.error, *at.caption])
            assert words and not rig_gateway._ISO_RE.search(words) and "UTC" not in words
    assert rig_gateway._without_iso(fields("person_daily_tokens")["message"]) == \
        "person daily token limit reached (200000 tokens), resets in 6 h 12 min"


def test_the_langchain_client_does_not_sit_out_the_retry_after(mock_gateway):
    """langchain's client retries by itself unless told not to, and would sleep."""
    pytest.importorskip("langchain_openai", reason="only the command-line apps need langchain")
    from langchain_openai import ChatOpenAI
    _Responder.body = fields("person_rate_limited")
    kwargs, err = rig_gateway.chat_openai_kwargs({})
    assert err is None
    started = time.monotonic()
    with pytest.raises(Exception) as caught:
        ChatOpenAI(model="CA-1/strata", **kwargs).invoke("hi")
    assert time.monotonic() - started < 5
    assert rig_gateway.limit_message(rig_gateway.refusal_from(caught.value)) == \
        RATE + "Try again in 40 seconds."


# --- the wording ---------------------------------------------------------------

def test_a_persons_own_rate_says_what_the_limit_is_and_when_to_come_back():
    msg = rig_gateway.limit_message(refused(person_rate(40)))
    assert msg == ("You have reached your limit of 60 requests per minute. "
                   "Try again in 40 seconds.")


def test_a_fractional_wait_is_never_promised_as_zero_seconds():
    msg = rig_gateway.limit_message(refused(person_rate(0.4)))
    assert "Try again in 1 second." in msg


def test_a_persons_token_allowance_says_what_they_used_and_when_it_resets():
    msg = rig_gateway.limit_message(refused(person_tokens(int(NOW) + 6 * 3600 + 12 * 60)))
    assert msg == "You have used today's 200,000 tokens. The limit resets in 6 h 12 min."


def test_a_reset_is_shown_only_when_the_gateway_gave_one():
    body = person_tokens(0)
    body.pop("resets_at")
    body.pop("reset_time")
    msg = rig_gateway.limit_message(refused(body))
    assert msg.startswith("You have used today's 200,000 tokens.")
    assert "resets" not in msg


def test_the_apps_shared_ceiling_is_a_busy_service_not_the_users_fault():
    for code in ("app_rate_limited", "app_daily_tokens"):
        body = person_rate()
        body["code"] = code
        assert rig_gateway.limit_message(refused(body)) == \
            rig_gateway.BUSY_MESSAGE


def test_a_rig_keys_plain_limits_read_as_a_busy_service_too():
    body = person_rate()
    body["code"] = "rate_limit_exceeded"
    assert rig_gateway.limit_message(refused(body)) == rig_gateway.BUSY_MESSAGE


def test_something_that_is_not_a_limit_is_left_to_the_pages_own_wording():
    hold = refused({"message": "main/vlm is not running and this key may not "
                               "switch it", "code": "model_not_running",
                    "running": ["main/strata"]}, status=409)
    assert rig_gateway.limit_message(hold) is None
    assert rig_gateway.limit_message(refused(person_rate(), status=503)) is None


def test_a_429_whose_code_nobody_knows_falls_back_to_the_gateways_sentence():
    body = person_rate()
    body["code"] = "some_new_limit"
    # Not a code this module understands: no rewording, but the gateway's own
    # words rather than a bare "HTTP 429".
    assert rig_gateway.limit_message(refused(body)) is None


def test_a_429_without_a_message_still_says_something_true():
    body = {"type": "rate_limit_error", "code": "person_daily_tokens"}
    assert rig_gateway.limit_message(refused(body)) == \
        "You have used today's token allowance."


# --- the page ------------------------------------------------------------------

class _Responder(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    body: dict = {}

    def log_message(self, *a):
        pass

    def do_POST(self):
        raw = json.dumps({"error": _Responder.body}).encode()
        self.send_response(429)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        if "retry_after_s" in _Responder.body:
            self.send_header("Retry-After", str(_Responder.body["retry_after_s"]))
        self.end_headers()
        self.wfile.write(raw)


@pytest.fixture
def mock_gateway(monkeypatch):
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Responder)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("AIUI_GATEWAY_URL",
                       f"http://127.0.0.1:{server.server_address[1]}/v1")
    monkeypatch.setenv("AIUI_GATEWAY_KEY", KEY)
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def render_app(tmp_path, status: int, body: dict, draft: str = "") -> "AppTest":
    """The refusal rendered by a page, as AppTest needs one: the script carries
    the body it was handed (AppTest re-executes the source, so nothing from the
    calling frame survives into it)."""
    from streamlit.testing.v1 import AppTest

    script = tmp_path / f"render_{status}.py"
    script.write_text(
        "import sys\n"
        f"sys.path.insert(0, {PY!r})\n"
        "import rig_gateway\n"
        "def render():\n"
        f"    ref = rig_gateway.Refused({status}, {body!r})\n"
        f"    rig_gateway.show_refusal(ref, draft={draft!r})\n"
        "render()\n")
    at = AppTest.from_file(str(script), default_timeout=30)
    at.run()
    assert at.exception == [], at.exception
    return at


def test_the_gateway_s_429_arrives_as_a_limit_refusal(mock_gateway):
    """Over HTTP, through the client the Chat page uses: the openai SDK raises
    a RateLimitError and refusal_from reads the code and message out of it —
    the same body the page then renders (next test)."""
    _Responder.body = person_rate(30)
    client, err = rig_gateway.client({})
    assert client is not None, err
    with pytest.raises(Exception) as caught:
        client.chat.completions.create(model="main/strata",
                                       messages=[{"role": "user", "content": "hi"}])
    ref = rig_gateway.refusal_from(caught.value)
    assert ref is not None and ref.status == 429
    assert ref.code == "person_rate_limited"
    assert rig_gateway.limit_message(ref) == \
        "You have reached your limit of 60 requests per minute. " \
        "Try again in 30 seconds."


def test_the_page_says_the_limit_and_offers_no_other_model(tmp_path):
    at = render_app(tmp_path, 429, person_rate(30), draft="hi there")
    assert any("You have reached your limit of 60 requests per minute."
               in e.value for e in at.error), [e.value for e in at.error]
    assert any("Try again in 30 seconds." in e.value for e in at.error)
    assert at.button == []          # nothing to click: the model is not the problem
    # and the draft is not silently dropped
    assert any("still in the chat above" in c.value for c in at.caption)


def test_a_refusal_that_is_not_a_limit_still_offers_the_running_model(tmp_path):
    at = render_app(tmp_path, 409, {"message": "not running and may not switch",
                                    "code": "model_not_running",
                                    "running": ["main/strata"]})
    assert any("Use main/strata" in b.label for b in at.button)
    assert not any("limit of" in e.value for e in at.error)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))