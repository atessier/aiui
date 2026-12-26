"""Tests for llm_backend.py — selection, fallback, caching, capabilities.

The single network seam is llm_backend.http_get; every test replaces it with
a fake router and never touches the real network.
"""

import os

import pytest

import llm_backend


# --- fake network ---------------------------------------------------------

class FakeResponse:
    def __init__(self, model_ids):
        self.status_code = 200
        self._ids = model_ids

    def json(self):
        return {"data": [{"id": m} for m in self._ids]}


class FakeClock:
    """Stands in for time.monotonic inside llm_backend."""

    def __init__(self):
        self.t = 1000.0

    def monotonic(self):
        return self.t


A = {"label": "alpha", "url": "http://alpha.test:8094/v1", "key_env": "TEST_ALPHA_KEY"}
B = {"label": "beta", "url": "http://beta.test:8090/v1", "key_env": "TEST_BETA_KEY"}
G = {"label": "gamma", "url": "http://gamma.test:8080/v1", "key_env": "TEST_GAMMA_KEY"}


def make_router(healthy, models=None):
    """A stand-in for llm_backend.http_get.

    `healthy` maps url -> True (answers with a model list), False (connection
    refused), or an Exception instance to raise. Recorded calls are
    (url, headers) tuples in router["calls"]. Keys are expanded to the
    {url}/models probe endpoint the health check actually hits.
    """
    healthy = {k.rstrip("/") + "/models": v for k, v in healthy.items()}
    router = {"healthy": healthy, "models": models or ["fake-model"], "calls": []}

    def http_get(url, timeout, proxies=None, headers=None):
        router["calls"].append((url, headers))
        if url not in router["healthy"]:
            raise AssertionError(f"unexpected probe of {url}")
        entry = router["healthy"][url]
        if isinstance(entry, Exception):
            raise entry
        if entry is False:
            raise ConnectionRefusedError("connection refused")
        return FakeResponse(router["models"])

    router["fn"] = http_get
    return router


def install(monkeypatch, router, clock=None):
    """Patch the seams: http_get always, time.monotonic when given a clock."""
    monkeypatch.setattr(llm_backend, "http_get", router["fn"])
    if clock is not None:
        monkeypatch.setattr(llm_backend.time, "monotonic", clock.monotonic)
    return router




@pytest.fixture(autouse=True)
def clean_state(monkeypatch):
    """No cached choice and no test keys leaking in, between tests."""
    llm_backend._cache.update(key=None, backends=None, backend=None, err=None, at=0.0)
    llm_backend._detail_cache.update(key=None, details={}, at=0.0)
    llm_backend._secret_cache.clear()
    for var in ("LLM_BACKENDS", "TEST_ALPHA_KEY", "TEST_BETA_KEY", "TEST_GAMMA_KEY"):
        os.environ.pop(var, None)


# --- priority order --------------------------------------------------------

def test_picks_first_healthy_backend(monkeypatch):
    r = install(monkeypatch, make_router({A["url"]: True, B["url"]: True, G["url"]: True}))
    backend, err = llm_backend.pick({"llm_backends": [A, B, G]})
    assert backend == A
    assert err is None
    assert [url for url, _ in r["calls"]] == [A["url"] + "/models"]  # stops at the first hit


def test_fallback_when_first_is_down(monkeypatch):
    install(monkeypatch, make_router({A["url"]: False, B["url"]: True, G["url"]: True}))
    backend, err = llm_backend.pick({"llm_backends": [A, B, G]})
    assert backend == B
    assert err is None


def test_fallback_to_last(monkeypatch):
    install(monkeypatch, make_router({A["url"]: False, B["url"]: False, G["url"]: True}))
    backend, err = llm_backend.pick({"llm_backends": [A, B, G]})
    assert backend == G


def test_error_when_all_down(monkeypatch):
    install(monkeypatch, make_router({A["url"]: False, B["url"]: False, G["url"]: False}))
    backend, err = llm_backend.pick({"llm_backends": [A, B, G]})
    assert backend is None
    assert err and "alpha" in err and "beta" in err and "gamma" in err


@pytest.mark.parametrize("env, said", [(None, llm_backend.SETUP), ("", llm_backend.SETUP),
                                       ("[]", llm_backend.SETUP),
                                       ("[{oops", llm_backend.BAD_LIST),
                                       ('{"url": "x"}', llm_backend.BAD_LIST)])
@pytest.mark.parametrize("dev", ["", "1"])
def test_no_server_is_guessed_when_none_is_named(monkeypatch, env, said, dev):
    """Local dev mode is no exception. Nothing is asked over the network."""
    monkeypatch.setenv("AIUI_DEV_LOCAL", dev)
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", "127.0.0.1")
    monkeypatch.delenv("LLM_BACKENDS", raising=False)
    if env is not None:
        monkeypatch.setenv("LLM_BACKENDS", env)
    r = install(monkeypatch, make_router({}))
    assert llm_backend.load_backends({}) == [] and llm_backend.backend_status({}) == []
    assert llm_backend.pick({}, force=True) == (None, said)
    assert llm_backend.chat_openai_kwargs({}) == (None, said)
    assert r["calls"] == [] and llm_backend.setup_problem({"llm_backends": [A]}) is None


def test_env_names_the_server(monkeypatch):
    monkeypatch.setenv("LLM_BACKENDS", '[{"label": "envone", "url": "http://env.test:1/v1"}]')
    got = llm_backend.load_backends({})
    assert got == [{"label": "envone", "url": "http://env.test:1/v1"}]


def test_status_lines_probes_every_backend(monkeypatch):
    r = install(monkeypatch, make_router({A["url"]: False, B["url"]: True, G["url"]: True}))
    rows = llm_backend.status_lines({"llm_backends": [A, B, G]})
    assert [(row[0], row[2]) for row in rows] == [("alpha", False), ("beta", True), ("gamma", True)]
    assert len(r["calls"]) == 3  # even the dead one is probed


# --- 60 s cache -------------------------------------------------------------

def test_choice_is_cached_within_ttl(monkeypatch):
    clock = FakeClock()
    r = install(monkeypatch, make_router({A["url"]: True, B["url"]: True}), clock=clock)
    cfg = {"llm_backends": [A, B]}
    first, _ = llm_backend.pick(cfg)
    n = len(r["calls"])
    clock.t += llm_backend.CACHE_SECONDS - 5  # still inside the window
    second, _ = llm_backend.pick(cfg)
    assert first == second == A
    assert len(r["calls"]) == n  # no re-probe


def test_cache_expires_after_ttl(monkeypatch):
    clock = FakeClock()
    r = install(monkeypatch, make_router({A["url"]: True, B["url"]: True}), clock=clock)
    cfg = {"llm_backends": [A, B]}
    llm_backend.pick(cfg)
    n = len(r["calls"])
    assert llm_backend.CACHE_SECONDS == 60  # the documented TTL
    clock.t += llm_backend.CACHE_SECONDS + 1
    llm_backend.pick(cfg)
    assert len(r["calls"]) > n


def test_force_reprobes_inside_ttl(monkeypatch):
    clock = FakeClock()
    r = install(monkeypatch, make_router({A["url"]: True, B["url"]: True}), clock=clock)
    cfg = {"llm_backends": [A, B]}
    llm_backend.pick(cfg)
    n = len(r["calls"])
    clock.t += 5
    llm_backend.pick(cfg, force=True)
    assert len(r["calls"]) > n


def test_dead_rig_does_not_stall_ui(monkeypatch):
    """The error state is cached too, so a dead rig does not re-probe per request."""
    clock = FakeClock()
    r = install(monkeypatch, make_router({A["url"]: False, B["url"]: False}), clock=clock)
    cfg = {"llm_backends": [A, B]}
    backend, err = llm_backend.pick(cfg)
    n = len(r["calls"])
    backend2, err2 = llm_backend.pick(cfg)
    assert backend is None and backend2 is None
    assert err == err2
    assert len(r["calls"]) == n


# --- keys: env var name only, never a config value --------------------------

def test_key_sent_from_env_var(monkeypatch):
    monkeypatch.setenv("TEST_ALPHA_KEY", "test-key-value")
    r = install(monkeypatch, make_router({A["url"]: True}))
    llm_backend.pick({"llm_backends": [A]})
    assert r["calls"][0][1] == {"Authorization": "Bearer test-key-value"}


def test_no_header_without_key(monkeypatch):
    r = install(monkeypatch, make_router({A["url"]: True}))
    llm_backend.pick({"llm_backends": [A]})
    assert r["calls"][0][1] == {}  # no Authorization header at all


def test_proxy_applied_when_configured(monkeypatch):
    r = install(monkeypatch, make_router({A["url"]: True}))
    cfg = {"llm_backends": [A], "llm_proxy": "http://localhost:1055"}
    llm_backend.pick(cfg)
    assert llm_backend.proxies(cfg) == {"http": "http://localhost:1055",
                                        "https": "http://localhost:1055"}
    assert llm_backend.proxies({"llm_backends": [A]}) is None


# --- capabilities -------------------------------------------------------------

def test_model_caps_glob_match():
    cfg = {"model_capabilities": {"*vl*": ["vision"], "qwen4*": ["thinking"]}}
    assert llm_backend.model_caps(cfg, "qwen4-vl-122b") == ["vision"]
    assert llm_backend.model_caps(cfg, "qwen4-122b") == ["thinking"]
    assert llm_backend.model_caps(cfg, "plain-model") == []
    assert llm_backend.model_caps({}, "anything") == []


def test_list_models_carries_capabilities(monkeypatch):
    install(monkeypatch, make_router({A["url"]: True}, models=["vl-model", "text-model"]))
    cfg = {"llm_backends": [A],
           "model_capabilities": {"*vl*": ["vision"]}}
    models, err = llm_backend.list_models(cfg)
    assert err is None
    assert models == [{"name": "text-model", "capabilities": []},
                      {"name": "vl-model", "capabilities": ["vision"]}]

# --- model_detail: the context window rides with the raw entry -------------

class RichResponse:
    """A /v/models answer whose data entries carry more than the id."""

    def __init__(self, entries, status=200):
        self.status_code = status
        self._entries = entries

    def json(self):
        return {"data": self._entries}


def test_model_detail_returns_the_rich_entry(monkeypatch):
    entries = [{"id": "fake-model", "context_length": 32768},
               {"id": "other", "context_length": 4096}]
    calls = []

    def http_get(url, timeout, proxies=None, headers=None):
        calls.append(url)
        return RichResponse(entries)

    monkeypatch.setattr(llm_backend, "http_get", http_get)
    assert llm_backend.model_detail({}, A, "fake-model") == \
        {"id": "fake-model", "context_length": 32768}
    # cached for the TTL: the next model of the same backend does not re-probe
    assert llm_backend.model_detail({}, A, "other")["context_length"] == 4096
    assert len(calls) == 1


def test_model_detail_is_quiet_without_a_backend(monkeypatch):
    def explode(*a, **k):
        raise AssertionError("must not probe without a backend")

    monkeypatch.setattr(llm_backend, "http_get", explode)
    assert llm_backend.model_detail({}, None, "fake-model") is None
    assert llm_backend.model_detail({}, {}, "fake-model") is None


def test_a_failed_probe_caches_an_empty_map(monkeypatch):
    calls = []

    def http_get(url, timeout, proxies=None, headers=None):
        calls.append(url)
        raise ConnectionRefusedError("dead rig")

    monkeypatch.setattr(llm_backend, "http_get", http_get)
    assert llm_backend.model_detail({}, A, "fake-model") is None
    assert llm_backend.model_detail({}, A, "fake-model") is None
    assert len(calls) == 1        # probed once, cached like any other answer


def test_the_detail_cache_is_keyed_per_backend(monkeypatch):
    calls = []

    def http_get(url, timeout, proxies=None, headers=None):
        calls.append(url)
        return RichResponse([{"id": "fake-model", "context_length": 1}])

    monkeypatch.setattr(llm_backend, "http_get", http_get)
    llm_backend.model_detail({}, A, "fake-model")
    llm_backend.model_detail({}, B, "fake-model")
    assert len(calls) == 2        # a different backend probes again
