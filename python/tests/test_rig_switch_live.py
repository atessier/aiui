"""Integration tests against the mock rig-switch instances on 127.0.0.1.

Two mocks run: 8603 is the "main-rig" (test.local.toml, no [[models]] → the
server's fallback catalogue: qwen/strata/unc/images, machine name
"main-rig") and 8606 is "rig2" (the catalogue of
rig-switch's deploy/ example: three llama.cpp models, two flagged restricted, one GPU group
"all"). Nothing here touches the real rig-switch (:8093/:8098) or real systemd
units — the mocks fake the
whole machine in memory. The app-level tests run chat/app_chat.py headless
through AppTest in dev mode (the dev identity, AIUI_DEV_EMAIL).

With a catalogue answering, the sidebar is in catalog mode: the Server
dropdown lists "machine · engine" pairs and the Model dropdown the picked
machine's catalogue.

Covers:
  1. auto-switch on pick            test_auto_switch_on_pick
  2. a second pick waits            test_second_pick_waits
  3. server hold refuses the next
     pick without switching          test_hold_refuses_second_pick_untouched
     (its own mock on 8604, min_hold_s = 600)
  4. busy refusal offers the
     running model                   test_busy_refusal_shows_running_model
  4. multi-instance: RIG_SWITCHES_JSON with a per-instance token_env
     switches the rig2 mock    test_multi_instance_switches_rig2
  5. restricted hidden from non-owners — by the catalogue's restricted
     flag and by model-id patterns    test_restricted_hidden_from_non_owner
     test_restricted_visible_to_owner
  6. no force path                  test_no_force_path_in_request_or_ui

rig-switch is read from RIG_SWITCH_DIR, or ~/workspace/rig-switch.

Run:  AIUI_LIVE=1 <venv>/bin/python -m pytest python/tests/test_rig_switch_live.py -v
"""

import glob
import http.server
import inspect
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import tomllib

import pytest
import requests

import dev_local
import llm_backend
import rig_switch
from streamlit.testing.v1 import AppTest

PYDIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHAT_APP = os.path.join(PYDIR, "chat", "app_chat.py")
MOCK_DIR = os.path.abspath(os.path.expanduser(os.environ.get("RIG_SWITCH_DIR", "").strip() or "~/workspace/rig-switch"))
MOCK_SCRIPT = os.path.join(MOCK_DIR, "rig_switch.py")
MOCK_TOML = os.path.join(MOCK_DIR, "test.local.toml")
MOCK_URL = "http://127.0.0.1:8603"

# The second mock: the rig2-style catalogue, reached through its own
# token_env (never the global RIG_SWITCH_TOKEN).
MOCK_TEX_PORT = 8606
MOCK_TEX_URL = f"http://127.0.0.1:{MOCK_TEX_PORT}"
TOKEN_TEX_ENV = "RIG_SWITCH_TOKEN_TEX"

def _tex_example_toml():
    """The second machine's config in rig-switch's deploy/, as "rig2", minus the keys the mock config
    already provides: ram_rule and strata_stops_sd_image come from
    test.local.toml and min_hold_s is appended by _spawn_mock. Duplicate TOML
    keys would fail the parse and the mock would silently fall back to its
    defaults. `bind` is dropped and pinned to 127.0.0.1: the real config listens
    on 0.0.0.0 (rig2 is reached from the main rig), and a mock must never
    open a port on the LAN."""
    found = sorted(glob.glob(os.path.join(MOCK_DIR, "deploy", "*", "*.toml")))
    if not found:
        return ""                   # no rig-switch here: every test below is skipped
    with open(found[0], encoding="utf-8") as f:
        text = f.read()
    text = text.replace(tomllib.loads(text)["machine"], "rig2")
    drop = {"ram_rule", "strata_stops_sd_image", "min_hold_s", "bind"}
    keep = [ln for ln in text.splitlines()
            if ln.split("=")[0].strip() not in drop]
    return "\n".join(keep) + '\nbind = "127.0.0.1"\n'


TEX_EXTRA_TOML = _tex_example_toml()

pytestmark = [
    pytest.mark.skipif(not os.path.exists(MOCK_SCRIPT),
                       reason="rig-switch mock script not present"),
    pytest.mark.skipif(os.environ.get("AIUI_LIVE") != "1",
                       reason="set AIUI_LIVE=1 to run the live rig-switch tests"),
]


# --- the mock rig-switch instances -------------------------------------------

def _port_free(port):
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) != 0


def _spawn_mock(tmpdir, port, min_hold_s, extra_toml=""):
    """Start one mock rig-switch on a loopback port; None if it never came up."""
    os.makedirs(tmpdir, exist_ok=True)
    cfg = os.path.join(tmpdir, "config.toml")
    shutil.copy(MOCK_TOML, cfg)
    with open(cfg, "a", encoding="utf-8") as f:
        f.write(f"\nmin_hold_s = {min_hold_s}\n")  # 0 = hold off for the shared mocks
        if extra_toml:
            f.write(extra_toml)
    token = os.urandom(16).hex()
    token_file = os.path.join(tmpdir, "token")
    with open(token_file, "w", encoding="utf-8") as f:
        f.write(token + "\n")
    logf = open(os.path.join(tmpdir, "server.log"), "wb")
    proc = subprocess.Popen(
        [sys.executable, MOCK_SCRIPT, "--mock", "--port", str(port),
         "--config", cfg, "--token-file", token_file],
        stdout=logf, stderr=subprocess.STDOUT, start_new_session=True)
    url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 15
    while time.time() < deadline:
        if proc.poll() is not None:
            break
        try:
            r = requests.get(f"{url}/api/status", timeout=2,
                             headers={"Authorization": f"Bearer {token}"})
            if r.status_code == 200:
                return {"proc": proc, "token": token, "url": url, "logf": logf}
        except requests.RequestException:
            time.sleep(0.3)
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
    logf.close()
    return None


def _stop_mock(handle):
    handle["proc"].terminate()
    try:
        handle["proc"].wait(timeout=10)
    except subprocess.TimeoutExpired:
        handle["proc"].kill()
    handle["logf"].close()


@pytest.fixture(scope="module")
def mock(tmp_path_factory):
    tmp = str(tmp_path_factory.mktemp("rigswitch"))
    if not _port_free(8603):
        pytest.skip("port 8603 busy — another mock may be running")
    handle = _spawn_mock(str(tmp), 8603, 0)
    if handle is None:
        pytest.skip("mock rig-switch did not come up on 8603")
    yield {"token": handle["token"], "url": MOCK_URL}
    _stop_mock(handle)
    shutil.rmtree(tmp, ignore_errors=True)


@pytest.fixture(scope="module")
def mock_tex(tmp_path_factory):
    """The second mock: machine rig2 with a real [[models]] catalogue."""
    tmp = str(tmp_path_factory.mktemp("rigswitch-tex"))
    if not _port_free(MOCK_TEX_PORT):
        pytest.skip(f"port {MOCK_TEX_PORT} busy — another mock may be running")
    handle = _spawn_mock(tmp, MOCK_TEX_PORT, 0, extra_toml=TEX_EXTRA_TOML)
    if handle is None:
        pytest.skip(f"mock rig-switch did not come up on {MOCK_TEX_PORT}")
    yield {"token": handle["token"], "url": MOCK_TEX_URL}
    _stop_mock(handle)
    shutil.rmtree(tmp, ignore_errors=True)


@pytest.fixture
def mock_hold(tmp_path):
    """A second mock with the server-side hold window ON (min_hold_s = 600)."""
    if not _port_free(8604):
        pytest.skip("port 8604 busy — another hold mock may be running")
    handle = _spawn_mock(str(tmp_path), 8604, 600)
    if handle is None:
        pytest.skip("mock rig-switch did not come up on 8604")
    yield handle
    _stop_mock(handle)


# --- stub /v1/models backend ("rig2"-style: clean label and URL) -----------

STUB_PORT = 8605
STUB_URL = f"http://127.0.0.1:{STUB_PORT}/v1"
# The model ids themselves are what gets classified: one matches the default
# restricted patterns ("heretic"), the rest are clean.
STUB_MODELS = ["rig2-heretic-9b", "rig2-clean-8b"]


@pytest.fixture(scope="module")
def mock_stub():
    if not _port_free(STUB_PORT):
        pytest.skip(f"port {STUB_PORT} busy — cannot run the stub /v1/models")
    import http.server as _hs

    class Handler(_hs.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path.rstrip("/").endswith("/models"):
                body = json.dumps(
                    {"data": [{"id": m} for m in STUB_MODELS]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self.send_error(404)

        def log_message(self, *args):  # keep pytest output clean
            pass

    httpd = _hs.ThreadingHTTPServer(("127.0.0.1", STUB_PORT), Handler)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield STUB_URL
    httpd.shutdown()
    httpd.server_close()


# --- per-test environment -------------------------------------------------------

@pytest.fixture
def env(mock, monkeypatch, tmp_path):
    """Dev mode on; the client talks to the 8603 mock with its token."""
    monkeypatch.setenv("AIUI_DEV_LOCAL", "1")
    monkeypatch.setenv("STREAMLIT_SERVER_ADDRESS", "127.0.0.1")
    monkeypatch.setenv("RIG_SWITCH_URL", MOCK_URL)
    monkeypatch.setenv("RIG_SWITCH_TOKEN", mock["token"])
    monkeypatch.setenv("RIG_SWITCH_LOG", str(tmp_path / "rig_switch.log"))
    for var in ("K_SERVICE", "K_REVISION", "RIG_SWITCH_OWNERS", "AIUI_DEV_EMAIL",
                "RIG_SWITCH_TEST_TOKEN", "LLM_BACKENDS", "LLM_BACKENDS_JSON",
                "RIG_SWITCHES_JSON", TOKEN_TEX_ENV, "RIG_SWITCH_UNC_PATTERNS"):
        monkeypatch.delenv(var, raising=False)
    llm_backend.invalidate_all()
    rig_switch.invalidate_catalogs()
    return {"cfg": {}, "log": tmp_path / "rig_switch.log", "mp": monkeypatch,
            "token": mock["token"]}


def auth(env):
    return {"Authorization": f"Bearer {env['token']}"}


def mock_status(env):
    r = requests.get(f"{MOCK_URL}/api/status", timeout=5, headers=auth(env))
    r.raise_for_status()
    return r.json() or {}


def mock_job_state(env):
    r = requests.get(f"{MOCK_URL}/api/job", timeout=5, headers=auth(env))
    r.raise_for_status()
    return ((r.json() or {}).get("job") or {}).get("state")


def current(env):
    """What the main-rig mock runs on the 4060 right now."""
    return mock_status(env).get("on_4060")


def tex_two_instances(env, mock_tex):
    """Point the client at both mocks; rig2 authenticates via token_env."""
    env["mp"].setenv("RIG_SWITCHES_JSON", json.dumps([
        {"name": "main-rig", "url": MOCK_URL},
        {"name": "rig2", "url": MOCK_TEX_URL, "token_env": TOKEN_TEX_ENV},
    ]))
    env["mp"].setenv(TOKEN_TEX_ENV, mock_tex["token"])
    env["tex_token"] = mock_tex["token"]


def tex_status(env):
    r = requests.get(f"{MOCK_TEX_URL}/api/status", timeout=5,
                     headers={"Authorization": f"Bearer {env['tex_token']}"})
    r.raise_for_status()
    return r.json() or {}


def log_lines(env):
    path = env["log"]
    if not path.exists():
        return []
    return [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def wait_job_done(env, timeout=180):
    deadline = time.time() + timeout
    while time.time() < deadline:
        state = mock_job_state(env)
        if state not in (None, "running"):
            return state
        time.sleep(2)
    pytest.fail("the mock switch job never finished")


def run_app(env, backends=None):
    if backends is not None:
        env["mp"].setenv("LLM_BACKENDS", json.dumps(backends))
    at = AppTest.from_file(CHAT_APP)
    at.run(timeout=240)
    assert not at.exception, [e.value for e in at.exception]
    return at


def backend_picker(at):
    return next((s for s in at.selectbox if s.label == "Server"), None)


def pick_backend(at, prefix):
    sb = backend_picker(at)
    assert sb is not None, [s.label for s in at.selectbox]
    option = next((o for o in sb.options if str(o).startswith(prefix)), None)
    assert option is not None, f"no backend option starting {prefix!r}: {list(sb.options)}"
    sb.set_value(option)
    at.run(timeout=240)
    assert not at.exception, [e.value for e in at.exception]
    return at


def model_picker(at):
    return next((s for s in at.selectbox if s.label == "Model"), None)


def pick_model(at, substr):
    ms = model_picker(at)
    assert ms is not None, [s.label for s in at.selectbox]
    option = next((o for o in ms.options if substr in str(o)), None)
    assert option is not None, f"no model option containing {substr!r}: {list(ms.options)}"
    ms.set_value(option)
    at.run(timeout=240)
    assert not at.exception, [e.value for e in at.exception]
    return at


def two_targets(cur):
    """(first, second): both differ from what the mock runs; first != second."""
    first = "strata" if cur != "strata" else "qwen"
    second = "qwen" if first != "qwen" else "strata"
    return first, second


def use_two_instances(env, mock_tex):
    """Point the client at both mocks; rig2 authenticates via token_env."""
    env["mp"].setenv("RIG_SWITCHES_JSON", json.dumps([
        {"name": "main-rig", "url": MOCK_URL},
        {"name": "rig2", "url": MOCK_TEX_URL, "token_env": TOKEN_TEX_ENV},
    ]))
    env["mp"].setenv(TOKEN_TEX_ENV, mock_tex["token"])
    env["tex_token"] = mock_tex["token"]


# --- 1. auto-switch on pick (catalog mode) --------------------------------------

def test_auto_switch_on_pick(env, mock):
    before = current(env)
    t, _ = two_targets(before)  # a model the mock is NOT already running
    rows = [
        {"label": "strata-alt", "url": "http://127.0.0.1:9/v1"},
        {"label": "qwen-alt", "url": "http://127.0.0.1:9/v1"},
    ]
    at = run_app(env, backends=rows)

    # Catalog mode: the Server dropdown lists "machine · engine" pairs …
    sb = backend_picker(at)
    assert sb is not None, [s.label for s in at.selectbox]
    assert "main-rig · llama.cpp" in sb.options, sb.options
    assert "main-rig · strata" in sb.options, sb.options
    # … and the first run only records the default pick: no switch yet.
    assert current(env) == before, "loading the page must not switch the rig"

    # Picking the other engine's backend switches the machine automatically.
    at = pick_backend(at, "main-rig · strata")
    assert current(env) == "strata", (before, current(env))
    lines = log_lines(env)
    assert any("to=strata" in ln and "result=ok" in ln and "who=" + dev_local.DEFAULT_DEV_EMAIL in ln
               for ln in lines), lines
    # The success panel is shown (it survives the re-probe rerun).
    assert any("Switch to" in (s.value or "") for s in at.success), \
        [s.value for s in at.success]


# --- 2. a second pick waits -------------------------------------------------------

def test_second_pick_waits(env):
    first, second = two_targets(current(env))
    results = {}

    def do(name, target):
        results[name] = rig_switch.do_switch(target, env["cfg"], who=f"{name}@test")

    t1 = threading.Thread(target=do, args=("first", first))
    t1.start()
    time.sleep(0.5)
    assert rig_switch.switch_locked(), "the running switch must hold the lock"
    t2 = threading.Thread(target=do, args=("second", second))
    t2.start()
    t1.join(timeout=120)
    t2.join(timeout=120)
    assert not t1.is_alive() and not t2.is_alive(), "a switch hung"

    # The second caller waited for the lock, then switched: both ok.
    assert results["first"].get("job", {}).get("state") == "ok", results
    assert results["second"].get("job", {}).get("state") == "ok", results

    lines = log_lines(env)
    i_first = next(i for i, ln in enumerate(lines) if f"to={first}" in ln)
    i_second = next(i for i, ln in enumerate(lines)
                    if f"to={second}" in ln and "result=ok" in ln)
    assert i_second > i_first, lines
    assert current(env) == second, (current(env), first, second)


# --- 3. hold refusal ---------------------------------------------------------------

def test_hold_refuses_second_pick_untouched(env, mock_hold):
    """The hold is the SERVER's (min_hold_s on the 8604 mock), not a client timer."""
    url, token = mock_hold["url"], mock_hold["token"]
    hdr = {"Authorization": f"Bearer {token}"}
    env["mp"].setenv("RIG_SWITCH_URL", url)
    env["mp"].setenv("RIG_SWITCH_TOKEN", token)

    st = requests.get(f"{url}/api/status", timeout=5, headers=hdr).json() or {}
    first, second = two_targets(st.get("on_4060"))

    out = rig_switch.do_switch(first, who="holder@test")
    assert out.get("job", {}).get("state") == "ok", out

    # A second pick inside the hold window is refused by the server.
    out2 = rig_switch.do_switch(second, who="waiter@test")
    assert out2.get("code") == 409, out2
    view = out2["refused"]
    assert view["error"] == "hold", out2
    msg = view["message"]
    assert msg.startswith(f"running {first} until "), out2
    hhmm = msg.rsplit("until ", 1)[-1]
    assert len(hhmm) == 5 and hhmm[2] == ":" and hhmm[:2].isdigit(), msg
    assert view.get("running") == first, out2

    # The refusal must not switch: the hold mock still runs `first`.
    st2 = requests.get(f"{url}/api/status", timeout=5, headers=hdr).json() or {}
    assert st2.get("on_4060") == first, (st2.get("on_4060"), first, second)
    assert isinstance(st2.get("hold_until"), (int, float)) and st2["hold_until"] > 0

    lines = log_lines(env)
    assert any("who=holder@test" in ln and f"to={first}" in ln
               and "result=ok" in ln for ln in lines), lines
    assert any("who=waiter@test" in ln and f"to={second}" in ln
               and "result=refused:hold" in ln for ln in lines), lines


# --- 4. busy refusal shows the running model ----------------------------------------

def test_busy_refusal_shows_running_model(env):
    target, _ = two_targets(current(env))

    # Start a switch behind the client's back so its job is running …
    r = requests.post(f"{MOCK_URL}/api/switch", timeout=10, headers=auth(env),
                      json={"to": target, "keep_default": True})
    assert r.status_code == 202, (r.status_code, r.text[:200])
    try:
        # … then the client's switch is refused, offering the running model.
        out = rig_switch.do_switch(target, env["cfg"], who="busy@test")
        assert out.get("code") == 409, out
        assert out["refused"]["error"] == "job_running", out
        assert out["refused"].get("message"), out
        assert "running" in out, out
        assert out["running"] in ("qwen", "strata", "unc", "none", "both", None), out

        lines = log_lines(env)
        assert any("who=busy@test" in ln and f"to={target}" in ln
                   and "result=refused:job_running" in ln for ln in lines), lines
    finally:
        wait_job_done(env)


# --- 4. multi-instance: the rig2 catalogue with its own token -------------------

def test_multi_instance_switches_rig2(env, mock, mock_tex):
    rig_switch.invalidate_catalogs()
    tex_two_instances(env, mock_tex)
    rows = [{"label": "unreachable", "url": "http://127.0.0.1:9/v1"}]
    at = run_app(env, backends=rows)

    # Both machines show up as backend pairs …
    sb = backend_picker(at)
    assert sb is not None, [s.label for s in at.selectbox]
    assert "main-rig · llama.cpp" in sb.options, sb.options
    assert "rig2 · llama.cpp" in sb.options, sb.options
    # … and the rig2 catalogue is readable with the instance's token.
    cat = requests.get(f"{MOCK_TEX_URL}/api/catalog", timeout=5,
                       headers={"Authorization": f"Bearer {mock_tex['token']}"})
    cat = cat.json() or {}
    assert cat.get("machine") == "rig2", cat
    assert {m["id"] for m in cat.get("models", [])} == \
        {"llama-qwen4", "llama-restricted", "llama-35b"}, cat

    # The rig2 mock runs nothing yet; picking its pair switches it —
    # and leaves the main-rig mock alone.
    main_before = current(env)
    assert tex_status(env).get("on_4060") in (None, "none"), tex_status(env)
    at = pick_backend(at, "rig2")
    assert tex_status(env).get("on_4060") == "llama-qwen4", tex_status(env)
    assert current(env) == main_before, "the main rig must not switch"
    lines = log_lines(env)
    assert any("to=llama-qwen4" in ln and "result=ok" in ln
               and "who=" + dev_local.DEFAULT_DEV_EMAIL in ln for ln in lines), lines


# --- 5. restricted visibility (catalogue flag + model-id patterns) -------------------

UNC_ROWS = [
    # rig2-style: clean label AND clean url — but /v1/models serves a
    # model id matching the restricted patterns ("heretic").
    {"label": "rig2", "url": STUB_URL},
    {"label": "strata-alt", "url": "http://127.0.0.1:9/v1"},  # unreachable, kept
]


def test_restricted_hidden_from_non_owner(env, mock, mock_tex, mock_stub):
    tex_two_instances(env, mock_tex)
    at = run_app(env, backends=UNC_ROWS)

    # main-rig · llama.cpp: the catalogue's "unc" entry is hidden from a
    # non-owner even though its label looks clean ("Qwen4").
    ms = model_picker(at)
    assert ms is not None, [s.label for s in at.selectbox]
    assert not any("(unc)" in str(o) for o in ms.options), ms.options
    assert any("(qwen)" in str(o) for o in ms.options), ms.options

    # rig2 · llama.cpp: both entries flagged restricted in the catalogue
    # are hidden — llama-35b by its catalogue flag (its id matches no pattern);
    # the clean one stays. (The mock already runs llama-qwen4 from the
    # multi-instance test, so this pick switches nothing.)
    at = pick_backend(at, "rig2")
    ms = model_picker(at)
    assert not any("llama-restricted" in str(o) for o in ms.options), ms.options
    assert not any("llama-35b" in str(o) for o in ms.options), ms.options
    assert any("llama-qwen4" in str(o) for o in ms.options), ms.options

    # Rendering alone never switches.
    assert all("result=ok" not in ln for ln in log_lines(env)), log_lines(env)


def test_restricted_visible_to_owner(env, mock, mock_tex, mock_stub):
    tex_two_instances(env, mock_tex)
    env["mp"].setenv("RIG_SWITCH_OWNERS", dev_local.DEFAULT_DEV_EMAIL)
    at = run_app(env, backends=UNC_ROWS)

    # The owner sees the restricted catalogue entries on both machines …
    ms = model_picker(at)
    assert any("(unc)" in str(o) for o in ms.options), ms.options
    at = pick_backend(at, "rig2")
    ms = model_picker(at)
    assert any("llama-restricted" in str(o) for o in ms.options), ms.options
    assert any("llama-35b" in str(o) for o in ms.options), ms.options


# --- 6. no force path ------------------------------------------------------------------

def test_no_force_path_in_request_or_ui():
    sig = inspect.signature(rig_switch.do_switch)
    assert "force" not in sig.parameters, sig
    app_src = open(CHAT_APP, encoding="utf-8").read()
    assert "switch anyway" not in app_src.lower(), "the force/override button is back"
    # No rig-switch call may carry a force argument (the unrelated backend
    # re-probe `force=` is fine).
    assert not re.search(r"rig_switch\.\w+\([^)]*force", app_src), "force reaches rig-switch"
    assert not re.search(r"_run_rig_switch\([^)]*force", app_src), "force reaches the switch"


def test_switch_request_body_has_no_force(env, mock):
    captured = {}
    real_post = rig_switch.http_post

    def spy(url, headers, body, timeout=15):
        captured["body"] = body
        return real_post(url, headers, body, timeout=timeout)

    rig_switch.http_post = spy
    try:
        target, _ = two_targets(current(env))
        out = rig_switch.do_switch(target, env["cfg"], who="body@test")
        assert out.get("job", {}).get("state") == "ok", out
    finally:
        rig_switch.http_post = real_post

    body = captured.get("body")
    assert body is not None, "do_switch never posted"
    assert set(body) == {"to", "keep_default"}, body
    assert body["keep_default"] is True, body
    assert "force" not in body, body