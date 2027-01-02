"""The Chat tool loop for gateway mode: ask, run tools, ask again, answer.

`run_answer()` is a generator over one user turn. It streams the model's
reply exactly as the page does (content and reasoning deltas, in order), and
when a round comes back with `tool_calls` it assembles them from the stream
(they arrive split across chunks: id in one, name in another, arguments
trickling in), runs each call through the toolset, appends the assistant
message and the `role: "tool"` results to the conversation, and asks again —
with the tools, until the round limit.

The round after the limit keeps the tool list but asks for `tool_choice:
"none"` and adds one instruction — "Answer now from the results above; do
not call tools" — so the model must answer. An engine that ignores that and
still returns tool calls does not wedge the turn: the calls are dropped, the
done event says `tool_choice_ignored`, and whatever text came with them is
what the user sees (markup stripped — below).

Rounds: at most `max_rounds` (8) tool rounds per answer. The page consumes
the events and renders the steps collapsed under the answer; nothing here
touches Streamlit and nothing is logged — a step carries only its label
("Searched: …", "Listings: <site>", "Image: …", "Read: <domain>"), never the
results.

Never shown: tool-call markup. Some engines print the call as text instead of a `tool_calls` delta: Strata's form is a <tool_call> tag pair wrapping <function=> and <parameter=> tags (seen live Dec 21, the whole call printed inside the answer), and some models wrap a JSON
payload the same way. A model that ends the turn that way must not leave
the user staring at it. `MarkupStripper` holds every content delta back
until it is sure it is not markup, strips the blocks whole, and when that
leaves nothing to show the answer becomes `LIMIT_MESSAGE` and the steps
below it say what was tried.

A model that never returns tool_calls is answered normally; the done event
says so (`no_tool_support`) and the page shows the note once per session.

What is offered and what runs come from the `toolset` (an `mcp_tools.Toolset`,
one per session): its `schemas()` are the tools sent with the request and its
`run()` executes a call. `system_prompt()` is the matching half — with tools
on, the model is told today's date, that a tool result beats its memory, and
how many pages it may read ("stop searching once you can answer") — engines that read every tool in the list as an errand do wander
past the point of answering.
"""

from __future__ import annotations

import json
import re
import time

import mcp_tools
import shopping
import times
import web_search

MAX_TOOL_ROUNDS = 8             # not counting those that only read pages: ReadBudget ends them

# Pages one answer may read. Each can be 12,000 characters, so a model with a large
# window gets more; 256,000 and not 262,144, as a "256K" model may declare either.
READS, READS_LARGE, LARGE_CONTEXT = 6, 12, 256_000
FAILURES = 4                    # pages that could not be read, per answer
FAILURES_PER_HOST = 2
# Calls per answer of the searches that are paid for: (how many, the step's label, the
# words for the limit).
PAID = {shopping.NAME: (2, "Shopping", "shopping limit reached"),
        web_search.NAME: (3, "Web search", "web search limit reached")}


def read_limit(context: int | None) -> int:
    """How many pages an answer may read, by the model's window; the lower number when
    nothing says how large that is."""
    return READS_LARGE if (context or 0) >= LARGE_CONTEXT else READS


class ReadBudget:
    """What is left of one answer's page reads. Only a page that was read counts as a
    read; one that could not be counts as a failure, of the answer and of its host."""

    def __init__(self, reads: int):
        self.limit = self.reads = reads
        self.failures = FAILURES
        self.failed: dict[str, int] = {}

    def refusal(self, host: str) -> tuple[str, str] | None:
        """(what the model is told, the words for the step's line) when this page is
        not to be tried, else None."""
        if self.reads <= 0:
            return (f"Not read: {self.limit} pages is the most for one answer. Answer from "
                    "what you have.", "read limit reached")
        if self.failures <= 0:
            return (f"Not read: {FAILURES} pages could not be read, the most for one answer. "
                    "Answer from what you have.", "failure limit reached")
        if host and self.failed.get(host, 0) >= FAILURES_PER_HOST:
            return (f"Not tried: {host} has failed {FAILURES_PER_HOST} times in this answer. "
                    "Use another site.", f"{FAILURES_PER_HOST} failures on this host")
        return None

    def count(self, host: str, ok: bool) -> None:
        if ok:
            self.reads -= 1
        else:
            self.failures -= 1
            self.failed[host] = self.failed.get(host, 0) + 1

    def left(self) -> str:
        return f"reads left: {self.reads} (failures left: {self.failures})"


# Said with the tools: a model that does not know the date guesses, and one
# that does not trust a fresh result answers from memory instead.
TOOLS_PROMPT = ("The tools return live data from the internet and the rig. "
                "Trust a successful tool result over anything you remember "
                "from training. "
                "You may read up to {reads} pages per answer; a page that cannot "
                "be read does not count, but after {failures} of those, or "
                "{per_host} on one site, no more are tried. Each read says what "
                "is left. Stop searching once you can answer. "
                "Sources: a page you opened with fetch_url comes back under a "
                "number, such as [1]. Cite only those pages, by that number, "
                "right after what they support. Do not cite, link or name as a "
                "source a page you did not open for this answer. One exception: "
                "you may link a URL from search results or listings if you say "
                "beside it that it comes from search results and was not opened. "
                "If you opened no page, say that the answer rests on search "
                "results only.")

# Goes with a result that names pages: what a snippet says is not a page read.
FOUND_NOTE = "(Search results: none of these pages has been opened.)"

# The last message of the round after the tool-round limit: the tool list is
# still sent (an engine that printed its own prompt needs it to parse), tool
# choice is "none", and this says so plainly.
FINAL_INSTRUCTION = "Answer now from the results above; do not call tools."

# What the user sees when the final round produced nothing but markup.
LIMIT_MESSAGE = "I couldn't finish within the lookup limit"


# --- tool-call markup, never shown ------------------------------------------------

# What a call looks like when an engine prints it as text: Strata wraps
# function=/parameter= tags in a tool_call pair; some models wrap a JSON
# payload in the same tags. From an opening tag to its closing one — or to
# the end of the text, for the calls that never close — is markup.
_MARKUP_RE = re.compile(
    r"<tool_call\b.*?(?:</tool_call\s*>|\Z)"
    r"|<function\s*=[^<>]*>.*?(?:</function\s*>|\Z)",
    re.S)

# The two openers, and what closes each.
_OPENERS = (("<tool_call", re.compile(r"</tool_call\s*>")),
            ("<function=", re.compile(r"</function\s*>")))


def _held_back(text: str) -> int:
    """How many trailing characters of `text` might be the start of markup:
    the longest tail that is a prefix of either opener. Held back until the
    next delta says what it is."""
    n = len(text)
    for k in range(min(n, 16), 0, -1):
        tail = text[n - k:]
        if any(tag.startswith(tail) for tag, _ in _OPENERS):
            return k
    return 0


def strip_tool_markup(text: str) -> str:
    """`text` with every tool-call block taken out, in one pass. The leading
    and trailing whitespace a stripped block leaves behind goes with it,
    unless it is all there was."""
    out = _MARKUP_RE.sub("", text or "")
    return out.strip() if out.strip() else out


class MarkupStripper:
    """The streaming half: feed it content deltas, get back the text that is
    safe to show. Two things it must not do — show a call, or show the pieces
    of one that arrive in later chunks. So a tail that could still become an
    opener is held back, and once an opener has been seen everything up to
    its closing tag is dropped, closing tag or not (an unclosed call's rest
    is its arguments)."""

    def __init__(self):
        self._buf = ""
        self._in_block = None          # (opener, closer) while inside one
        self.saw_markup = False

    def feed(self, delta: str) -> str:
        """One content delta -> the text to show now (possibly "")."""
        self._buf += delta or ""
        out = ""
        while self._buf:
            if self._in_block is not None:
                closer = self._in_block[1]
                m = closer.search(self._buf)
                if m:
                    self._buf = self._buf[m.end():]
                    self._in_block = None
                else:
                    self._buf = ""     # the rest of the call: dropped
                    break
                continue
            opener = None
            for tag, _ in _OPENERS:
                at = self._buf.find(tag)
                if at >= 0 and (opener is None or at < opener[0]):
                    opener = (at, tag)
            if opener is None:
                keep = _held_back(self._buf)
                cut = len(self._buf) - keep
                out += self._buf[:cut]
                self._buf = self._buf[cut:]
                break
            at, tag = opener
            out += self._buf[:at]
            self._buf = self._buf[at:]
            self._in_block = next((t, b) for t, b in _OPENERS if t == tag)
            self.saw_markup = True
        return out

    def flush(self) -> str:
        """The end of the round. Inside a call, the rest was its arguments —
        dropped. A held-back tail that never grew into one is ordinary text."""
        rest, self._buf, self._in_block = self._buf, "", None
        return rest


def system_prompt(base: str, tools_on: bool, today=None, context: int | None = None,
                  shops: bool = False) -> str:
    """The system message. With tools on it carries today's date, in the user's
    time zone, and the line that a tool result beats training knowledge."""
    if not tools_on:
        return base
    day = (today or times.today()).isoformat()
    return f"{base}\n\nToday's date is {day}. " + TOOLS_PROMPT.format(
        reads=read_limit(context), failures=FAILURES, per_host=FAILURES_PER_HOST) + (
        f" {shopping.FIRST}" if shops else "")


def _sourced(result: str, step: dict, steps: list) -> str:
    """A tool result as the model gets it: a page it opened under the [n] of its
    chip, and results that only name pages said to be that."""
    if step.get("found"):
        return f"{FOUND_NOTE}\n{result}"
    read = mcp_tools.sources([step])[0]
    if not read:
        return result
    n = mcp_tools.sources(steps)[0].index(read[0]) + 1
    return f"[{n}] {read[0]}\n{result}"


def assemble_tool_calls(deltas) -> dict:
    """Streamed tool_call deltas -> [{"id","name","arguments"}], in index
    order. Each delta carries a slice: the id and name once, the arguments
    piece by piece; `index` says which call a piece belongs to."""
    slots: dict[int, dict] = {}
    for tc in deltas or []:
        index = getattr(tc, "index", None)
        if index is None:
            index = 0 if not slots else max(slots) + 1
        slot = slots.setdefault(int(index), {"id": "", "name": "", "arguments": ""})
        if getattr(tc, "id", None):
            slot["id"] = tc.id
        fn = getattr(tc, "function", None)
        if fn is not None:
            if getattr(fn, "name", None):
                slot["name"] = fn.name
            if getattr(fn, "arguments", None):
                slot["arguments"] += fn.arguments
    return [slots[k] for k in sorted(slots)]


def usage_tokens(usage):
    """The completion count of a stream's usage chunk, or None.

    Reasoning tokens are in it on the engines that count them (the spec counts
    thinking as output); whatever the engine reports is what is reported.
    """
    if usage is None:
        return None
    if isinstance(usage, dict):
        n = usage.get("completion_tokens")
    else:
        n = getattr(usage, "completion_tokens", None)
    return n if isinstance(n, int) and n > 0 else None


def usage_counts(usage):
    """{"prompt_tokens": p, "completion_tokens": c} from a stream's usage
    chunk — the object or a dict, either way — the tokens the engine says the
    request spent. The page's context meter reads it: prompt + completion is
    how full the window is after the turn. None when there is no usage chunk
    to count (the engine's stream carried no usage tail)."""
    if usage is None:
        return None

    def count(field):
        value = usage.get(field) if isinstance(usage, dict) \
            else getattr(usage, field, None)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return 0
        return max(int(value), 0)

    return {"prompt_tokens": count("prompt_tokens"),
            "completion_tokens": count("completion_tokens")}


def speed_summary(round_stats, first_word, t0, now, requests):
    """What the page shows under the answer, from the rounds just consumed.

    The rate is the **final round's**: its output tokens over the span from
    its first to its last token — not the whole turn, or a tool round would
    charge the reader's wait to the model. The tokens are the engine's usage
    when the stream carried it (`approx` False) and the number of deltas
    otherwise (`approx` True, shown with a ≈): a chunk is usually one token on
    llama.cpp and a few on the bigger servers, so a count is an estimate.
    `first_word_s` is the turn's own wait — from the request going out to the
    first token the reader sees (thinking counts) — and `total_s` the whole
    answer, tool rounds included.
    """
    if not round_stats:
        return None
    r = round_stats[-1]
    if r["first"] is None:
        return None
    span = max(0.0, (r["last"] or r["first"]) - r["first"])
    tokens, approx = usage_tokens(r["usage"]), False
    if tokens is None:
        tokens, approx = r["counted"], True
    if tokens <= 0:
        return None
    out = {"tokens": tokens, "approx": approx, "requests": requests,
           "total_s": round(max(0.0, now - t0), 3)}
    if first_word is not None:
        out["first_word_s"] = round(max(0.0, first_word - t0), 3)
    if span > 0:
        out["tps"] = tokens / span
    return out


class EngineRefused(Exception):
    """The engine's own error, that came where a stream was asked for. `body` is its error
    object, as openai.APIStatusError has it."""

    def __init__(self, body):
        self.body = body if isinstance(body, dict) else {}
        super().__init__(str(self.body.get("message") or "the engine refused the request"))


def refuse_if_not_a_stream(raw):
    """rig-gateway (v1.0.1) passes an engine's 400 on under a 200, as the JSON it is. The
    OpenAI client finds no event in it, and the page would show an empty answer."""
    try:
        if not str(raw.headers.get("Content-Type") or "").lower().startswith("application/json"):
            return
        body = json.loads(raw.http_response.read())
    except Exception:
        return
    raise EngineRefused(body.get("error") if isinstance(body, dict) else None)


def run_answer(client, model: str, messages: list, temperature: float = 0.3,
               tools_enabled: bool = True, max_rounds: int = MAX_TOOL_ROUNDS,
               toolset=None, execute_fn=None, clock=time.monotonic,
               context: int | None = None):
    """Yield events for one turn:

      {"type": "reasoning", "text": str}   thinking deltas, as they come
      {"type": "content",   "text": str}   answer deltas, as they come
      {"type": "step",      "step": {"kind", "label", "ok", "reason"?}}  a tool ran
      {"type": "busy", "text": str}        a slow tool starts; its step ends it
      {"type": "done", "machine": str, "steps": list, "no_tool_support": bool,
       "rounds": int, "content": str, "tool_choice_ignored": bool,
       "speed": dict | None, "usage": dict | None}   the turn is over —
       "usage" is {"prompt_tokens", "completion_tokens"}: what the engine
       counted for the turn's last request, or None when the stream carried
       no usage tail

    `client` is the OpenAI client pointed at the gateway; `toolset` is what
    is offered and what runs (default: the process-wide one — the page keeps
    one per session); `execute_fn` replaces the toolset in the tests; `clock`
    is the monotonic time source (the tests feed their own); `context` is the
    model's window, which decides how many pages it may read (read_limit).

    Every round asks for the usage tail (`stream_options.include_usage`) — the
    gateway passes the payload through and forwards the engine's last chunk —
    and times the deltas it consumes, so `done["speed"]` says how fast this
    answer came without a second request or any logging of its content.
    """
    toolset = toolset if toolset is not None else mcp_tools.default_toolset()
    execute_fn = execute_fn or toolset.run
    conversation = list(messages)
    machine = ""
    steps: list[dict] = []
    rounds = 0                      # tool rounds actually run
    reading = 0                     # those of them that only read pages
    budget = ReadBudget(read_limit(context))
    paid = dict.fromkeys(PAID, 0)   # calls of each run, whatever they gave
    ever_tool_called = False
    final_content = ""
    # Read once, not per round: the list of tools does not change mid-answer.
    tools = toolset.schemas() if tools_enabled else []
    t0 = clock()                    # the request goes out from here
    first_word = None               # first token the reader sees, any round
    round_stats: list[dict] = []    # one entry per stream consumed
    requests = 0
    stripper = MarkupStripper()     # no tool-call markup ever reaches the screen
    tool_choice_ignored = False

    while True:
        # The cap: at most `max_rounds` tool rounds besides those that only
        # read pages, which the budget ends. The request after the
        # last one still carries the tool list — an engine that reads every
        # tool in the list as an errand — but asks for none of them to be
        # used, and says so in the conversation itself.
        at_cap = bool(tools_enabled) and rounds - reading >= max_rounds
        kwargs = {"model": model, "messages": conversation, "stream": True,
                  "temperature": temperature,
                  # the engine's token count rides the stream's last chunk
                  "stream_options": {"include_usage": True}}
        if tools_enabled:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "none" if at_cap else "auto"
        if at_cap:
            # The request carries this very list object: append the
            # instruction to it, never rebind — kwargs holds the old one.
            conversation.append({"role": "user", "content": FINAL_INSTRUCTION})
        # The gateway names the answering machine in X-Rig-Machine on every
        # reply; the last round that said it is the one that counts.
        try:
            raw = client.chat.completions.with_raw_response.create(**kwargs)
            refuse_if_not_a_stream(raw)
        except Exception as e:
            e.tools_ran = len(steps)    # sending it all again would run them again
            raise
        requests += 1
        try:
            said = str(raw.headers.get("X-Rig-Machine") or "")
            if said:
                machine = said
        except Exception:
            pass
        stream = raw.parse()

        content, reasoning = "", ""
        tool_deltas = []
        r_first = r_last = None     # this round's first and last token
        counted = 0                 # deltas seen (the fallback token count)
        usage = None                # the stream's usage chunk, if it sent one
        while True:
            chunk = next(stream, None)
            if chunk is None:
                break
            if getattr(chunk, "usage", None) is not None:
                # the include_usage tail: no choices, only the numbers
                usage = chunk.usage
                continue
            if not getattr(chunk, "choices", None):
                continue
            now = clock()
            delta = chunk.choices[0].delta
            thought = getattr(delta, "reasoning_content", None) or ""
            if thought:
                reasoning += thought
                counted += 1
                if r_first is None:
                    r_first = now
                r_last = now
                if first_word is None:
                    first_word = now
                yield {"type": "reasoning", "text": thought}
            piece = getattr(delta, "content", None) or ""
            if piece:
                counted += 1
                if r_first is None:
                    r_first = now
                r_last = now
                if first_word is None:
                    first_word = now
                # Timing counts every token; only the text that is not
                # tool-call markup reaches the screen.
                shown = stripper.feed(piece)
                if shown:
                    content += shown
                    yield {"type": "content", "text": shown}
            tcs = getattr(delta, "tool_calls", None)
            if tcs:
                tool_deltas.extend(tcs)

        # The end of the round: whatever the stripper held back is text.
        tail = stripper.flush()
        if tail:
            content += tail
            yield {"type": "content", "text": tail}

        round_stats.append({"first": r_first, "last": r_last,
                            "counted": counted, "usage": usage})
        calls = assemble_tool_calls(tool_deltas)
        if not calls or at_cap:
            # Answered — or the cap is reached and the model still asked for
            # a tool: that call is neither run nor appended (a tool_calls
            # message without its answers would poison the conversation),
            # and the turn ends with the content streamed so far. An engine
            # that answers a tool_choice of "none" with a call said it
            # ignored it: the page reports that to an admin, once.
            if calls and at_cap:
                tool_choice_ignored = True
            final_content = content
            if stripper.saw_markup and not final_content.strip():
                # The whole answer was tool-call markup: the screen gets the
                # plain line, and the steps below it say what was tried.
                final_content = LIMIT_MESSAGE
                yield {"type": "content", "text": LIMIT_MESSAGE}
            # The last round that reported a usage tail: the tokens the
            # engine says this turn's final request spent (None when no round
            # sent one — the page's context meter then stays quiet).
            last_usage = next((r["usage"] for r in reversed(round_stats)
                               if r.get("usage") is not None), None)
            yield {"type": "done", "machine": machine, "steps": steps,
                   "no_tool_support": bool(tools_enabled) and not ever_tool_called,
                   "rounds": rounds, "content": final_content,
                   "tool_choice_ignored": tool_choice_ignored,
                   "speed": speed_summary(round_stats, first_word, t0,
                                          clock(), requests),
                   "usage": usage_counts(last_usage)}
            return

        ever_tool_called = True
        # Every call gets its id once, here: the assistant message and the
        # tool answers below must carry the same one.
        call_ids = [c["id"] or f"call_{rounds}_{i}" for i, c in enumerate(calls)]
        conversation.append({
            "role": "assistant",
            "content": content or None,
            "tool_calls": [{"id": cid, "type": "function",
                            "function": {"name": c["name"], "arguments": c["arguments"]}}
                           for cid, c in zip(call_ids, calls)],
        })
        rounds += 1
        only_reads = True
        for cid, c in zip(call_ids, calls):
            busy = getattr(toolset, "busy_label", lambda name: None)(c["name"])
            if busy:
                yield {"type": "busy", "text": busy}
            page = c["name"] == "fetch_url"
            host = mcp_tools.fetch_host(c["arguments"]) if page else ""
            refused = budget.refusal(host) if page else None
            if refused:
                result = refused[0]
                step = {"kind": "fetch", "label": f"Read: {host or 'a page'}", "ok": False,
                        "reason": refused[1]}
            elif c["name"] in PAID and paid[c["name"]] >= PAID[c["name"]][0]:
                _, label, why = PAID[c["name"]]
                result = f"{why}, answer with what you have"
                step = {"kind": "search", "label": label, "ok": False, "reason": why}
            else:
                if c["name"] in PAID:
                    paid[c["name"]] += 1
                result, step = execute_fn(c["name"], c["arguments"])
                if page:
                    budget.count(host, step.get("ok", True))
            only_reads = only_reads and page and not refused
            steps.append(step)
            yield {"type": "step", "step": step}
            conversation.append({"role": "tool", "tool_call_id": cid,
                                 "content": _sourced(result, step, steps)
                                 + (f"\n\n{budget.left()}" if page else "")})
        reading += only_reads