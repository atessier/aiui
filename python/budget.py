"""What fits in one request: files whole while there is room, cut only with a notice,
and nothing sent that the model or the person's daily tokens cannot take.

Room for new files = the model's window − reserved() for the answer − what the request holds
without them (system prompt, tools, history, the question). A large file is counted by the
model's engine where the gateway has the route for it (rig_gateway.count_tokens). Else text
is estimated (Rates), in UTF-8 bytes, as a character of Chinese or an emoji is about a
token of its own. For the history the engine's own count, kept with its last answer, is
used where it holds. If the engine refuses the request all the same, it says how long it
was: refit() cuts by that, and the page sends it once more.

A file that is cut has `sent` in its record, how many characters of its text go to the
model, now and at every later turn, and `cut`, why. attachments.py applies and shows both.
Nothing here draws a page.
"""
from __future__ import annotations

import math
import re
from typing import NamedTuple

import times

CHARS_PER_TOKEN = 3.5           # for a model that has not counted anything yet
MARGIN = 1.05                   # on what is estimated from its counts
PLAUSIBLE = (0.5, 8)            # characters a token; outside it a count is not believed
LEAST = 2000                    # tokens: a smaller request says more of the chat template
NEAR = 0.05                     # how much of a part may go to end it at a paragraph or line
RESERVED_OUTPUT = 8192          # or a quarter of a small window
IMAGE_TOKENS = 2000             # at most, for one image of attachments.MAX_IMAGE_EDGE
FILE_TOKENS = 150               # the tags around a file, and the note that it was cut
MIN_SHARE = 0.05                # less of a file than this is not sent at all
# The window assumed when nothing declares one: about what every file had before.
UNKNOWN_WINDOW = 32_768

FULL, UNKNOWN = "context full", "the model's context size is not known"


def reserved(window) -> int:
    return min(RESERVED_OUTPUT, window // 4)


def _bytes(text) -> bytes:
    return str(text or "").encode("utf-8", "surrogatepass")


def size(text) -> int:
    return len(_bytes(text))


class Rates:
    """How much text a token is for one model: {kind: bytes a token}, the kind a file's
    extension or "" for what is typed (token_table.py). A kind that is not there is
    counted at CHARS_PER_TOKEN.

    Digits are apart, a token each, as Qwen's tokenizer has it: a CSV of numbers has 1
    byte a token where prose has 6, and one ratio of the whole would be wrong for every
    text with another share of digits than the last.

    `factor` corrects the estimate for one file whose real count is known (counted()), and
    `spread` is kept free when only a part of it goes, which was not counted by itself."""

    def __init__(self, ratios=None, factor=1.0, spread=1.0):
        self.ratios = {k: v for k, v in (ratios or {}).items() if type(v) in (int, float)
                       and PLAUSIBLE[0] <= v <= PLAUSIBLE[1]}
        self.factor, self.spread = factor, spread

    def _of(self, data, kind) -> int:
        ratio = self.ratios.get(kind)
        if ratio is None:
            return math.ceil(len(data) / CHARS_PER_TOKEN * self.factor)
        plain = len(data.translate(None, b"0123456789"))
        return math.ceil((len(data) - plain + plain / ratio) * MARGIN * self.factor)

    def tokens(self, text, kind="") -> int:
        return self._of(_bytes(text), kind)

    def part(self, text, room, kind="") -> int:
        """How many characters of `text` take at most `room` tokens."""
        data = _bytes(text)
        low, high = 0, len(data)
        while low < high:
            middle = (low + high + 1) // 2
            fits = self._of(data[:middle], kind) * self.spread <= room
            low, high = (middle, high) if fits else (low, middle - 1)
        return prefix(text, low)

    def counted(self, text, count, kind=""):
        """The Rates for a file that the engine counted: exactly `count` when whole."""
        return Rates(self.ratios, count / max(1, self.tokens(text, kind)), MARGIN)


def sample(parts, counted):
    """(kind, bytes a token) from the engine's count of a request that held these (kind,
    text); the kind is None for the system prompt and the tools. It is of the kind with
    the most text. None when it says nothing: the request was small or mostly those two,
    or the count cannot be of this text, as when an engine cut the prompt."""
    sizes, digits = {None: 0}, 0
    for kind, text in parts:
        data = _bytes(text)
        plain = len(data.translate(None, b"0123456789"))
        sizes[kind] = sizes.get(kind, 0) + plain
        digits += len(data) - plain
    plain, rest = sum(sizes.values()), (counted or 0) - digits
    fixed = sizes.pop(None)
    if (counted or 0) < LEAST or plain < 2 * fixed or rest <= 0 or not (
            PLAUSIBLE[0] <= plain / rest <= PLAUSIBLE[1]):
        return None
    return max(sizes, key=sizes.get), plain / rest


UNSEEN = Rates()


def text_parts(messages):
    """[(kind, text)] of what these messages send, for sample()."""
    return [part for m in messages for part in
            [("", m.get("content")), *((r.get("ext") or "", sent_text(r))
                                       for r in m.get("attachments") or [] if r.get("text"))]]


def at_a_boundary(text, end) -> int:
    """`end`, or a little before it: where the last paragraph ended, else the last line,
    else the last word; `end` itself in a text without any of them nearby."""
    if end >= len(text):
        return end
    start = end - int(end * NEAR)
    # one more, so that a break that begins right at the end counts
    for between in (r"\n[ \t\r]*\n", r"\n", r"\s"):
        last = None
        for last in re.finditer(between, text[start:end + 1]):
            pass
        if last:
            return min(end, start + last.end())
    return end


def prefix(text, limit) -> int:
    """How many characters of `text` are its first `limit` bytes, whole ones only."""
    data = text.encode("utf-8", "surrogatepass")
    if limit >= len(data):
        return len(text)
    limit = max(0, limit)
    while limit and data[limit] & 0xC0 == 0x80:
        limit -= 1
    return len(data[:limit].decode("utf-8", "surrogatepass"))


def human(n) -> str:
    return f"{n / 1e6:.1f} MB" if n >= 1e6 else f"{max(1, n // 1024)} KB"


def sent_text(record) -> str:
    """What the model gets of a file's text."""
    text = record.get("text") or ""
    return text if record.get("sent") is None else text[:record["sent"]]


def of_messages(messages, images=0, rates=UNSEEN) -> int:
    """The tokens of these messages with their files; `images` is how many images go."""
    total, seen = 0, 0
    for m in messages:
        total += rates.tokens(m.get("content"))
        for r in m.get("attachments") or []:
            seen += r.get("kind") == "image"
            if r.get("text"):
                total += rates.tokens(sent_text(r), r.get("ext") or "") + FILE_TOKENS
    return total + min(seen, images) * IMAGE_TOKENS


def of_history(messages, fixed, images=0, counted=True, rates=UNSEEN) -> int:
    """The tokens a request holds before the new question: `fixed` (the system prompt and
    the tools) and `messages`. The engine's count for the last answer covers all of that,
    unless the answer used tools, whose results are not sent again. `counted` is False
    when what was sent then is not what would be sent now (a compacted chat)."""
    if counted:
        for n in range(len(messages) - 1, -1, -1):
            m = messages[n]
            if m.get("role") != "assistant":
                continue
            usage = m.get("usage") or {}
            used = (usage.get("prompt_tokens") or 0) + (usage.get("completion_tokens") or 0)
            if usage.get("prompt_tokens") and not m.get("steps"):
                return used + of_messages(messages[n + 1:], images, rates)
            break
    return fixed + of_messages(messages, images, rates)


def fit(records, taken, window, starting=False, rates=UNSEEN, exact=None):
    """(problem, tokens of the whole request). Decides how much of each new file goes:
    the small ones first, so that only the largest are cut. `taken` is what the request
    holds without them; `window` None when nothing declares it, `starting` when that is
    because the model is not running. `exact` has the Rates of the files that were counted, by
    id(record). With a problem, a sentence, nothing is to be sent."""
    files = sorted((r for r in records if r.get("text")), key=lambda r: size(r["text"]))
    limit = window or UNKNOWN_WINDOW
    room = limit - reserved(limit) - taken
    for r in files:
        r.pop("sent", None)
        r.pop("cut", None)
        whole = size(r["text"])
        kind = r.get("ext") or ""
        own = (exact or {}).get(id(r), rates)
        need = own.tokens(r["text"], kind) + FILE_TOKENS
        if need > room:
            if starting and not window:
                return (f"{r['name']} was not sent: the model is not running, so how much it "
                        "can read is not known yet. Load the model first, then send again."), 0
            part = at_a_boundary(r["text"], own.part(r["text"], room - FILE_TOKENS, kind))
            if part < MIN_SHARE * len(r["text"]):
                return _no_room(r["name"], whole, taken, window), 0
            r["sent"], r["cut"] = part, FULL if window else UNKNOWN
            need = room
        room -= need
        taken += need
    return None, taken


class TooLong(NamedTuple):
    """An engine's refusal of a request that is longer than its context."""
    counted: int | None         # the tokens it counted in the request
    context: int | None         # what it can take
    room: int | None            # what it wants free for the answer


def _number(pattern, text):
    found = re.search(pattern, text)
    return int(next(g for g in found.groups() if g)) if found else None


def too_long(body):
    """TooLong for an engine's error object, or None when it is about something else.
    Strata: "request exceeds the context window: prompt (N tokens) leaves no room to answer
    in the context (C)"; llama.cpp gives the numbers in fields of their own."""
    body = body if isinstance(body, dict) else {}
    said = str(body.get("message") or "")
    if not re.search(r"exceeds the (available )?context|prompt is too long|maximum context length",
                     said) and body.get("type") != "exceed_context_size_error":
        return None
    fields = [body.get(k) if type(body.get(k)) is int else None for k in ("n_prompt_tokens", "n_ctx")]
    return TooLong(
        fields[0] or _number(r"prompt \((\d+) tokens\)|too long: (\d+) tokens|resulted in (\d+) tokens",
                             said),
        fields[1] or _number(r"context \((\d+)\)|(\d+)-token context|context length is (\d+)", said),
        _number(r"fewer than the (\d+) an answer needs", said))


def refit(records, taken, refused, window, rates=UNSEEN):
    """After a refusal: cut the new files by what the request was over, and 5% of that.
    Returns whether less goes than before; if not, sending again is of no use. `taken`
    is as in fit()."""
    files = [r for r in records if r.get("text")]
    if not files:
        return False
    before = sum(size(sent_text(r)) for r in files)
    thought = sum(rates.tokens(sent_text(r), r.get("ext") or "") for r in files)
    # An engine that does not say how long it was: at least a quarter more than we thought.
    counted = refused.counted or taken + max(math.ceil(thought * 1.25), sum(
        UNSEEN.tokens(sent_text(r)) for r in files))
    # What we were wrong about is the files; unless even the rest was taken for too much.
    real = max(counted - taken, counted * thought // (taken + thought))
    limit = refused.context or window or UNKNOWN_WINDOW
    over = counted - (limit - max(reserved(limit), refused.room or 0))
    if over <= 0:                               # refused below what we thought is the limit
        over = math.ceil(counted * (MARGIN - 1))
    target = counted - math.ceil(over * MARGIN)
    corrected = Rates(rates.ratios, real / max(1, thought))
    why, _ = fit(files, taken + limit - reserved(limit) - target, limit,
                 exact={id(r): corrected for r in files})
    return why is None and sum(size(sent_text(r)) for r in files) < before


def still_too_long(refused, window):
    """What the user is told when it was refused and there is nothing (more) to cut."""
    counted = f"is {refused.counted:,} tokens" if refused.counted else "is too long"
    limit = refused.context or window
    return (f"Not sent: this chat {counted}{f', and the model can read {limit:,}' if limit else ''}. "
            "Start a new chat, send less, or choose a model with a larger context.")


def _no_room(name, whole, taken, window):
    why = (f"this chat already takes about {taken:,} of the model's {window:,} tokens, and "
           f"{reserved(window):,} are kept for the answer" if window else
           "the model does not say how much it can read, so only a small file is sent")
    return (f"{name} ({human(whole)}) was not sent: less than {MIN_SHARE:.0%} of it would fit; "
            f"{why}. Start a new chat, split the file, or choose a model with a larger context.")


def overflow(messages, taken, window):
    """Why a chat with files in it can no longer go to this model, or None. Without files
    the engine decides, as it always has: the estimate alone is no reason to refuse."""
    if not window or taken < window or not any(
            r.get("text") for m in messages for r in m.get("attachments") or []):
        return None
    return (f"Not sent: this chat and its files take about {taken:,} tokens, and the model can "
            f"read {window:,}. Start a new chat, or choose a model with a larger context.")


def over_quota(needed, left):
    """Why the person's remaining daily tokens do not cover this request, or None."""
    if left is None or needed <= left:
        return None
    return (f"Not sent: this message, with its files and the chat so far, needs about "
            f"{needed:,} tokens, and you have {left:,} left today. The limit resets at {times.day_ends()}. "
            "Nothing was cut or used up: send less, or start a new chat.")


def share(record) -> str:
    """How much of a cut file goes, rounded down: never "100%"."""
    return f"{100 * size(sent_text(record)) // max(1, size(record['text']))}%"


def notice(record):
    """What the user is told of a file that did not go whole, or None."""
    said = []
    if record.get("sent") is not None:
        said.append(f"{record['name']}: only the first {share(record)} was sent, "
                    f"{human(size(sent_text(record)))} of {human(size(record['text']))} "
                    f"({record.get('cut') or FULL})")
    if record.get("pages_unread"):
        said.append(f"{record['name']}: its last {record['pages_unread']} pages were not read, "
                    "the file is too long")
    return ". ".join(said) or None


def model_note(record):
    """The same for the model, after the part it gets."""
    said = []
    if record.get("sent") is not None:
        text, sent = record["text"], record["sent"]
        said.append(f"only the first {share(record)} of {record['name']} is above, {sent:,} of "
                    f"{len(text):,} characters; the last {len(text) - sent:,} did not fit and "
                    "are missing")
    if record.get("pages_unread"):
        said.append(f"the last {record['pages_unread']} pages of {record['name']} were not read")
    return (f"\n\n[… {'; '.join(said)}. Say so if the answer may depend on what is missing.]"
            if said else "")
