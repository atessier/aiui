"""The rendering half of one chat turn: deltas into their slots as they arrive.

Both chat branches of the page — the gateway's tool loop and the direct
stream — read the same way: reasoning deltas accumulate into the Reasoning
box, content deltas into the answer below it, and a tool step is recorded when
the loop ran one. The box streams *always*: whether it sits collapsed or open
is the page's business (the "stream_reasoning" setting only expands it), but
the tokens are written into it the moment they arrive, so an open box shows
the thinking live and a collapsed one is one click away from it.

Nothing here touches Streamlit — a slot is anything with `.markdown()`, and
the events are the dicts `tool_loop.run_answer()` yields (or OpenAI chunks for
`render_stream()`). That keeps the order observable: a test drives the helpers
with a mock SSE stream and fake slots and watches what rendered when, which is
exactly what the page used to get wrong (the reasoning was rendered only
behind a toggle the gateway models never satisfy).
"""

from __future__ import annotations

CURSOR = "▌"


def render_events(events, reasoning_slot, answer_slot,
                  on_first_reasoning=None, on_first_content=None, on_busy=None):
    """Consume `tool_loop.run_answer()`'s events, rendering as they come.

    `on_first_reasoning(text)` fires with the accumulated reasoning when the
    first delta of the turn arrives (the page uses it to relabel the status);
    `on_first_content(reasoning)` fires once, before the first answer piece is
    rendered (the page settles the status there — the reasoning box is final
    once the answer starts); `on_busy(text)` fires when a slow tool starts, and
    with None when it is over. Returns (reasoning, content, steps, done), where
    `done` is the loop's final event ({} when the stream ended without one).

    What the model writes before a tool call and what it writes after it are
    two paragraphs, on the screen and in the returned content alike: the
    deltas of two rounds carry no break between them.
    """
    reasoning = content = ""
    steps = []
    done = {}
    said_reasoning = said_content = False
    new_round = False               # a tool ran since the last answer piece
    for ev in events:
        kind = ev.get("type")
        if kind == "reasoning":
            reasoning += ev.get("text") or ""
            if not said_reasoning:
                said_reasoning = True
                if on_first_reasoning:
                    on_first_reasoning(reasoning)
            reasoning_slot.markdown(reasoning)
        elif kind == "content":
            piece = ev.get("text") or ""
            if new_round and content.strip():
                piece = piece.lstrip("\n")      # the break is ours, once
                if not piece:
                    continue
                content = content.rstrip() + "\n\n"
            new_round = False
            if not said_content:
                said_content = True
                if on_first_content:
                    on_first_content(reasoning)
            content += piece
            answer_slot.markdown(content + CURSOR)
        elif kind == "busy":
            if on_busy:
                on_busy(ev.get("text") or "")
        elif kind == "step":
            if on_busy:
                on_busy(None)
            steps.append(ev.get("step") or {})
            new_round = True
        elif kind == "done":
            done = ev
    return reasoning, content, steps, done


def render_stream(stream, reasoning_slot, answer_slot,
                  on_first_reasoning=None, on_first_content=None):
    """The same for a plain OpenAI `chat.completions` stream (gateway off).

    Thinking models stream their reasoning in `delta.reasoning_content`;
    plain models never set it, so the box simply stays empty. Returns
    (reasoning, content, usage) with the same callbacks as `render_events()`:
    usage is the stream's usage tail — the chunk `stream_options=
    {"include_usage": True}` adds at the end, with no choices — as
    {"prompt_tokens", "completion_tokens"}, or None when the engine sent no
    tail. The page's context meter reads it.
    """
    reasoning = content = ""
    usage = None
    said_reasoning = said_content = False
    for chunk in stream:
        tail = getattr(chunk, "usage", None)
        if tail is not None:
            usage = {"prompt_tokens": _count(tail, "prompt_tokens"),
                     "completion_tokens": _count(tail, "completion_tokens")}
        if not getattr(chunk, "choices", None):
            continue
        delta = chunk.choices[0].delta
        thought = getattr(delta, "reasoning_content", None) or ""
        if thought:
            reasoning += thought
            if not said_reasoning:
                said_reasoning = True
                if on_first_reasoning:
                    on_first_reasoning(reasoning)
            reasoning_slot.markdown(reasoning)
        piece = getattr(delta, "content", None) or ""
        if piece:
            if not said_content:
                said_content = True
                if on_first_content:
                    on_first_content(reasoning)
            content += piece
            answer_slot.markdown(content + CURSOR)
    return reasoning, content, usage


def _count(usage, field):
    """One number of a usage object or dict, 0 when it carries none."""
    value = usage.get(field) if isinstance(usage, dict) \
        else getattr(usage, field, None)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return max(int(value), 0)