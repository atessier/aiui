"""Tests for the rig_switch.py client.

The network seams are rig_switch.http_post / rig_switch.http_get; every test
replaces them with a fake, so nothing here touches the real rig-switch (or the
network). The dev guard is exercised by flipping dev_local.enabled, never by
pointing at the real 8093/8098 service.
"""

import inspect
import threading
import time

import pytest

import dev_local
import rig_switch


import json

# --- fakes ------------------------------------------------------------------

class FakeResp:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body

    @property
    def text(self):
        return json.dumps(self._body)


def fake_get_factory(status_body=None, job_bodies=()):
    """http_get fake: /api/status answers status_body, /api/job pops job_bodies."""
    jobs = list(job_bodies)

    def get(url, headers, timeout=15):
        if url.endswith("/api/status"):
            return FakeResp(200, status_body if status_body is not None else {"on_4060": "qwen"})
        return FakeResp(200, jobs.pop(0))

    return get


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    for var in ("RIG_SWITCH_URL", "RIG_SWITCH_TOKEN", "RIG_SWITCH_OWNERS",
                "RIG_SWITCH_TEST_TOKEN", "RIG_SWITCH_UNC_PATTERNS",
                "RIG_SWITCH_LOG", "RIG_SWITCHES_JSON"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("RIG_SWITCH_URL", "http://127.0.0.1:9") 
    # Not in dev mode unless a test says so.
    monkeypatch.setattr(dev_local, "enabled", lambda: False)
    monkeypatch.setenv("RIG_SWITCH_LOG", str(tmp_path / "rig-switch.log"))
    rig_switch.invalidate_catalogs()  # no catalogue state leaks between tests


# --- target_for_label -------------------------------------------------------

def test_target_for_label_maps_backends():
    assert rig_switch.target_for_label("strata") == "strata"
    assert rig_switch.target_for_label("strata-local", "http://127.0.0.1:8096/v1") == "strata"
    assert rig_switch.target_for_label("qwen", "http://100.0.0.1:8090/v1") == "qwen"
    assert rig_switch.target_for_label("restricted v6") == "unc"
    assert rig_switch.target_for_label("rig2", "http://100.0.0.2:8080/v1") is None


# --- base_url ---------------------------------------------------------------

def test_without_an_address_there_is_no_rig_switch_and_nothing_is_asked(monkeypatch):
    def never(*a, **k):
        raise AssertionError("asked somebody")
    monkeypatch.setattr(rig_switch, "http_get", never)
    monkeypatch.setattr(rig_switch, "http_post", never)
    monkeypatch.delenv("RIG_SWITCH_URL")
    monkeypatch.setenv("RIG_SWITCH_TOKEN", "t")
    monkeypatch.setenv("RIG_SWITCH_OWNERS", "me@x.com")
    assert rig_switch.base_url({}) == "" and rig_switch.instances({}) == []
    assert rig_switch.catalog_for({}) is None and rig_switch.current({}) is None
    assert rig_switch.can_auto_switch({}) is False
    assert rig_switch.can_switch("me@x.com", {}) == (False, "RIG_SWITCH_URL is not set")
    assert rig_switch.do_switch("qwen", {}) == {"error": "RIG_SWITCH_URL is not set"}


def test_base_url_dev_mode_prefers_test_instance(monkeypatch):
    monkeypatch.delenv("RIG_SWITCH_URL")
    monkeypatch.setattr(dev_local, "enabled", lambda: True)
    assert rig_switch.base_url({}) == "http://127.0.0.1:8603"


def test_base_url_env_override_and_trailing_slash(monkeypatch):
    monkeypatch.setenv("RIG_SWITCH_URL", "http://127.0.0.1:9999/")
    assert rig_switch.base_url({}) == "http://127.0.0.1:9999"


# --- owners / token ---------------------------------------------------------

def test_owners_from_env_csv_and_json(monkeypatch):
    monkeypatch.setenv("RIG_SWITCH_OWNERS", "a@x.com, b@x.com")
    assert rig_switch.owners({}) == ["a@x.com", "b@x.com"]
    monkeypatch.setenv("RIG_SWITCH_OWNERS", '["c@x.com"]')
    assert rig_switch.owners({}) == ["c@x.com"]


def test_token_from_env(monkeypatch):
    monkeypatch.setenv("RIG_SWITCH_TOKEN", "env-token")
    assert rig_switch.token({}) == "env-token"


def test_token_dev_file_fallback(monkeypatch, tmp_path):
    tokfile = tmp_path / "test-token"
    tokfile.write_text("file-token\n")
    monkeypatch.setattr(dev_local, "enabled", lambda: True)
    monkeypatch.setenv("RIG_SWITCH_TEST_TOKEN", str(tokfile))
    assert rig_switch.token({}) == "file-token"


def test_token_dev_file_missing_returns_empty(monkeypatch, tmp_path):
    monkeypatch.setattr(dev_local, "enabled", lambda: True)
    monkeypatch.setenv("RIG_SWITCH_TEST_TOKEN", str(tmp_path / "absent"))
    assert rig_switch.token({}) == ""


# --- can_switch gating ------------------------------------------------------

def test_can_switch_false_without_owners(monkeypatch):
    monkeypatch.setenv("RIG_SWITCH_TOKEN", "t")
    ok, reason = rig_switch.can_switch("me@x.com", {})
    assert ok is False and "RIG_SWITCH_OWNERS" in reason


def test_can_switch_false_for_non_owner(monkeypatch):
    monkeypatch.setenv("RIG_SWITCH_OWNERS", "owner@x.com")
    monkeypatch.setenv("RIG_SWITCH_TOKEN", "t")
    ok, reason = rig_switch.can_switch("random@x.com", {})
    assert ok is False and "owner" in reason.lower()


def test_can_switch_false_without_token(monkeypatch):
    monkeypatch.setenv("RIG_SWITCH_OWNERS", "me@x.com")
    ok, reason = rig_switch.can_switch("me@x.com", {})
    assert ok is False and "RIG_SWITCH_TOKEN" in reason


def test_can_switch_true_for_owner(monkeypatch):
    monkeypatch.setenv("RIG_SWITCH_OWNERS", "me@x.com")
    monkeypatch.setenv("RIG_SWITCH_TOKEN", "t")
    ok, reason = rig_switch.can_switch("ME@X.COM", {})  # case-insensitive
    assert ok is True and reason is None


def test_can_switch_dev_mode_blocks_real_port(monkeypatch):
    monkeypatch.setattr(dev_local, "enabled", lambda: True)
    monkeypatch.setenv("RIG_SWITCH_URL", "http://127.0.0.1:8093")
    monkeypatch.setenv("RIG_SWITCH_OWNERS", "me@x.com")
    monkeypatch.setenv("RIG_SWITCH_TOKEN", "t")
    ok, reason = rig_switch.can_switch("me@x.com", {})
    assert ok is False and "real rig-switch" in reason


# --- dev_guard --------------------------------------------------------------

def test_dev_guard_allows_loopback_test_port(monkeypatch):
    monkeypatch.setattr(dev_local, "enabled", lambda: True)
    assert rig_switch.dev_guard("http://127.0.0.1:8603") is None


@pytest.mark.parametrize("bad", ["http://127.0.0.1:8093", "http://127.0.0.1:8098",
                                 "http://evil.example.com:8603"])
def test_dev_guard_refuses(monkeypatch, bad):
    monkeypatch.setattr(dev_local, "enabled", lambda: True)
    assert rig_switch.dev_guard(bad) is not None


def test_dev_guard_noop_when_not_dev(monkeypatch):
    monkeypatch.setattr(dev_local, "enabled", lambda: False)
    assert rig_switch.dev_guard("http://127.0.0.1:8093") is None


# --- do_switch: request shape ----------------------------------------------

def test_do_switch_posts_expected_body_and_header(monkeypatch):
    captured = {}

    def post(url, headers, body, timeout=15):
        captured.update(url=url, headers=headers, body=body)
        return FakeResp(202, {"job": {"id": "j", "state": "ok"}})

    monkeypatch.setenv("RIG_SWITCH_TOKEN", "secret-token")
    monkeypatch.setattr(rig_switch, "http_post", post)
    monkeypatch.setattr(rig_switch, "http_get", fake_get_factory({"on_4060": "qwen"}))
    out = rig_switch.do_switch("qwen", {}, keep_default=True)

    assert captured["url"] == "http://127.0.0.1:9/api/switch"
    assert captured["body"] == {"to": "qwen", "keep_default": True}
    assert "force" not in captured["body"]  # no force path at all
    assert captured["headers"]["Authorization"] == "Bearer secret-token"
    assert out["job"]["state"] == "ok"


def test_do_switch_needs_a_token(monkeypatch):
    def fail(*a, **k):
        raise AssertionError("no HTTP without a token")

    monkeypatch.setattr(rig_switch, "http_post", fail)
    out = rig_switch.do_switch("qwen", {})
    assert "token" in out["error"].lower()


def test_do_switch_polls_job_until_done(monkeypatch):
    get = fake_get_factory(
        {"on_4060": "qwen"},
        [{"job": {"state": "running"}},
         {"job": {"state": "running"}},
         {"job": {"state": "ok", "lines": ["started strata"]}}])
    monkeypatch.setenv("RIG_SWITCH_TOKEN", "t")
    monkeypatch.setattr(rig_switch, "http_post", lambda *a, **k: FakeResp(202, {"job": {"state": "running"}}))
    monkeypatch.setattr(rig_switch, "http_get", get)
    monkeypatch.setattr(rig_switch.time, "sleep", lambda s: None)

    seen = []
    out = rig_switch.do_switch("strata", {}, progress=lambda j: seen.append(j["state"]))
    assert out["job"]["state"] == "ok"
    assert seen == ["running", "running", "ok"]


# --- do_switch: refusals and errors -----------------------------------------

def test_do_switch_unreachable(monkeypatch):
    def boom(*a, **k):
        raise ConnectionRefusedError("connection refused")

    monkeypatch.setenv("RIG_SWITCH_TOKEN", "t")
    monkeypatch.setattr(rig_switch, "http_post", boom)
    monkeypatch.setattr(rig_switch, "http_get", boom)  # current() swallows this
    out = rig_switch.do_switch("strata", {})
    assert "error" in out and "not reachable" in out["error"]


def test_do_switch_unexpected_status(monkeypatch):
    monkeypatch.setenv("RIG_SWITCH_TOKEN", "t")
    monkeypatch.setattr(rig_switch, "http_post", lambda *a, **k: FakeResp(401, {"error": "unauthorized"}))
    monkeypatch.setattr(rig_switch, "http_get", fake_get_factory())
    out = rig_switch.do_switch("strata", {})
    assert "error" in out and "401" in out["error"]


def test_do_switch_dev_mode_never_touches_real_port(monkeypatch):
    """In dev mode a URL on the real service must be refused before any HTTP."""
    monkeypatch.setattr(dev_local, "enabled", lambda: True)
    monkeypatch.setenv("RIG_SWITCH_URL", "http://127.0.0.1:8093")

    def never(*a, **k):
        raise AssertionError("do_switch must not reach the network in dev mode")

    monkeypatch.setattr(rig_switch, "http_post", lambda *a, **k: (_ for _ in ()).throw(AssertionError("network")))
    out = rig_switch.do_switch("strata", {})
    assert "error" in out and "real rig-switch" in out["error"]


# --- no force path -----------------------------------------------------------

def test_no_force_in_signature_or_body(monkeypatch):
    assert "force" not in inspect.signature(rig_switch.do_switch).parameters
    captured = {}

    def post(url, headers, body, timeout=15):
        captured["body"] = body
        return FakeResp(202, {"job": {"state": "ok"}})

    monkeypatch.setenv("RIG_SWITCH_TOKEN", "t")
    monkeypatch.setattr(rig_switch, "http_post", post)
    monkeypatch.setattr(rig_switch, "http_get", fake_get_factory())
    rig_switch.do_switch("strata", {})
    assert "force" not in captured["body"]


# --- refusal_view / 409 handling ----------------------------------------------

def test_refusal_view_hold_formats_running_and_until():
    until = time.time() + 540
    view = rig_switch.refusal_view({"error": "hold", "until": until, "running": "strata"})
    at = time.localtime(until)
    hhmm = f"{at.tm_hour}:{at.tm_min:02}"              # 9:51, not 09:51
    assert view["error"] == "hold"
    assert view["message"] == f"running strata until {hhmm}"
    assert view["running"] == "strata" and view["until"] == until


def test_refusal_view_hold_without_usable_until():
    view = rig_switch.refusal_view({"error": "hold", "until": None, "running": "qwen"})
    assert view["message"] == "rig is held; qwen was just switched"
    view2 = rig_switch.refusal_view({"error": "hold", "until": "junk", "running": "qwen"})
    assert view2["message"] == "rig is held; qwen was just switched"


def test_refusal_view_confirm_is_busy_not_verbatim():
    view = rig_switch.refusal_view(
        {"error": "confirm", "warnings": ["w: qwen is serving a chat"]}, frm="qwen")
    assert view == {"error": "confirm", "message": "rig busy, try in a minute",
                     "warnings": ["w: qwen is serving a chat"]}


def test_refusal_view_falls_back_for_unknown_or_missing_error():
    assert rig_switch.refusal_view({"error": "job_running", "message": "busy"})["error"] == "job_running"
    assert rig_switch.refusal_view({}, raw_text="gateway says no")["message"] == "gateway says no"
    assert "refused" in rig_switch.refusal_view(None)["message"]


def test_do_switch_hold_refusal_posts_once_and_never_retries(monkeypatch):
    posts = []

    def post(url, headers, body, timeout=15):
        posts.append(body)
        return FakeResp(409, {"error": "hold", "until": time.time() + 600, "running": "strata"})

    monkeypatch.setenv("RIG_SWITCH_TOKEN", "t")
    monkeypatch.setattr(rig_switch, "http_post", post)
    monkeypatch.setattr(rig_switch, "http_get", fake_get_factory({"on_4060": "strata"}))
    out = rig_switch.do_switch("qwen", {}, who="me@x.com")

    assert out["code"] == 409
    assert out["refused"]["error"] == "hold"
    assert out["refused"]["message"].startswith("running strata until ")
    assert out["running"] == "strata"
    assert posts == [{"to": "qwen", "keep_default": True}]  # exactly one POST, no force
    assert "force" not in posts[0]


def test_do_switch_confirm_refusal_says_rig_busy(monkeypatch):
    posts = []

    def post(url, headers, body, timeout=15):
        posts.append(body)
        return FakeResp(409, {"error": "confirm", "warnings": ["w"]})

    monkeypatch.setenv("RIG_SWITCH_TOKEN", "t")
    monkeypatch.setattr(rig_switch, "http_post", post)
    monkeypatch.setattr(rig_switch, "http_get", fake_get_factory({"on_4060": "qwen"}))
    out = rig_switch.do_switch("strata", {})
    assert out["refused"]["message"] == "rig busy, try in a minute"
    assert out["running"] == "qwen"  # offered so the user can wait for it
    assert len(posts) == 1 and "force" not in posts[0]


def test_do_switch_refusal_with_unparseable_body(monkeypatch):
    class BadJSON(FakeResp):
        def json(self):
            raise ValueError("not json")

    monkeypatch.setenv("RIG_SWITCH_TOKEN", "t")
    monkeypatch.setattr(rig_switch, "http_post",
                        lambda *a, **k: FakeResp(409, {}))  # placeholder, replaced below
    monkeypatch.setattr(rig_switch, "http_post",
                        lambda *a, **k: BadJSON(409, {}))
    monkeypatch.setattr(rig_switch, "http_get", fake_get_factory())
    out = rig_switch.do_switch("strata", {})
    assert out["code"] == 409 and out["refused"]["error"] == "refused"


# --- is_owner / is_restricted / can_auto_switch ------------------------------

def test_is_owner_case_insensitive(monkeypatch):
    monkeypatch.setenv("RIG_SWITCH_OWNERS", "owner@x.com")
    assert rig_switch.is_owner("OWNER@x.com", {}) is True
    assert rig_switch.is_owner("other@x.com", {}) is False
    monkeypatch.setenv("RIG_SWITCH_OWNERS", "")
    assert rig_switch.is_owner("owner@x.com", {}) is False


def test_restricted_patterns_default():
    assert rig_switch.restricted_patterns({}) == ["restricted", "abliterated", "heretic", "unc"]


def test_is_restricted_by_model_id():
    # Matched on the model id only — not on labels or URLs.
    assert rig_switch.is_restricted("qwen3.6-restricted-v6") is True
    assert rig_switch.is_restricted("abliterated-mixtral") is True
    assert rig_switch.is_restricted("heretic-llama-9b") is True
    assert rig_switch.is_restricted("UNC-restricted") is True  # case-insensitive
    assert rig_switch.is_restricted("qwen4-clean") is False
    assert rig_switch.is_restricted(None) is False
    # A clean label/url says nothing: classification is by model id only.
    assert rig_switch.is_restricted("qwen4", {"label": "strata"}) is False


def test_restricted_patterns_env_and_cfg_override(monkeypatch):
    monkeypatch.setenv("RIG_SWITCH_UNC_PATTERNS", "dolphin, evil")
    assert rig_switch.restricted_patterns({}) == ["dolphin", "evil"]
    assert rig_switch.is_restricted("dolphin-mixtral") is True
    assert rig_switch.is_restricted("heretic-mixtral") is False  # defaults replaced
    monkeypatch.setenv("RIG_SWITCH_UNC_PATTERNS", '["grok-restricted", ""]')
    assert rig_switch.restricted_patterns({}) == ["grok-restricted"]  # JSON list, empties dropped
    monkeypatch.delenv("RIG_SWITCH_UNC_PATTERNS")
    assert rig_switch.is_restricted("mixtral-spicy", {"rig_switch_unc_patterns": ["spicy"]}) is True
    # Empty/blank overrides fall back to the defaults, not to nothing.
    monkeypatch.setenv("RIG_SWITCH_UNC_PATTERNS", " , ")
    assert rig_switch.restricted_patterns({}) == list(rig_switch.DEFAULT_UNC_PATTERNS)


def test_models_restricted_for_backend_rows():
    # rig2-style: clean label/url, but the served model ids give it away.
    row = {"label": "rig2", "url": "http://100.0.0.1:8080/v1",
           "models": ["qwen3.6-heretic", "qwen3.6-clean"]}
    assert rig_switch.models_restricted(row["models"]) is True
    clean = {"label": "strata", "url": "http://127.0.0.1:8096/v1",
             "models": ["qwen4-ud-q4"]}
    assert rig_switch.models_restricted(clean["models"]) is False
    assert rig_switch.models_restricted([]) is False
    assert rig_switch.models_restricted(None) is False


def test_can_auto_switch_needs_token_and_guard(monkeypatch):
    assert rig_switch.can_auto_switch({}) is False  # no token
    monkeypatch.setenv("RIG_SWITCH_TOKEN", "t")
    assert rig_switch.can_auto_switch({}) is True
    monkeypatch.setattr(dev_local, "enabled", lambda: True)
    monkeypatch.setenv("RIG_SWITCH_URL", "http://127.0.0.1:8093")
    assert rig_switch.can_auto_switch({}) is False  # forbidden in dev mode


# --- current ------------------------------------------------------------------

def test_current_reads_on_4060(monkeypatch):
    monkeypatch.setenv("RIG_SWITCH_TOKEN", "t")
    monkeypatch.setattr(rig_switch, "http_get", fake_get_factory({"on_4060": "both"}))
    assert rig_switch.current({}) == "both"


def test_current_none_when_status_fails(monkeypatch):
    monkeypatch.setenv("RIG_SWITCH_TOKEN", "t")

    def boom(*a, **k):
        raise ConnectionRefusedError("down")

    monkeypatch.setattr(rig_switch, "http_get", boom)
    assert rig_switch.current({}) is None


# --- instances / token_for / catalog_for (multi-instance) ----------------------

CAT = {"machine": "rig2", "engines": ["llama.cpp"],
       "models": [{"id": "llama-qwen4", "label": "Qwen4 35B", "engine": "llama.cpp",
                    "unit": "llama-qwen4", "port": 8080, "is_chat": True,
                    "restricted": False, "state": "inactive"}]}

TEX_INST = {"name": "rig2", "url": "http://127.0.0.1:8606",
            "token_env": "RIG_SWITCH_TOKEN_TEX"}


def http_fake(body, status=200, exc=None):
    """http_get fake that answers every URL with `body` and records calls."""
    calls = []

    def get(url, headers, timeout=15):
        calls.append((url, headers))
        if exc is not None:
            raise exc
        return FakeResp(status, body)

    return get, calls


def test_instances_default_single(monkeypatch):
    monkeypatch.setenv("RIG_SWITCH_URL", "http://127.0.0.1:9000")
    assert rig_switch.instances({}) == [
        {"name": rig_switch.DEFAULT_INSTANCE_NAME, "url": "http://127.0.0.1:9000"}]


def test_instances_env_json_wins_over_cfg(monkeypatch):
    monkeypatch.setenv("RIG_SWITCHES_JSON",
                       '[{"name": "rig2", "url": "http://127.0.0.1:8606",'
                       ' "token_env": "RIG_SWITCH_TOKEN_TEX"}]')
    out = rig_switch.instances({"rig_switches": [{"url": "http://cfg:1"}]})
    assert out == [{"name": "rig2", "url": "http://127.0.0.1:8606",
                    "token_env": "RIG_SWITCH_TOKEN_TEX"}]


def test_instances_plain_strings_and_dict_wrapper(monkeypatch):
    monkeypatch.setenv("RIG_SWITCHES_JSON", '["http://a:1", "http://b:2"]')
    assert rig_switch.instances({}) == [{"name": "", "url": "http://a:1"},
                                        {"name": "", "url": "http://b:2"}]
    monkeypatch.setenv("RIG_SWITCHES_JSON",
                       '{"instances": [{"name": "n", "url": "http://c:3"}]}')
    assert rig_switch.instances({}) == [{"name": "n", "url": "http://c:3"}]


def test_instances_malformed_falls_back_to_default(monkeypatch):
    for bad in ("not json", '{"instances": "no"}', '["", 42, {"name": "x"}]',
                '{"instances": []}'):
        monkeypatch.setenv("RIG_SWITCHES_JSON", bad)
        out = rig_switch.instances({})
        assert out == [{"name": rig_switch.DEFAULT_INSTANCE_NAME,
                        "url": rig_switch.base_url({})}], bad


def test_instances_from_cfg_without_env(monkeypatch):
    out = rig_switch.instances({"rig_switches": [{"name": "tex",
                                                     "url": "http://127.0.0.1:8606"}]})
    assert out == [{"name": "tex", "url": "http://127.0.0.1:8606"}]


def test_token_for_prefers_instance_env_then_global(monkeypatch):
    monkeypatch.setenv("RIG_SWITCH_TOKEN", "global-token")
    monkeypatch.setenv("RIG_SWITCH_TOKEN_TEX", "tex-token")
    assert rig_switch.token_for(TEX_INST, {}) == "tex-token"
    monkeypatch.delenv("RIG_SWITCH_TOKEN_TEX")
    assert rig_switch.token_for(TEX_INST, {}) == "global-token"  # env var unset
    assert rig_switch.token_for({}, {}) == "global-token"


def test_catalog_for_fetches_with_instance_token_and_caches(monkeypatch):
    monkeypatch.setenv("RIG_SWITCH_TOKEN", "global")
    monkeypatch.setenv("RIG_SWITCH_TOKEN_TEX", "tex-token")
    get, calls = http_fake(CAT)
    monkeypatch.setattr(rig_switch, "http_get", get)
    assert rig_switch.catalog_for(TEX_INST, {}) == CAT
    assert rig_switch.catalog_for(TEX_INST, {}) == CAT  # cached: no second call
    assert len(calls) == 1
    assert calls[0][0] == "http://127.0.0.1:8606/api/catalog"
    assert calls[0][1]["Authorization"] == "Bearer tex-token"


def test_catalog_for_no_token_means_no_call_and_negative_cache(monkeypatch):
    get, calls = http_fake(CAT)
    monkeypatch.setattr(rig_switch, "http_get", get)  # no RIG_SWITCH_TOKEN* set
    assert rig_switch.catalog_for(TEX_INST, {}) is None
    assert rig_switch.catalog_for(TEX_INST, {}) is None  # negative result cached
    assert calls == []


def test_catalog_for_dev_guard_blocks_real_port(monkeypatch):
    monkeypatch.setattr(dev_local, "enabled", lambda: True)
    monkeypatch.setenv("RIG_SWITCH_TOKEN", "t")
    get, calls = http_fake(CAT)
    monkeypatch.setattr(rig_switch, "http_get", get)
    assert rig_switch.catalog_for({"url": "http://127.0.0.1:8093"}, {}) is None
    assert calls == []


def test_catalog_for_invalidate_and_force(monkeypatch):
    monkeypatch.setenv("RIG_SWITCH_TOKEN", "t")
    get, calls = http_fake(CAT)
    monkeypatch.setattr(rig_switch, "http_get", get)
    rig_switch.catalog_for(TEX_INST, {})
    rig_switch.invalidate_catalogs()
    rig_switch.catalog_for(TEX_INST, {})
    assert len(calls) == 2
    rig_switch.catalog_for(TEX_INST, {}, force=True)  # bypasses the cache
    assert len(calls) == 3


def test_catalog_for_urlless_inst_uses_base_url(monkeypatch):
    monkeypatch.setenv("RIG_SWITCH_TOKEN", "t")
    monkeypatch.setenv("RIG_SWITCH_URL", "http://127.0.0.1:9100")
    get, calls = http_fake(CAT)
    monkeypatch.setattr(rig_switch, "http_get", get)
    assert rig_switch.catalog_for({}, {}) == CAT
    assert calls[0][0] == "http://127.0.0.1:9100/api/catalog"


def test_current_uses_instance_url(monkeypatch):
    monkeypatch.setenv("RIG_SWITCH_TOKEN", "t")
    get, calls = http_fake({"on_4060": "llama-35b"})
    monkeypatch.setattr(rig_switch, "http_get", get)
    assert rig_switch.current({}, TEX_INST) == "llama-35b"
    assert calls[0][0] == "http://127.0.0.1:8606/api/status"


def test_do_switch_targets_instance_url_token_and_logs_from(monkeypatch):
    monkeypatch.setenv("RIG_SWITCH_TOKEN_TEX", "tex-token")
    posted = []

    def post(url, headers, body, timeout=15):
        posted.append((url, body, headers))
        return FakeResp(202, {"job": {"state": "ok", "lines": []}})

    get, _ = http_fake({"on_4060": "llama-qwen4"})  # status: the rig2 default
    monkeypatch.setattr(rig_switch, "http_post", post)
    monkeypatch.setattr(rig_switch, "http_get", get)
    out = rig_switch.do_switch("llama-35b", {}, who="me@x.com", inst=TEX_INST)
    assert out["job"]["state"] == "ok"
    url, body, headers = posted[0]
    assert url == "http://127.0.0.1:8606/api/switch"
    assert body == {"to": "llama-35b", "keep_default": True}
    assert headers["Authorization"] == "Bearer tex-token"
    text = open(rig_switch.log_path({}), encoding="utf-8").read()
    assert "from=llama-qwen4" in text and "to=llama-35b" in text


def test_do_switch_invalidates_catalog_cache(monkeypatch):
    monkeypatch.setenv("RIG_SWITCH_TOKEN", "t")
    get, calls = http_fake(CAT)
    monkeypatch.setattr(rig_switch, "http_post",
                        lambda *a, **k: FakeResp(202, {"job": {"state": "ok"}}))
    monkeypatch.setattr(rig_switch, "http_get", get)
    rig_switch.catalog_for(TEX_INST, {})
    assert len(calls) == 1
    rig_switch.do_switch("llama-qwen4", {}, inst=TEX_INST)
    rig_switch.catalog_for(TEX_INST, {})
    cats = [c for c in calls if c[0].endswith("/api/catalog")]
    assert len(cats) == 2  # the switch dropped the cache; next read re-fetches


# --- the hold window lives server-side, not in the app -------------------------

def test_no_client_side_hold_state():
    # Hold timing belongs to rig-switch (min_hold_s config + state file,
    # /api/status hold_until); the client only renders its 409 refusals.
    for name in ("_hold", "min_hold_seconds", "hold_message", "reset_state"):
        assert not hasattr(rig_switch, name), f"client-side hold remnant: {name}"


# --- one switch at a time ------------------------------------------------------

def test_concurrent_switch_waits_for_the_lock(monkeypatch):
    monkeypatch.setenv("RIG_SWITCH_TOKEN", "t")
    monkeypatch.setattr(rig_switch.time, "sleep", lambda s: None)
    monkeypatch.setattr(rig_switch, "http_get", fake_get_factory())

    order = []

    def post(url, headers, body, timeout=15):
        order.append(("start", body["to"]))
        order.append(("done", body["to"]))
        return FakeResp(202, {"job": {"state": "ok"}})

    monkeypatch.setattr(rig_switch, "http_post", post)

    rig_switch._switch_lock.acquire()  # pretend a switch is running
    try:
        result = {}

        def worker():
            result["out"] = rig_switch.do_switch("strata", {})

        t = threading.Thread(target=worker)
        t.start()
        time.sleep(0.3)
        assert t.is_alive() and "out" not in result  # the second switch waits
        assert rig_switch.switch_locked()
        rig_switch._switch_lock.release()
        t.join(5)
        assert not t.is_alive()
        assert result["out"]["job"]["state"] == "ok"
        assert order == [("start", "strata"), ("done", "strata")]
    finally:
        if rig_switch._switch_lock.locked():
            rig_switch._switch_lock.release()


# --- switch log -----------------------------------------------------------------

def test_switch_log_records_who_from_to_when(monkeypatch):
    monkeypatch.setenv("RIG_SWITCH_TOKEN", "t")
    monkeypatch.setattr(rig_switch, "http_post",
                        lambda *a, **k: FakeResp(202, {"job": {"state": "ok", "lines": []}}))
    monkeypatch.setattr(rig_switch, "http_get", fake_get_factory({"on_4060": "qwen"}))
    out = rig_switch.do_switch("strata", {}, who="Owner@x.com")
    assert out["job"]["state"] == "ok"
    text = open(rig_switch.log_path({}), encoding="utf-8").read()
    assert "who=Owner@x.com" in text
    assert "from=qwen" in text
    assert "to=strata" in text
    assert "result=ok" in text
    assert time.strftime("%Y-%m-%dT%H:", time.localtime()) in text  # when (today, this hour)


def test_switch_log_also_goes_to_stdout(monkeypatch, capsys):
    monkeypatch.setenv("RIG_SWITCH_TOKEN", "t")
    monkeypatch.setattr(rig_switch, "http_post",
                        lambda *a, **k: FakeResp(202, {"job": {"state": "ok"}}))
    monkeypatch.setattr(rig_switch, "http_get", fake_get_factory({"on_4060": "qwen"}))
    rig_switch.do_switch("strata", {}, who="me@x.com")
    file_text = open(rig_switch.log_path({}), encoding="utf-8").read()
    printed = capsys.readouterr().out
    line = "who=me@x.com from=qwen to=strata result=ok"
    assert line in printed   # same line in stdout
    assert line in file_text  # and in the log file


def test_switch_log_survives_unwritable_path(monkeypatch):
    monkeypatch.setenv("RIG_SWITCH_TOKEN", "t")
    monkeypatch.setenv("RIG_SWITCH_LOG", "/proc/definitely/not/writable/log")
    monkeypatch.setattr(rig_switch, "http_post",
                        lambda *a, **k: FakeResp(202, {"job": {"state": "ok"}}))
    monkeypatch.setattr(rig_switch, "http_get", fake_get_factory())
    out = rig_switch.do_switch("strata", {}, who="me@x.com")
    assert out["job"]["state"] == "ok"  # logging failure never breaks a switch