"""Long attachments and long messages: what goes to the model, what the user is told,
what is refused, and that what is stored comes back whole.

All text is made up here. The store and the bucket are fakes, the crypto is real, and
the gateway is a mock on a free loopback port.

    .venv/bin/python -m pytest python/tests/test_long.py -q
"""
import io
import json
import threading
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
import requests
from google.api_core.exceptions import NotFound
from streamlit.testing.v1 import AppTest
from test_account import FakeBucket
from test_encrypt import CHAT, ME, MINE, OTHER, fs, mine  # noqa: F401
from test_session_cache import fs as open_fs  # noqa: F401

import attachments
import budget
import export_chats
import gateway_admin
import rig_gateway
import session_cache
import session_store
import token_table
import tool_loop
import vault

CHATS = "aiui_chat_sessions"
UNDER = f"{CHATS}/c1/messages"
MILLION = 1_048_576


def text_of(n, tag="line"):
    """n characters, no two lines alike, so that a part cannot pass for another."""
    out, i = io.StringIO(), 0
    while out.tell() < n:
        out.write(f"{tag} {i}: the quick brown fox jumps over the lazy dog\n")
        i += 1
    return out.getvalue()[:n]


def file_of(n, name="longtest.txt"):
    return attachments.extract(name, text_of(n).encode())


# --- the budget ------------------------------------------------------------------------------

def test_tokens_are_estimated_on_the_high_side():
    assert budget.UNSEEN.tokens("x" * 35) == 10 and budget.UNSEEN.tokens("x" * 36) == 11
    assert budget.UNSEEN.tokens(None) == budget.UNSEEN.tokens("") == 0
    assert budget.UNSEEN.tokens("漢" * 35) == 30                    # by bytes: not 10
    assert budget.UNSEEN.tokens("\ud83e") == 1                     # half an emoji


def test_a_file_that_fits_goes_whole():
    r = file_of(450_000)
    assert len(r["text"]) == 450_000                        # nothing is lost at upload
    why, needed = budget.fit([r], 1000, MILLION)
    assert why is None and "sent" not in r and budget.notice(r) is None
    assert needed == 1000 + budget.UNSEEN.tokens(r["text"]) + budget.FILE_TOKENS
    assert r["text"] in attachments.document_context([r])


def test_the_room_is_the_window_less_the_answer_and_what_is_there():
    r = file_of(35_000)                                     # 10,000 tokens
    taken = 50_000
    exact = taken + 10_000 + budget.FILE_TOKENS + budget.RESERVED_OUTPUT
    assert budget.fit([r], taken, exact)[0] is None and "sent" not in r
    assert budget.fit([r], taken, exact - 1)[0] is None and r["sent"] < 35_000


@pytest.mark.parametrize("window, kept", [(8192, 2048), (32_768, 8192), (MILLION, 8192)])
def test_a_small_window_is_not_all_kept_for_the_answer(window, kept):
    assert budget.reserved(window) == kept


def test_a_cut_file_is_said_to_be_cut_to_both():
    r = file_of(3_900_000)
    why, needed = budget.fit([r], 0, 131_072)
    assert why is None and needed <= 131_072 - budget.RESERVED_OUTPUT
    assert budget.notice(r) == ("longtest.txt: only the first 11% was sent, 419 KB of 3.9 MB "
                                "(context full)")
    said = attachments.document_context([r])
    assert r["text"][:r["sent"]] in said and r["text"][:r["sent"] + 1] not in said
    assert f"only the first 11% of longtest.txt is above, {r['sent']:,} of 3,900,000" in said
    assert budget.UNSEEN.tokens(said) <= needed + 60               # the sentence that introduces them
    assert len(r["text"]) == 3_900_000                      # the rest is still stored


def test_less_than_a_twentieth_is_refused():
    r = file_of(3_900_000)
    why, _ = budget.fit([r], 0, 32_768)
    assert "longtest.txt (3.9 MB) was not sent: less than 5% of it would fit" in why
    assert "sent" not in r
    why, _ = budget.fit([file_of(1000)], 131_000, 131_072)  # a full chat
    assert "already takes about 131,000 of the model's 131,072 tokens" in why


def test_only_the_largest_file_is_cut():
    big, small = file_of(500_000, "big.txt"), file_of(9000, "small.txt")
    why, needed = budget.fit([big, small], 0, 100_000)
    assert why is None and "sent" not in small and 0 < big["sent"] < 500_000
    assert needed <= 100_000 - budget.RESERVED_OUTPUT


def test_a_cut_never_splits_a_character():
    text = "é漢🦊\ud83e" * 500
    for limit in range(0, 60):
        n = budget.prefix(text, limit)
        assert budget.size(text[:n]) <= limit < budget.size(text[:n + 1])


def test_a_window_nobody_declares():
    r = file_of(200_000)
    why, _ = budget.fit([r], 0, None)
    assert why is None and "(the model's context size is not known)" in budget.notice(r)
    why, _ = budget.fit([file_of(200_000)], 0, None, starting=True)
    assert "Load the model first" in why
    assert budget.fit([file_of(2000)], 0, None, starting=True)[0] is None


def test_history_is_what_the_engine_counted_where_that_holds():
    usage = {"prompt_tokens": 900, "completion_tokens": 100}
    chat = [{"role": "user", "content": "x" * 35_000},
            {"role": "assistant", "content": "y" * 35, "usage": usage}]
    assert budget.of_history(chat, 500) == 1000             # not 10,000
    assert budget.of_history(chat + [{"role": "user", "content": "z" * 35}], 500) == 1010
    assert budget.of_history(chat, 500, counted=False) == 10_510
    chat[1]["steps"] = [{"kind": "fetch"}]                  # pages that are not sent again
    assert budget.of_history(chat, 500) == 10_510
    cut = {"role": "user", "content": "", "attachments": [{"text": "x" * 3500, "sent": 350}]}
    assert budget.of_messages([cut]) == 100 + budget.FILE_TOKENS
    pictures = {"role": "user", "content": "", "attachments": [{"kind": "image"}] * 9}
    assert budget.of_messages([pictures], images=4) == 4 * budget.IMAGE_TOKENS


def test_a_chat_with_files_that_outgrew_the_model_is_refused():
    chat = [{"role": "user", "content": "?", "attachments": [file_of(1000)]}]
    assert "about 40,000 tokens" in budget.overflow(chat, 40_000, 32_768)
    assert budget.overflow(chat, 30_000, 32_768) is budget.overflow(chat, 40_000, None) is None
    assert budget.overflow([{"role": "user", "content": "?"}], 40_000, 32_768) is None


def test_a_request_over_what_is_left_today_is_refused():
    assert budget.over_quota(5000, None) is budget.over_quota(5000, 5000) is None
    said = budget.over_quota(129_000, 50_000)
    assert "about 129,000 tokens, and you have 50,000 left today" in said


@pytest.mark.parametrize("row, owner, left", [
    ({"remaining_today": 1200}, False, 1200), ({"remaining_today": 0}, False, 0),
    ({"remaining_today": None}, False, None), ({}, False, None), (None, False, None),
    ({"remaining_today": 1200}, True, None),        # the owner key has terms of its own …
    ({"remaining_today": 1200, "days": [{"day": "2026-12-29", "apps": {
        "requests": 2, "tokens": 9}}]}, True, 1200)])       # … unless counted as this person
def test_what_is_left_today(monkeypatch, row, owner, left):
    monkeypatch.setattr(gateway_admin, "_no_answer_until", 0.0)
    monkeypatch.setattr(gateway_admin, "available", lambda: True)
    monkeypatch.setattr(gateway_admin, "person_usage", lambda who, timeout: (row, None))
    monkeypatch.setattr(rig_gateway, "using_owner_key", lambda: owner)
    assert gateway_admin.remaining_today(ME) == left


def test_a_key_service_that_is_down_is_not_asked_at_every_message(monkeypatch):
    asked = []
    monkeypatch.setattr(gateway_admin, "_no_answer_until", 0.0)
    monkeypatch.setattr(gateway_admin, "available", lambda: True)
    monkeypatch.setattr(gateway_admin, "person_usage", lambda who, timeout: (
        asked.append(who), (None, gateway_admin.AdminError("down")))[1])
    assert gateway_admin.remaining_today(ME) is gateway_admin.remaining_today(ME) is None
    assert asked == [ME]


def test_a_pdf_that_is_not_read_to_its_end_says_so(monkeypatch):
    from test_pdf import pdf
    from pypdf import PdfReader, PdfWriter
    out, many = PdfWriter(), io.BytesIO()
    for _ in range(5):
        out.append(PdfReader(io.BytesIO(pdf())))
    out.write(many)
    whole = attachments.extract("a.pdf", many.getvalue())
    assert whole["text"].count("--- page") == 5 and "pages_unread" not in whole
    monkeypatch.setattr(attachments, "PDF_CHARS", 1)
    part = attachments.persistable([attachments.extract("a.pdf", many.getvalue())])[0]
    assert "its last 4 pages were not read" in budget.notice(part)
    assert "the last 4 pages of a.pdf were not read" in attachments.document_context([part])


# --- what the engine counted before -------------------------------------------------------------

def prose(n):
    """n characters of paragraphs without a digit."""
    words = "the river report shows that many people often change their plan after a meeting".split()
    out, i = io.StringIO(), 0
    while out.tell() < n:
        out.write(" ".join(words[(i * k) % len(words)] for k in range(1, 60)))
        out.write(".\n" if i % 3 else ".\n\n")
        i += 1
    return out.getvalue()[:n]


def test_a_kind_without_an_entry_is_estimated_at_3_5():
    for rates in (budget.Rates(), budget.Rates({"txt": 6.05}), budget.Rates({"json": "x", "a": 99})):
        assert rates.tokens("x" * 35_000, "json") == rates.tokens("7" * 35_000, "json") == 10_000
    # what was observed: 4.1 MB is over a million tokens at 3.5, and is cut
    r = file_of(4_100_000)
    assert budget.fit([r], 1000, MILLION)[0] is None and r["sent"] < 4_100_000


def test_a_file_that_3_5_would_cut_goes_whole_with_an_entry():
    r = attachments.extract("a.txt", prose(4_100_000).encode())
    why, needed = budget.fit([r], 1000, MILLION, rates=budget.Rates({"txt": 5.1}))
    assert why is None and "sent" not in r
    assert needed == pytest.approx(1000 + 4_100_000 / 5.1 * 1.05, rel=0.001)    # 5% on top


def test_digits_are_a_token_each_whatever_the_rest_is():
    """As measured on Qwen4."""
    numbers = "7" * 700 + "x" * 60
    assert budget.Rates({"csv": 6}).tokens(numbers, "csv") == 746   # (700 + 60 / 6) + 5%
    assert budget.sample([("csv", numbers * 10)], 7200) == ("csv", 3)


def test_a_sample_is_of_the_kind_with_the_most_text():
    assert budget.sample([("txt", "x" * 100_000), ("", "x" * 100)], 20_020) == ("txt", 5)
    assert budget.sample([(None, "x" * 20_000), ("py", "x" * 80_000)], 25_000) == ("py", 4)


@pytest.mark.parametrize("counted", [None, 0, 5, 10_000, 10 ** 7])
def test_a_count_that_cannot_be_of_this_text_is_no_sample(counted):
    # 10,000: as many as the digits
    assert budget.sample([("txt", "x" * 100_000 + "7" * 10_000)], counted) is None


def test_a_short_chat_is_no_sample():
    """"hello" is 36 tokens on Qwen4, nearly all of them the chat template's: learned, it
    would cut the next file to a third of what 3.5 lets through."""
    assert budget.sample([(None, "You are a helpful, precise assistant."), ("", "hello")], 36) is None
    assert budget.sample([(None, "x" * 20_000), ("", "hello")], 5000) is None   # the tools, mostly


def test_a_counted_file_is_taken_at_its_count():
    text = prose(400_000)
    r = attachments.extract("a.txt", text.encode())
    exact = budget.UNSEEN.counted(text, 70_000, "txt")
    assert budget.fit([r], 0, 100_000, exact={id(r): exact}) == (None, 70_000 + budget.FILE_TOKENS)
    assert "sent" not in r                                  # at 3.5 it is 114,286, and cut
    budget.fit([r], 0, 60_000, exact={id(r): exact})        # a part was not counted: 5% free
    room = 60_000 - budget.RESERVED_OUTPUT - budget.FILE_TOKENS
    assert 0.90 * room < r["sent"] / 400_000 * 70_000 <= room / 1.05


# --- the engine says it is too long ------------------------------------------------------------

STRATA = ("request exceeds the context window: prompt (1100022 tokens) leaves no room to answer in the "
          "context (1048576); requests are never truncated")      # as it answered on 2026-12-29


@pytest.mark.parametrize("body, found", [
    ({"type": "invalid_request_error", "message": STRATA}, (1100022, 1048576, None)),
    ({"message": "request exceeds the context window: the prompt (1040000 tokens) leaves 8568 of the "
      "1048576-token context, fewer than the 16384 an answer needs; Strata never"}, None),
    ({"type": "exceed_context_size_error", "message": "the request exceeds the available context size",
      "n_prompt_tokens": 9000, "n_ctx": 8192}, (9000, 8192, None)),
    ({"message": "This model's maximum context length is 8192 tokens. However, your messages "
      "resulted in 9001 tokens."}, (9001, 8192, None)),
    ({"message": "the request exceeds the available context size"}, (None, None, None)),
    ({"message": "the prompt and its images do not match"}, 0), ({"message": None}, 0), (None, 0), ("x", 0)])
def test_what_an_engine_says_of_a_request_that_is_too_long(body, found):
    if found is None:
        found = (1040000, 1048576, 16384)
    assert budget.too_long(body) == (found or None)


@pytest.mark.parametrize("ratio", [5.1, 2.0])
def test_a_refused_file_is_cut_by_what_it_was_over_and_5_percent(ratio):
    """Taken for 5.1 characters a token, and it is fewer: the engine counted."""
    text = prose(800_000)
    r = attachments.extract("a.txt", text.encode())
    rates = budget.Rates({"txt": 7.5})
    window = 131_072
    assert budget.fit([r], 1000, window, rates=rates)[0] is None and "sent" not in r
    counted = 1000 + int(800_000 / ratio)
    assert budget.refit([r], 1000, budget.TooLong(counted, window, None), window, rates)
    over = counted - (window - budget.RESERVED_OUTPUT)
    goes = 1000 + r["sent"] / ratio
    assert goes == pytest.approx(counted - 1.05 * over, rel=0.05) and goes <= window - budget.RESERVED_OUTPUT
    assert "of 781 KB (context full)" in budget.notice(r)


def test_a_refusal_without_numbers_still_cuts():
    r = attachments.extract("a.txt", prose(900_000).encode())
    rates = budget.Rates({"txt": 7.9})
    budget.fit([r], 1000, 131_072, rates=rates)
    assert budget.refit([r], 1000, budget.TooLong(None, None, None), 131_072, rates)
    assert 0 < r["sent"] < 700_000


def test_nothing_to_cut_is_not_sent_again():
    full = budget.TooLong(140_000, 131_072, None)
    assert not budget.refit([], 1000, full, 131_072)
    assert not budget.refit([file_of(1000)], 139_000, full, 131_072)       # the chat fills it
    assert "is 140,000 tokens, and the model can read 131,072" in budget.still_too_long(full, None)


# --- the shared table ------------------------------------------------------------------------------

QWEN, TABLE = "CA-1/qwen4", "token_ratios"


def test_the_table_starts_with_what_was_measured(open_fs):
    found = token_table.ratios({}, QWEN)
    assert (found["txt"], found["py"], found["log"], found["csv"], found[""]) == (
        6.05, 3.93, 3.92, 1.0, 6.05)
    assert "json" not in found                              # was not measured: 3.5
    assert token_table.ratios({}, "CA-1/llama") == {}       # another tokenizer: 3.5
    # digits apart: bytes a token of the texts that were measured
    rates = budget.Rates(found)
    lines = "".join(f"line {i}: the quick brown fox jumps over the lazy dog\n" for i in range(5000))
    assert rates.tokens(lines, "log") == pytest.approx(83_890 * 1.05, rel=0.01)
    assert open_fs.docs.get(TABLE) is None                  # reading writes nothing


def test_a_count_moves_the_table_and_everybody_has_it(open_fs):
    token_table.learn({}, QWEN, ("txt", 5.05))
    assert token_table.ratios({}, QWEN)["txt"] == 5.8       # a quarter of the way
    token_table.learn({}, QWEN, ("json", 3.0))              # the first one of its kind
    token_table.learn({}, QWEN, ("", 5.05))
    token_table.learn({}, "CA-1/llama", ("txt", 4.0))
    assert token_table.ratios({}, QWEN)["csv"] == 1.0       # a merge: the others stay
    assert open_fs.docs[TABLE] == {
        "CA-1%2Fqwen4": {"model": QWEN, "ratios": {"txt": 5.8, "json": 3.0, "typed": 5.8}},
        "CA-1%2Fllama": {"model": "CA-1/llama", "ratios": {"txt": 4.0}}}


def test_only_what_the_chat_accepts_is_a_kind_and_small_moves_are_not_written(open_fs):
    for sample in (None, ("a secret name", 4.0), ("exe", 4.0), ("txt", 6.06)):
        token_table.learn({}, QWEN, sample)
    assert TABLE not in open_fs.docs


def test_without_firestore_the_table_lasts_as_long_as_the_process(open_fs, monkeypatch):
    monkeypatch.setattr(session_cache, "fs_client", lambda cfg: (None, "down"))
    token_table.learn({}, QWEN, ("json", 3.0))
    assert token_table.ratios({}, QWEN)["json"] == 3.0 and token_table.ratios({}, QWEN)["csv"] == 1.0


# --- counting with the gateway ---------------------------------------------------------------------

class Answer:
    def __init__(self, status, body):
        self.status_code, self.body = status, body

    def json(self):
        if self.body is None:
            raise requests.exceptions.JSONDecodeError("no", "", 0)
        return self.body


@pytest.mark.parametrize("status, body, count, asks", [
    (200, {"model": QWEN, "count": 87_000}, 87_000, 2),
    (404, {"error": {"message": "no route /v1/tokenize", "type": "invalid_request_error"}}, None, 1),
    (404, {"error": {"message": "unknown model", "code": "model_not_found"}}, None, 2),
    (409, {"error": {"message": "not running", "code": "model_not_running"}}, None, 2),
    (429, {"error": {"code": "person_rate_limited"}}, None, 2), (502, None, None, 1),
    (200, {"count": True}, None, 2), (200, {"count": "9"}, None, 2), (200, [], None, 2)])
def test_what_the_tokenize_route_answers(monkeypatch, status, body, count, asks):
    """`asks`: a route that is not there is not tried again at every message."""
    asked = []
    monkeypatch.setenv("AIUI_GATEWAY_URL", "http://gateway.invalid")
    monkeypatch.setattr(rig_gateway, "_no_count_until", 0.0)
    monkeypatch.setattr(rig_gateway.requests, "post", lambda url, **kw: (
        asked.append((url, kw["json"])), Answer(status, body))[1])
    assert [rig_gateway.count_tokens(QWEN, "text") for _ in range(2)] == [count] * 2
    assert asked == [("http://gateway.invalid/v1/tokenize", {"model": QWEN, "content": "text"})] * asks


@pytest.mark.parametrize("text, kept", [
    ("a" * 960 + "\n\n" + "b" * 500, 962),                  # the last paragraph that is whole
    ("a" * 960 + "\r\n\r\n" + "b" * 500, 964),
    ("a" * 960 + "\n\n" + "b" * 20 + "\n" + "c" * 500, 962),   # before a later line
    ("a" * 990 + "\n" + "b" * 500, 991),                    # a line
    ("a" * 990 + " " + "b" * 500, 991),                     # a word
    ("a" * 100 + "\n\n" + "b" * 1400, 1000),                # too far back
    ("a" * 1000 + "\n\n" + "b" * 500, 1000),                # just there
    ("a" * 1500, 1000), ("a\n" * 500, 1000)])
def test_a_cut_is_at_the_end_of_a_paragraph_or_line(text, kept):
    assert budget.at_a_boundary(text, 1000) == kept


@pytest.mark.parametrize("rates", [budget.Rates(), budget.Rates({"txt": 5.1})])
def test_a_file_is_cut_after_a_whole_paragraph_and_within_the_room(rates):
    r = attachments.extract("a.txt", prose(900_000).encode())
    why, needed = budget.fit([r], 0, 131_072, rates=rates)
    part = budget.sent_text(r)
    assert why is None and part.endswith(".\n\n") and r["text"].startswith(part)
    room = 131_072 - budget.RESERVED_OUTPUT - budget.FILE_TOKENS
    assert 0.95 * room <= rates.tokens(part, "txt") <= room and needed <= 131_072
    whole = 100 * len(part) // 900_000
    assert f"only the first {whole}% was sent" in budget.notice(r)
    assert f"only the first {whole}% of a.txt" in attachments.document_context([r])


def test_nearly_all_is_not_said_to_be_all():
    r = {"name": "a.txt", "text": "x" * 1000, "sent": 999}
    assert "the first 99% was sent" in budget.notice(r)


# --- a long message in the store -----------------------------------------------------------

class Bucket(FakeBucket):
    """As the real one: 404 for what is not there."""

    def blob(self, name):
        made = super().blob(name)
        read = made.download_as_bytes

        def download():
            if name not in self.files:
                raise NotFound("no such object")
            return read()
        made.download_as_bytes = download
        return made


@pytest.fixture
def bucket(monkeypatch):
    made = Bucket()
    monkeypatch.setattr(attachments, "bucket_for", lambda cfg: (made, None))
    return made


def save(mine, messages, sid="c1", user=ME):  # noqa: F811
    session_store.save_session(mine.client, "chat", user, sid, "t", messages)


def load(mine, sid="c1"):  # noqa: F811
    session_store.st.session_state.pop("_stored_chat", None)        # another browser session
    return session_store.load_session(mine.client, "chat", ME, sid)


def long_chat(n=1_800_000):
    return [{"role": "user", "content": text_of(n, "MARKER 🦊")},
            {"role": "assistant", "content": "MARKER answer"}]


def test_a_long_paste_is_saved_and_comes_back_whole(fs, mine, bucket):  # noqa: F811
    chat = long_chat()
    save(mine, chat)            # the fake refuses a document over 1 MiB, as Firestore does
    first, second = (fs.docs[UNDER][k] for k in sorted(fs.docs[UNDER]))
    (path, stored), = bucket.data.items()
    assert set(first["enc"]) == {"v", "path", "size"}
    assert (first["enc"]["path"], first["enc"]["size"]) == (path, len(stored))
    assert path.startswith(f"attachments/{MINE}/c1/messages/") and set(second["enc"]) == {"v", "data"}
    assert b"MARKER" not in stored and mine.dek not in stored
    assert load(mine)["messages"] == chat


def test_a_long_attachment_comes_back_whole_and_never_empty(fs, mine, bucket):  # noqa: F811
    r = file_of(1_500_000)
    budget.fit([r], 0, 131_072)
    chat = [{"role": "user", "content": "?", "attachments": attachments.persistable([r])}]
    save(mine, chat)
    back = load(mine)["messages"]
    assert back == chat and back[0]["attachments"][0]["text"] == r["text"]
    sent = attachments.openai_messages({}, back)[0]["content"][0]["text"]
    assert sent == attachments.openai_messages({}, chat)[0]["content"][0]["text"]
    assert "is empty" not in sent and r["text"][:r["sent"]] in sent


def test_where_the_line_is(fs, mine, bucket):  # noqa: F811
    extra = len(vault.seal(mine.dek, "chat", "c1", MINE, {"role": "user", "content": ""}, 0)["data"])
    fits = session_store.BODY_BYTES - extra
    save(mine, [{"role": "user", "content": "x" * fits}])
    assert not bucket.files
    save(mine, [{"role": "user", "content": "x" * (fits + 1)}], "c2")
    assert len(bucket.files) == 1


def test_a_later_save_does_not_write_the_long_one_again(fs, mine, bucket):  # noqa: F811
    chat, writes = long_chat(), []
    save(mine, chat)
    bucket.watch = lambda op, name: writes.append(op)
    save(mine, chat + [{"role": "user", "content": "more"}])
    assert writes == []
    load(mine)
    writes.clear()
    save(mine, chat + [{"role": "user", "content": "other"}])
    assert writes == [] and len(bucket.files) == 1


def test_an_object_no_message_names_any_more_is_deleted(fs, mine, bucket):  # noqa: F811
    save(mine, long_chat(300_000))
    old = set(bucket.files)
    changed = long_chat(400_000)
    save(mine, changed)
    assert len(bucket.files) == 1 and not old & bucket.files and load(mine)["messages"] == changed
    save(mine, [{"role": "user", "content": "short"}])
    assert not bucket.files and load(mine)["messages"] == [{"role": "user", "content": "short"}]


def test_a_missing_object_is_said_and_the_chat_can_be_deleted(fs, mine, bucket):  # noqa: F811
    save(mine, long_chat())
    bucket.files.clear()
    with pytest.raises(session_store.LostBody, match="missing from storage"):
        load(mine)
    assert attachments.delete_chat({}, mine.client, "chat", ME, "c1").chat


def test_a_body_is_tied_to_its_owner_chat_and_place(fs, mine, bucket):  # noqa: F811
    save(mine, long_chat(300_000))
    save(mine, long_chat(300_001), "c2")
    enc = fs.docs[UNDER]["000000"]["enc"]
    other = fs.docs[f"{CHATS}/c2/messages"]["000000"]["enc"]
    mine_data = bucket.data[enc["path"]]
    bucket.data[enc["path"]] = bucket.data[other["path"]]           # another chat's
    with pytest.raises(vault.Unreadable):
        load(mine)
    bucket.data[enc["path"]] = mine_data
    for path in (other["path"], f"attachments/{'0' * 64}/c1/messages/000000-x.enc"):
        fs.docs[UNDER]["000000"]["enc"] = {**enc, "path": path}
        asked = len(bucket.read)
        with pytest.raises(vault.Unreadable):
            load(mine)
        assert len(bucket.read) == asked                            # not even read


def test_without_a_bucket_what_fits_is_saved_and_the_rest_says_why(fs, mine, monkeypatch):  # noqa: F811
    monkeypatch.setattr(attachments, "bucket_for", lambda cfg: (None, ""))
    chat = long_chat(500_000)
    save(mine, chat)
    assert load(mine)["messages"] == chat
    with pytest.raises(RuntimeError, match="too long to save without an attachments bucket"):
        save(mine, long_chat(), "c2")
    monkeypatch.setattr(attachments, "bucket_for", lambda cfg: (None, "no access"))
    with pytest.raises(RuntimeError, match="could not be stored: no access"):
        save(mine, chat, "c3")
    assert "c2" not in fs.docs[CHATS] and "c3" not in fs.docs[CHATS]


def test_a_chat_from_before_still_opens(fs, mine, bucket):  # noqa: F811
    """Long messages that are in their document stay there."""
    chat = long_chat(600_000)
    fs.seed_chat("chat", "c1", ME, "t", chat, "2026-12-01T00:00:00+00:00", mine.dek)
    assert load(mine)["messages"] == chat
    chat.append({"role": "user", "content": "more"})
    save(mine, chat)
    assert load(mine)["messages"] == chat and not bucket.files


def test_deleting_and_exporting_take_the_long_messages(fs, mine, bucket):  # noqa: F811
    theirs = f"attachments/{'0' * 64}/x/messages/000000-a.enc"
    bucket.put(theirs, b"theirs")
    r = attachments.persistable([file_of(500_000)])
    chat = [*long_chat(), {"role": "user", "content": "?", "attachments": r}]
    save(mine, chat)
    save(mine, chat, "c2")
    save(mine, chat, "c3")
    made = export_chats.build({}, mine.client, ME)
    z = zipfile.ZipFile(io.BytesIO(made.parts[0].data))
    whole = [json.loads(z.read(n)) for n in z.namelist() if n.endswith("chat.json")]
    assert [w["messages"] for w in whole] == [chat] * 3
    assert made.problems == [] and made.files == 0
    assert not [n for n in z.namelist() if "/attachments/" in n]
    gone = attachments.delete_chat({}, mine.client, "chat", ME, "c1")
    assert (gone.chat, gone.files, gone.errors) == (True, 0, [])
    assert not [f for f in bucket.files if "/c1/" in f] and len(bucket.files) == 5
    # "Delete all" and "I lost my key" (unlock.wipe) both end here
    ok, said = attachments.delete_all_chats({}, mine.client, ME)
    assert ok and said == "Deleted 2 chats and 0 attached files." and bucket.files == {theirs}


# --- on the page, through a mock gateway -----------------------------------------------------

class Gateway(BaseHTTPRequestHandler):
    """One machine with one model, and the admin API's usage answer. It counts tokens as
    the owner saw them counted: world.per_token (5.25) characters each. Like rig-gateway
    v1.0.1 it passes an engine's refusal on under a 200, and has no route to count, unless
    world.counts says so."""
    protocol_version = "HTTP/1.1"
    world = None

    def log_message(self, *a):
        pass

    def _send(self, raw, kind="application/json", status=200):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("X-Rig-Machine", "CA-1")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        w = self.world
        if self.path.startswith("/admin/usage"):
            return self._send(json.dumps({"keys": [], "subjects": [
                {"subject": ME, "remaining_today": w.left, "days": []}]}).encode())
        model = {"id": "CA-1/qwen4", "engine": "strata", "label": "Qwen4 (mock)", "vision": True,
                 "state": w.state, "restricted": False, "family": None}
        if w.window:
            model["context"] = w.window
        self._send(json.dumps({"families": [], "machines": [
            {"name": "CA-1", "display_name": "CA-1", "reachable": True, "has_rig_switch": True,
             "auto_switch": True, "hold_until": None, "families": [], "family_vision": {},
             "models": [model]}]}).encode())

    def do_POST(self):
        raw, w = self.rfile.read(int(self.headers["Content-Length"])), self.world
        if self.path == "/v1/tokenize":
            w.counted.append(len(json.loads(raw)["content"]))
            if not w.counts:
                return self._send(b'{"error": {"message": "no route /v1/tokenize"}}', status=404)
            return self._send(json.dumps({"count": int(w.counted[-1] / w.per_token)}).encode())
        w.asked.append(json.loads(raw))
        tokens = int(len(raw) / w.per_token)
        if w.context and tokens > w.context or w.refuses:
            return self._send(json.dumps({"error": {
                "type": "invalid_request_error", "message": "request exceeds the context window: "
                f"prompt ({tokens} tokens) leaves no room to answer in the context ({w.context}); "
                "requests are never truncated"}}).encode(), status=w.refusal_status)
        chunks = [{"choices": [{"index": 0, "delta": {"content": "Mocked."}, "finish_reason": None}]},
                  {"choices": [], "usage": {"prompt_tokens": tokens,
                                            "completion_tokens": 2}}]
        self._send(b"".join(b"data: %s\n\n" % json.dumps(
            {"id": "c", "object": "chat.completion.chunk", "created": 1, "model": "m", **c}).encode()
            for c in chunks) + b"data: [DONE]\n\n", "text/event-stream")


@pytest.fixture
def page(open_fs, bucket, no_live_rigs, monkeypatch):  # noqa: F811
    world = SimpleNamespace(window=MILLION, left=None, state="active", asked=[], fs=open_fs,
                            bucket=bucket, per_token=5.25, context=None, refuses=False,
                            refusal_status=200, counts=False, counted=[])
    monkeypatch.setattr(rig_gateway, "_no_count_until", 0.0)
    monkeypatch.setattr(Gateway, "world", world)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    for name, value in {"AIUI_GATEWAY_URL": url, "AIUI_GATEWAY_KEY": "not-a-real-key",
                        "AIUI_GATEWAY_ADMIN_URL": url, "AIUI_GATEWAY_ADMIN_TOKEN": "not-a-real-token",
                        "STREAMLIT_SERVER_ADDRESS": "127.0.0.1"}.items():
        monkeypatch.setenv(name, value)
    for name in ("K_SERVICE", "K_REVISION", "AIUI_OWNERS", "AIUI_GATEWAY_OWNER_KEY",
                 "LLM_BACKENDS", "RIG_SWITCHES"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(gateway_admin, "_no_answer_until", 0.0)
    rig_gateway.invalidate(force=True)

    def opened():
        rig_gateway.invalidate(force=True)
        world.at = AppTest.from_file(CHAT, default_timeout=60).run()
        assert not world.at.exception, [e.value for e in world.at.exception]
        return world.at
    world.opened = opened
    yield world
    srv.shutdown()
    srv.server_close()
    rig_gateway.invalidate(force=True)


def send(page, text, *files):
    box = page.at.chat_input[0]
    for name, data in files:
        box.upload(name, data, "text/plain")
    box.set_value(text)
    page.at.run()
    assert not page.at.exception, [e.value for e in page.at.exception]


def last_user(page):
    return [m for m in page.asked[-1]["messages"] if m["role"] == "user"][-1]["content"][0]["text"]


def said(page):
    return [w.value for w in page.at.warning], [e.value for e in page.at.error]


def test_page_a_450_kb_attachment_reaches_the_model_whole(page):
    page.opened()
    text = text_of(450_000)
    send(page, "What is in it?", ("longtest.txt", text.encode()))
    assert text in last_user(page) and said(page) == ([], [])
    # saved, reopened by another browser session, asked again: still whole
    (sid, _), = page.fs.docs[CHATS].items()
    assert len([f for f in page.bucket.files if "/messages/" in f]) == 1
    page.opened()
    page.at.session_state["chat_messages"] = []
    next(b for b in page.at.button if b.key == f"chat_open_{sid}").click()
    page.at.run()
    send(page, "And now?")
    first = page.asked[-1]["messages"][1]["content"][0]["text"]
    assert text in first and "is empty" not in first and last_user(page) == "And now?"


def test_page_a_pasted_chat_of_1_8_mb_is_saved_and_reopened(page):
    page.opened()
    text = text_of(1_800_000)
    send(page, text)
    assert last_user(page).strip() == text.strip() and said(page) == ([], [])
    (sid, _), = page.fs.docs[CHATS].items()
    again = page.opened()
    next(b for b in again.button if b.key == f"chat_open_{sid}").click()
    again.run()
    assert again.session_state["chat_messages"][0]["content"] == text.strip()


def test_page_a_file_over_the_limit_shows_the_notice(page):
    page.window = 262_144
    page.opened()
    send(page, "?", ("longtest.txt", text_of(3_900_000).encode()))
    (notice,), errors = said(page)
    assert notice.startswith("longtest.txt: only the first 26% was sent, ")
    assert notice.endswith(" of 3.9 MB (context full)")
    assert errors == [] and "did not fit and are missing" in last_user(page)
    page.at.run()                               # still there on the next run
    assert said(page)[0] == [notice]


def test_page_what_cannot_be_sent_is_not_in_the_chat(page):
    page.window = 32_768
    page.opened()
    send(page, "my question", ("longtest.txt", text_of(3_900_000).encode()))
    _, (error,) = said(page)
    assert "less than 5% of it would fit" in error and page.asked == []
    assert page.at.session_state["chat_messages"] == [] and CHATS not in page.fs.docs
    assert "my question" in [c.value for c in page.at.code]
    page.at.run()
    assert said(page) == ([], [])


def test_page_a_message_over_todays_tokens_is_refused_not_cut(page):
    page.left = 50_000
    page.opened()
    send(page, "?", ("longtest.txt", text_of(450_000).encode()))
    _, (error,) = said(page)
    assert "you have 50,000 left today" in error and page.asked == []
    send(page, "a short one")
    assert last_user(page) == "a short one" and said(page) == ([], [])


def test_page_a_model_that_is_not_running_does_not_get_a_part(page, monkeypatch):
    monkeypatch.setenv("AIUI_OWNERS", ME)
    monkeypatch.setenv("AIUI_GATEWAY_OWNER_KEY", "not-a-real-owner-key")
    page.state, page.window = "inactive", None
    page.opened()
    send(page, "?", ("longtest.txt", text_of(450_000).encode()))
    _, errors = said(page)
    assert any("Load the model first" in e for e in errors) and page.asked == []


def test_page_a_large_file_is_sent_by_the_table_which_learns_from_the_engine(page):
    """800,000 characters are 229,000 tokens at 3.5, and 152,000 as the mock counts them."""
    page.window = 200_000
    page.opened()
    send(page, "hello")
    assert TABLE not in page.fs.docs                        # says too little to learn from
    send(page, "?", ("big.txt", prose(800_000).encode()))
    assert said(page) == ([], []) and prose(800_000).strip() in last_user(page)
    (model, stored), = page.fs.docs[TABLE].items()
    assert set(stored) == {"model", "ratios"} and set(stored["ratios"]) == {"txt"}
    assert 5.8 < stored["ratios"]["txt"] < 5.9              # from 6.05 towards 5.25
    # nothing of it is with the user, and nothing of the user is with it
    assert "token" not in repr(page.fs.docs["users"])
    assert ME not in repr(stored) and MINE not in repr(stored) and "river" not in repr(stored)


@pytest.mark.parametrize("status", [200, 400])               # 400: once rig-gateway passes that on
def test_page_a_refused_request_is_cut_and_sent_once_more(page, status):
    page.window = page.context = 200_000
    page.per_token, page.refusal_status = 3.0, status        # 6.05 by the table: seems to fit
    page.opened()
    send(page, "?", ("big.txt", prose(800_000).encode()))
    (notice,), errors = said(page)
    assert errors == [] and len(page.asked) == 2
    assert notice.startswith("big.txt: only the first 69% was sent, ") and notice.endswith("(context full)")
    first, second = (len(json.dumps(a)) / 3 for a in page.asked)
    assert first > 200_000 and 0.9 * 191_808 < second <= 191_808
    turns = page.at.session_state["chat_messages"]
    assert [m["role"] for m in turns] == ["user", "assistant"] and turns[1]["content"] == "Mocked."
    assert turns[0]["attachments"][0]["cut"] == budget.FULL
    page.at.run()                                           # and still said on the next run
    assert said(page) == ([notice], [])


def test_page_a_second_refusal_is_the_last(page):
    page.context, page.refuses, page.per_token = 200_000, True, 3.0
    page.window = 200_000
    page.opened()
    send(page, "my question", ("big.txt", prose(800_000).encode()))
    _, (error,) = said(page)
    assert "Not sent: this chat is" in error and "the model can read 200,000" in error
    assert len(page.asked) == 2                             # never a third
    assert page.at.session_state["chat_messages"] == [] and CHATS not in page.fs.docs
    assert "my question" in [c.value for c in page.at.code]


def test_page_a_refused_text_without_a_file_is_not_sent_again(page):
    page.window = page.context = 10_000
    page.opened()
    send(page, prose(200_000))
    _, (error,) = said(page)
    assert "Not sent: this chat is" in error and len(page.asked) == 1
    assert page.at.session_state["chat_messages"] == []


def test_page_another_error_of_the_engine_is_shown_and_not_sent_again(page, monkeypatch):
    page.refuses = True
    monkeypatch.setattr(budget, "too_long", lambda body: None)
    page.opened()
    send(page, "?")
    _, (error,) = said(page)
    assert "Could not generate a response: request exceeds" in error and len(page.asked) == 1


def test_page_the_gateway_counts_a_file_when_it_can(page):
    page.window, page.counts, page.per_token = 200_000, True, 7.0
    page.opened()
    send(page, "?", ("small.json", b'{"a": 1}'))
    assert page.counted == []                               # fits even at a token a byte
    big = "x y " * 200_000                                  # at 3.5: 228,572 tokens, cut
    send(page, "?", ("big.json", big.encode()))
    assert page.counted == [800_000] and said(page) == ([], [])
    assert big in last_user(page)
    page.left = 100_000                                     # over today's: counted, and refused
    send(page, "?", ("big.json", big.encode()))
    assert len(page.counted) == 2 and "you have 100,000 left today" in said(page)[1][0]


def test_page_without_the_route_the_table_decides_and_it_is_not_asked_again(page):
    page.window = 200_000
    page.opened()
    for name, notices in (("big.txt", 0), ("big.json", 1)):     # 6.05 by the table; 3.5
        page.at.session_state["chat_messages"] = []
        send(page, "?", (name, prose(800_000).encode()))
        assert len(said(page)[0]) == notices and said(page)[1] == []
    assert page.counted == [800_000]


def test_page_a_model_that_is_not_running_is_not_asked_to_count(page, monkeypatch):
    monkeypatch.setenv("AIUI_OWNERS", ME)
    monkeypatch.setenv("AIUI_GATEWAY_OWNER_KEY", "not-a-real-owner-key")
    page.state, page.counts, page.window = "inactive", True, 200_000
    page.opened()
    send(page, "?", ("big.txt", prose(800_000).encode()))
    assert page.counted == [] and prose(800_000).strip() in last_user(page)


def test_page_a_refusal_after_a_tool_ran_is_not_sent_again(page, monkeypatch):
    """The tools would run a second time, and some are paid."""
    asked = []

    def run_answer(client, model, messages, **kw):
        asked.append(messages)
        refused = tool_loop.EngineRefused({"message": STRATA})
        refused.tools_ran = 1
        raise refused
        yield
    monkeypatch.setattr(tool_loop, "run_answer", run_answer)
    page.opened()
    send(page, "?", ("big.txt", prose(800_000).encode()))
    _, (error,) = said(page)
    assert "Could not generate a response: request exceeds" in error and len(asked) == 1


def test_a_refusal_says_whether_a_tool_ran():
    class Client:
        """Asks for a tool, then the engine refuses what came of it."""
        def __init__(self):
            self.chat = self.completions = self.with_raw_response = self
            self.replies = [("text/event-stream", None), ("application/json", {"error": {"message": STRATA}})]

        def create(self, **kw):
            kind, body = self.replies.pop(0)
            call = SimpleNamespace(index=0, id="c1", type="function", function=SimpleNamespace(
                name="fetch_url", arguments='{"url": "https://example.invalid"}'))
            delta = SimpleNamespace(content=None, reasoning_content=None, tool_calls=[call])
            return SimpleNamespace(
                headers={"Content-Type": kind}, parse=lambda: iter([SimpleNamespace(
                    usage=None, choices=[SimpleNamespace(delta=delta, finish_reason=None)])]),
                http_response=SimpleNamespace(read=lambda: json.dumps(body).encode()))
    with pytest.raises(tool_loop.EngineRefused) as refused:
        list(tool_loop.run_answer(Client(), "m", [{"role": "user", "content": "?"}],
                                  toolset=SimpleNamespace(schemas=lambda: []),
                                  execute_fn=lambda name, args: ("a page", {
                                      "kind": "fetch", "label": "a page", "ok": True})))
    assert refused.value.tools_ran == 1 and budget.too_long(refused.value.body).counted == 1100022
