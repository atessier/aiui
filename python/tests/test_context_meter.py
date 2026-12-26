"""The context meter's two numbers: what the engine counted for the last
reply (tool_loop.usage_counts) and the window the model runs with
(rig_gateway.context_of / context_window — the engine's own number, then the
gateway's `context` for the model, then anything else the catalogue declares,
and config.json's `model_context` table last of all).

The page wiring (the bar itself, amber ≥75%, red ≥90%) is covered end to end
in test_reasoning_stream.py::test_the_context_meter_shows_used_over_max.
"""

from types import SimpleNamespace

import rig_gateway
import tool_loop


# --- rig_gateway.context_of: the window an entry declares ------------------

def test_context_of_reads_the_declared_fields():
    assert rig_gateway.context_of({"context_length": 32768}) == 32768
    assert rig_gateway.context_of({"max_context_length": 16384}) == 16384
    assert rig_gateway.context_of({"context": 8192}) == 8192
    assert rig_gateway.context_of({"n_ctx": 4096}) == 4096
    # the first field that declares one wins, whatever else the entry carries
    assert rig_gateway.context_of({"context_length": 100, "n_ctx": 200}) == 100
    # a float counts (an engine may send 32768.0)
    assert rig_gateway.context_of({"context_length": 32768.0}) == 32768


def test_context_of_is_quiet_when_nothing_usable_is_declared():
    assert rig_gateway.context_of(None) is None
    assert rig_gateway.context_of({}) is None
    assert rig_gateway.context_of({"context_length": 0}) is None     # not a window
    assert rig_gateway.context_of({"context_length": -5}) is None
    assert rig_gateway.context_of({"context_length": "32768"}) is None   # not a number
    assert rig_gateway.context_of({"context_length": True}) is None      # bool is not a number
    assert rig_gateway.context_of({"context_length": None, "n_ctx": 4096}) == 4096


# --- rig_gateway.context_window: the engine, then the gateway's number, then
#     anything else listed, and config.json's table last ----------------------

CATALOG = {"machines": [{"name": "CA-1", "models": [
    {"id": "alpha/big", "engine": "llama", "context_length": 65536},
    {"id": "beta/small", "engine": "llama", "live_id": "alpha/live-name",
     "context_length": 8192}]}]}

# What the gateway lists for a model whose engine answered /props: the window
# that engine started with, under `context` (rig-gateway P2).
RUNNING = {"machines": [{"name": "CA-1", "models": [
    {"id": "CA-1/qwen4", "engine": "llama.cpp", "state": "active",
     "label": "Qwen4 uncensored", "context": 196608},
    {"id": "CA-1/idle", "engine": "llama.cpp", "state": "inactive",
     "label": "not running", "n_ctx": 131072}]}]}


def test_context_window_prefers_the_entry_it_is_given():
    # the engine's own /v/models dict, ahead of any catalog or config answer
    assert rig_gateway.context_window("alpha/big",
                                      entry={"context_length": 131072},
                                      cfg={"model_context": {"alpha/big": 1}}) == 131072


def test_context_window_falls_back_to_the_cached_catalog():
    rig_gateway.invalidate(force=True)
    rig_gateway._cache["cat"] = CATALOG
    try:
        assert rig_gateway.context_window("alpha/big") == 65536
        # matched by its live name too — the page may hold either
        assert rig_gateway.context_window("alpha/live-name") == 8192
        # an entry the catalog does not list declares nothing
        assert rig_gateway.context_window("unknown/model") is None
    finally:
        rig_gateway.invalidate(force=True)


def test_context_window_falls_back_to_the_config_table():
    cfg = {"model_context": {"alpha/*": 2048, "gamma": 4096}}
    rig_gateway.invalidate(force=True)
    try:
        assert rig_gateway.context_window("alpha/anything", cfg=cfg) == 2048
        assert rig_gateway.context_window("gamma", cfg=cfg) == 4096
        # the bare name matches too: "gamma" matches a "gamma" pattern and a
        # "*/gamma" pattern alike
        assert rig_gateway.context_window("machine/gamma", cfg=cfg) == 4096
        assert rig_gateway.context_window("delta", cfg=cfg) is None
        # nothing configured, nothing declared: the meter stays hidden
        assert rig_gateway.context_window("delta") is None
        assert rig_gateway.context_window("delta", cfg={}) is None
        # a table that is not a map is ignored, not an error
        assert rig_gateway.context_window("delta", cfg={"model_context": "nope"}) is None
    finally:
        rig_gateway.invalidate(force=True)


def test_the_gateway_context_is_the_window_the_engine_started_with():
    """P4: the meter's number is what the engine runs with, read from the
    gateway's `context` — not the trained maximum and not config.json."""
    rig_gateway.invalidate(force=True)
    rig_gateway._cache["cat"] = RUNNING
    try:
        assert rig_gateway.context_window("CA-1/qwen4") == 196608
        # a hand-written table cannot override the engine's own number
        cfg = {"model_context": {"CA-1/*": 32768, "qwen4": 8192}}
        assert rig_gateway.context_window("CA-1/qwen4", cfg=cfg) == 196608
    finally:
        rig_gateway.invalidate(force=True)


def test_the_config_table_still_answers_when_the_gateway_says_nothing():
    """A model that is not running carries no `context` (the gateway asks the
    engine only while it is the one that answers), so the table is the only
    number there is — and nothing is invented when there is neither."""
    rig_gateway.invalidate(force=True)
    rig_gateway._cache["cat"] = RUNNING
    try:
        cfg = {"model_context": {"CA-1/idle": 131072}}
        assert rig_gateway.context_window("CA-1/idle", cfg=cfg) == 131072
        # the entry's other fields are still read, behind `context`
        assert rig_gateway.context_window("CA-1/idle") == 131072      # n_ctx
        assert rig_gateway.context_window("CA-1/nowhere", cfg=cfg) is None
    finally:
        rig_gateway.invalidate(force=True)


def test_the_engine_in_hand_comes_first_of_all():
    """Direct mode: the engine's own /v1/models entry beats the catalogue."""
    rig_gateway.invalidate(force=True)
    rig_gateway._cache["cat"] = RUNNING
    try:
        assert rig_gateway.context_window("CA-1/qwen4", entry={"context_length": 8192}) == 8192
        # and an engine that names no window leaves the catalogue's answer
        assert rig_gateway.context_window("CA-1/qwen4", entry={}) == 196608
    finally:
        rig_gateway.invalidate(force=True)


def test_a_context_that_is_not_a_number_is_no_context():
    rig_gateway.invalidate(force=True)
    rig_gateway._cache["cat"] = {"machines": [{"name": "CA-1", "models": [
        {"id": "bad/one", "context": 0}, {"id": "bad/two", "context": "196608"},
        {"id": "bad/three", "context": True}, {"id": "bad/four", "context": -1}]}]}
    try:
        for model in ("bad/one", "bad/two", "bad/three", "bad/four"):
            assert rig_gateway.context_window(model) is None
            assert rig_gateway.context_window(model, cfg={"model_context": {model: 4096}}) == 4096
    finally:
        rig_gateway.invalidate(force=True)


def test_the_config_table_only_counts_positive_numbers():
    cfg = {"model_context": {"zero": 0, "neg": -5, "flag": True, "text": "4096"}}
    rig_gateway.invalidate(force=True)
    try:
        for model in ("zero", "neg", "flag", "text"):
            assert rig_gateway.context_window(model, cfg=cfg) is None
    finally:
        rig_gateway.invalidate(force=True)


# --- tool_loop.usage_counts: what the engine counted ------------------------

def test_usage_counts_reads_dicts_and_objects_alike():
    assert tool_loop.usage_counts({"prompt_tokens": 700, "completion_tokens": 50,
                                   "total_tokens": 750}) \
        == {"prompt_tokens": 700, "completion_tokens": 50}
    assert tool_loop.usage_counts(SimpleNamespace(prompt_tokens=700,
                                                  completion_tokens=50)) \
        == {"prompt_tokens": 700, "completion_tokens": 50}


def test_usage_counts_is_quiet_when_there_is_nothing_to_count():
    assert tool_loop.usage_counts(None) is None
    # a tail without the fields counts them as zero, never as an error
    assert tool_loop.usage_counts({}) == {"prompt_tokens": 0, "completion_tokens": 0}
    assert tool_loop.usage_counts(SimpleNamespace(prompt_tokens=True,
                                                  completion_tokens=-3)) \
        == {"prompt_tokens": 0, "completion_tokens": 0}