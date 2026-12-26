"""B4 — the Compact button: the model summarizes every turn except the last
four; from the next message on, what is sent becomes [summary] + those last
four turns. The originals stay in the stored session, collapsed under
"earlier messages (compacted)"; it can compact again; saved turns are never
deleted.

    .venv/bin/python -m pytest python/tests/test_compact.py -q
"""
from __future__ import annotations

import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

CATALOG = {"machines": [{"name": "CA-1", "display_name": "CA-1", "has_rig_switch": False,
                         "reachable": True, "auto_switch": False, "hold_until": None,
                         "models": [{"id": "CA-1/strata", "engine": "strata",
                                     "label": "Strata", "state": "active",
                                     "uncensored": False, "family": None, "vision": False}],
                         "families": [], "family_vision": {}}],
           "families": []}

SUMMARY_TEXT = "The user asked about colours; the fox is red."
SECOND_SUMMARY = "A longer conversation, folded once more."


def _sse(chunks):
    return b"".join(b"data: " + json.dumps(c).encode() + b"\n\n" for c in chunks) \
        + b"data: [DONE]\n\n"


def _delta(reasoning=None, content=None, finish=None):
    return {"id": "c1", "object": "chat.completion.chunk", "created": 1,
            "model": "m", "choices": [{"index": 0,
                                          "delta": {"content": content} if content else {},
                                          "finish_reason": finish}]}


def _is_summary(req):
    first = (req.get("messages") or [{}])[0].get("content") or ""
    return str(first).startswith("Summarize")


class Handler(BaseHTTPRequestHandler):
    requests = []
    summary_text = SUMMARY_TEXT

    def log_message(self, *a):
        pass

    def do_GET(self):
        raw = json.dumps(CATALOG).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        Handler.requests.append(body)
        if _is_summary(body):
            raw = json.dumps({"id": "cmpl-1", "object": "chat.completion",
                              "created": 1, "model": "m",
                              "choices": [{"index": 0,
                                           "message": {"role": "assistant",
                                                       "content": Handler.summary_text},
                                           "finish_reason": "stop"}],
                              "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                                        "total_tokens": 15}}).encode()
        else:
            raw = _sse([_delta(content="It is red."), _delta(finish="stop")])
        self.send_response(200)
        self.send_header("Content-Type",
                         "application/json" if _is_summary(body) else "text/event-stream")
        if not _is_summary(body):
            self.send_header("X-Rig-Machine", "CA-1")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def _start():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    env = {"AIUI_DEV_LOCAL": "1", "STREAMLIT_SERVER_ADDRESS": "127.0.0.1",
           "AIUI_GATEWAY_URL": f"http://127.0.0.1:{srv.server_address[1]}/v1",
           "AIUI_GATEWAY_KEY": "test-key",
           "AIUI_MCP_URL": "http://127.0.0.1:9"}      # not the real tool proxy
    old = {k: os.environ.get(k) for k in env}
    os.environ.update(env)
    for k in ("AIUI_DEV_EMAIL", "AIUI_OWNERS", "LLM_BACKENDS", "RIG_SWITCHES"):
        os.environ.pop(k, None)
    return srv, old


def _stop(srv, old):
    for k, v in old.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    import rig_gateway
    rig_gateway.invalidate(force=True)
    srv.shutdown()
    srv.server_close()


def _page():
    from streamlit.testing.v1 import AppTest
    return AppTest.from_file(
        str(Path(__file__).resolve().parent.parent / "chat" / "app_chat.py"),
        default_timeout=90)


def _compact_button(at):
    return next(b for b in at.bottom.button if b.label == "compact")


def _turns(at_text=None):
    return [r for r in Handler.requests if not _is_summary(r)]


def _summaries():
    return [r for r in Handler.requests if _is_summary(r)]


def test_compact_sends_summary_plus_last_four_turns():
    """Five turns, then Compact: the summary covers everything except the
    last four (q1 only), the page says one turn was compacted and shows the
    originals collapsed, and the next message sends [summary] + q2..q5."""
    Handler.requests = []
    Handler.summary_text = SUMMARY_TEXT
    srv, old = _start()
    try:
        at = _page()
        at.run()
        assert not at.exception, [e.value for e in at.exception]
        for q in ("q1", "q2", "q3", "q4", "q5"):
            at.chat_input[0].set_value(q)
            at.run()
            assert not at.exception, [e.value for e in at.exception]

        _compact_button(at).click()
        at.run()
        assert not at.exception, [e.value for e in at.exception]
        caps = [str(c.value) for c in at.caption]
        assert any("1 turn compacted" in t for t in caps), caps
        # the originals stay visible, collapsed under the expander
        assert any("earlier messages (compacted)" in str(e.label) for e in at.expander)
        assert any("q1" in str(m.value) for m in at.markdown)

        # the summary call carried only the turns before the cut
        assert len(_summaries()) == 1, _summaries()
        excerpt = _summaries()[0]["messages"][0]["content"]
        assert "q1" in excerpt and "q5" not in excerpt

        at.chat_input[0].set_value("what did I ask first?")
        at.run()
        assert not at.exception, [e.value for e in at.exception]
        sent = json.dumps([m.get("content") for m in _turns()[-1]["messages"]])
        assert "earlier messages (compacted)" in sent and SUMMARY_TEXT in sent
        assert "q1" not in sent                       # folded into the summary
        for q in ("q2", "q3", "q4", "q5"):      # the last four: raw
            assert q in sent, q
        # the stored session never lost a turn
        assert len(at.session_state["chat_messages"]) == 12
    finally:
        _stop(srv, old)


def test_compact_on_a_short_chat_says_there_is_nothing_to_do():
    """Four turns or fewer: the last four are all there is — no summary
    call, no compaction stored."""
    Handler.requests = []
    srv, old = _start()
    try:
        at = _page()
        at.run()
        assert not at.exception, [e.value for e in at.exception]
        for q in ("one", "two", "third", "fourth"):
            at.chat_input[0].set_value(q)
            at.run()
            assert not at.exception, [e.value for e in at.exception]

        _compact_button(at).click()
        at.run()
        assert not at.exception, [e.value for e in at.exception]
        assert any("Nothing to compact" in str(e.value) for e in at.error)
        assert not _summaries()
        assert "compact" not in at.session_state
    finally:
        _stop(srv, old)


def test_it_can_be_compacted_again():
    """Compact, chat two more turns, compact again: the second summary
    covers the first three turns, the send is [new summary] + the last four,
    and no stored turn was ever deleted."""
    Handler.requests = []
    Handler.summary_text = SUMMARY_TEXT
    srv, old = _start()
    try:
        at = _page()
        at.run()
        assert not at.exception, [e.value for e in at.exception]
        for q in ("q1", "q2", "q3", "q4", "q5"):
            at.chat_input[0].set_value(q)
            at.run()
            assert not at.exception, [e.value for e in at.exception]

        _compact_button(at).click()
        at.run()
        assert not at.exception, [e.value for e in at.exception]
        assert any("1 turn compacted" in str(c.value) for c in at.caption)

        for q in ("q6", "q7"):
            at.chat_input[0].set_value(q)
            at.run()
            assert not at.exception, [e.value for e in at.exception]

        Handler.summary_text = SECOND_SUMMARY
        _compact_button(at).click()
        at.run()
        assert not at.exception, [e.value for e in at.exception]
        assert any("3 turns compacted" in str(c.value) for c in at.caption)
        assert len(_summaries()) == 2

        at.chat_input[0].set_value("continue")
        at.run()
        assert not at.exception, [e.value for e in at.exception]
        sent = json.dumps([m.get("content") for m in _turns()[-1]["messages"]])
        assert "earlier messages (compacted)" in sent
        assert SECOND_SUMMARY in sent and SUMMARY_TEXT not in sent
        # the newest turns ride along; the folded ones do not
        for q in ("q4", "q5", "q6", "q7"):
            assert q in sent, q
        assert "q1" not in sent and "q2" not in sent and "q3" not in sent
        # nothing was deleted: seven turns are still stored, plus the new one
        assert len(at.session_state["chat_messages"]) == 16
    finally:
        _stop(srv, old)

from test_session_cache import fs     # noqa: E402,F401  (fixture re-export)


@pytest.mark.parametrize("leave", ["new", "open", "delete"])
def test_a_summary_never_goes_with_another_chat(fs, leave):  # noqa: F811
    """Compact a chat, leave it for a new or another one: nothing of the
    summary is sent there, and all of the other chat's turns are."""
    Handler.requests = []
    Handler.summary_text = SUMMARY_TEXT
    srv, old = _start()

    def run(at):
        at.run()
        assert not at.exception, [e.value for e in at.exception]
        return at

    def click(at, match):
        next(b for b in at.button if match(b)).click()
        return run(at)
    try:
        at = run(_page())
        for q in ("q1", "q2", "q3", "q4", "q5"):
            at.chat_input[0].set_value(q)
            run(at)
        fs.seed_chat("chat", "other", "dev@example.invalid", "Other",
                updated_at="2026-01-01T00:00:00+00:00",
                messages=[{"role": "user", "content": "o1"},
                          {"role": "assistant", "content": "a1"},
                          {"role": "user", "content": "o2"},
                          {"role": "assistant", "content": "a2"}])
        import session_cache
        session_cache.invalidate()
        _compact_button(at).click()
        run(at)
        assert at.session_state["compact"]["summary"] == SUMMARY_TEXT
        sid = at.session_state["chat_session_id"]

        click(at, {"new": lambda b: "New chat" in b.label,
                   "open": lambda b: b.key == "chat_open_other",
                   "delete": lambda b: b.key == f"chat_del_{sid}"}[leave])
        if leave == "delete":
            click(at, lambda b: b.key == f"chat_del_yes_{sid}")
        assert not any("compacted" in str(c.value) for c in at.caption)
        at.chat_input[0].set_value("hello there")
        run(at)
        sent = json.dumps([m.get("content") for m in _turns()[-1]["messages"]])
        assert "hello there" in sent
        assert "earlier messages (compacted)" not in sent and SUMMARY_TEXT not in sent
        assert ("o1" in sent and "o2" in sent) == (leave == "open")
    finally:
        _stop(srv, old)
