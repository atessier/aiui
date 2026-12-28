"""A tab nobody uses leaves the app, and Continue brings it back.

The browser half (idle.js) runs in node: its rules as plain functions, and the
whole script against a stub page with a hand-moved clock. The server half runs
through AppTest with the counting Firestore fake. No real browser here.

    .venv/bin/python -m pytest python/tests/test_idle.py -q
"""
import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

PY = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PY))

import idle                 # noqa: E402
import session_store        # noqa: E402
from test_gateway_mode import gateway  # noqa: E402,F401  (fixture re-export)
from test_session_cache import fs      # noqa: E402,F401  (fixture re-export)
from conftest import plain  # noqa: E402
from test_keys_page import admin, store  # noqa: E402,F401  (fixture re-export)

USER = "dev@example.invalid"
CHAT = "aiui_chat_sessions"
needs_node = pytest.mark.skipif(not shutil.which("node"), reason="needs node")


# --- the config value ---------------------------------------------------------

@pytest.mark.parametrize("raw, minutes", [
    (None, 20), ("", 20), ("  ", 20), ("5", 5), ("0.5", 0.5), ("0", 0),
    ("-3", 0), ("soon", 20), ("nan", 20), ("inf", 20)])
def test_idle_minutes(monkeypatch, raw, minutes):
    if raw is None:
        monkeypatch.delenv("AIUI_IDLE_MINUTES", raising=False)
    else:
        monkeypatch.setenv("AIUI_IDLE_MINUTES", raw)
    assert idle.idle_minutes() == minutes


# --- the timer (idle.js in node) ----------------------------------------------

# A stub page: `run(ms)` moves the clock and fires the timers that fall due.
STUB = """
let now = 0, timers = [], scriptState = "notRunning", box = {value: "", disabled: false};
const store = {}, handlers = {}, left = [];
Date.now = () => now;
globalThis.setInterval = (fn, ms) => { timers.push({fn, ms, at: now + ms}); return timers.at(-1); };
globalThis.clearInterval = (t) => { timers = timers.filter((x) => x !== t); };
const on = (n, f) => { handlers[n] = f; };
globalThis.window = {addEventListener: on};
globalThis.HTMLTextAreaElement = class { set value(v) { box.value = v; } get value() { return box.value; } };
globalThis.document = {hidden: false, addEventListener: on,
  querySelector: (s) => s.includes("stApp") ? {getAttribute: () => scriptState} : box};
box.dispatchEvent = () => {};
globalThis.sessionStorage = {getItem: (k) => store[k] ?? null,
  setItem: (k, v) => { store[k] = v; }, removeItem: (k) => { delete store[k]; }};
globalThis.location = {pathname: "/chat", replace: (u) => left.push(u)};
let served = '<meta content="paused">';
globalThis.fetch = async () => ({ok: true, text: async () => served});
const flush = () => new Promise((r) => setImmediate(r));
async function run(ms) {
  for (const end = now + ms; now < end;) {
    now += 1000;
    for (const t of [...timers]) if (t.at <= now) { t.at = now + t.ms; t.fn(); }
    await flush();
  }
}
const MIN = 60000;
globalThis.getComputedStyle = () => ({backgroundColor: "rgb(255, 255, 255)"});
const data = {limitMs: 20 * MIN, canPause: true, session: "abc123", admin: false};
"""


def node(tmp_path, body):
    """Run `body` after idle.js is loaded as `m`; what it passes to out()."""
    mod = tmp_path / "idle.mjs"
    mod.write_text((PY / "idle.js").read_text(encoding="utf-8"), encoding="utf-8")
    main = tmp_path / "main.mjs"
    main.write_text(f"import * as m from './idle.mjs';\nconst out = (v) => "
                    f"console.log(JSON.stringify(v));\n{STUB}\n{body}", encoding="utf-8")
    done = subprocess.run(["node", str(main)], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@needs_node
def test_it_pauses_after_the_limit_and_not_before(tmp_path):
    before, after = node(tmp_path, """
        m.default({data}); await run(19.5 * MIN); const before = [...left];
        await run(MIN); out([before, left]);""")
    assert before == []
    assert after == ["/app/static/paused.html?minutes=20&to=%2Fchat%3Fresume%3Dabc123"]


@needs_node
def test_a_user_action_starts_the_wait_again(tmp_path):
    assert node(tmp_path, """
        m.default({data}); await run(15 * MIN); handlers.keydown();
        await run(19 * MIN); const a = left.length; await run(2 * MIN);
        out([a, left.length]);""") == [0, 1]


@needs_node
def test_a_streaming_reply_is_never_idle(tmp_path):
    """Three limits long, and the full wait only starts when it ends. A state
    this script does not know, or cannot find, counts as streaming."""
    assert node(tmp_path, """
        m.default({data}); scriptState = "running"; await run(60 * MIN);
        const during = left.length; scriptState = "notRunning";
        await run(19 * MIN); const soon = left.length; await run(2 * MIN);
        out([during, soon, left.length,
             ["running", "rerunRequested", null, "new"].map(m.isBusy)]);
        """) == [0, 0, 1, [True] * 4]


@needs_node
def test_a_hidden_tab_is_idle(tmp_path):
    assert node(tmp_path, """
        m.default({data}); document.hidden = true; handlers.visibilitychange();
        for (let i = 0; i < 21; i++) { handlers.pointermove(); await run(MIN); }
        out(left.length);""") == 1


@needs_node
def test_coming_back_to_the_tab_is_an_action_unless_time_ran_out(tmp_path):
    assert node(tmp_path, """
        m.default({data}); await run(15 * MIN);
        await handlers.visibilitychange(); await run(19 * MIN); const early = left.length;
        now += 60 * MIN;                    // the computer slept: no timer ran
        await handlers.visibilitychange(); out([early, left.length]);""") == [0, 1]


@needs_node
def test_off_unsaved_or_no_paused_page_means_no_pause(tmp_path):
    assert node(tmp_path, """
        m.default({data: {...data, canPause: false}}); await run(60 * MIN);
        const unsaved = left.length;
        served = "<html>the app itself</html>"; m.default({data});
        await run(5 * MIN); const missing = left.length;
        served = '<meta content="paused">'; await run(MIN);
        out([unsaved, missing, left.length,
             m.check({now: 1e9, lastAction: 0, limitMs: 0, canPause: true,
                      scriptState: "notRunning"}).pause]);""") == [0, 0, 1, False]


@needs_node
def test_the_draft_survives_the_pause(tmp_path):
    saved, back, kept = node(tmp_path, """
        box.value = "half a question"; m.default({data}); await run(21 * MIN);
        const saved = JSON.parse(store.aiui_draft);
        box.value = ""; delete window.__aiuiIdle; timers = [];   // the page loads anew
        m.default({data}); await run(2000);
        out([saved, box.value, "aiui_draft" in store]);""")
    assert saved == {"path": "/chat", "text": "half a question"}
    assert back == "half a question" and kept is False


def test_streamlit_still_has_the_hooks_idle_js_reads():
    """Both are Streamlit's own markup: an upgrade that renames either would
    silently stop the pause, or lose the draft."""
    import streamlit
    js = "".join(p.read_text(encoding="utf-8") for p in
                 (Path(streamlit.__file__).parent / "static/static/js").glob("*.js"))
    for hook in ("data-test-script-state", "stChatInputTextArea", "notRunning"):
        assert hook in js


def test_the_paused_page_holds_no_connection():
    html = (PY / "static" / "paused.html").read_text(encoding="utf-8")
    assert 'content="paused"' in html        # what idle.js looks for
    for word in ("WebSocket", "setInterval", "EventSource", "src=", "Storage"):
        assert word not in html


def test_the_paused_page_has_the_apps_look():
    """Its own copy of the theme: the same colours, and fonts that are there."""
    import re
    import tomllib
    html = (PY / "static" / "paused.html").read_text(encoding="utf-8")
    theme = tomllib.loads((PY / ".streamlit" / "config.toml").read_text())["theme"]
    for colour in (theme["backgroundColor"], theme["textColor"], theme["primaryColor"],
                   theme["sidebar"]["backgroundColor"], theme["sidebar"]["borderColor"]):
        assert colour in html, colour
    files = re.findall(r'(?:url\(|href=)"([^"]+)"', html)
    assert len(files) == 3 and all((PY / "static" / f).is_file() for f in files), files
    assert "http" not in html.split("<script")[0]
    # one theme, the app's, whatever the system prefers
    assert theme["base"] == "dark" and "color-scheme: dark" in html
    assert "prefers-color-scheme" not in html


def test_the_paused_page_and_its_files_are_served():
    """By Streamlit itself, at the address idle.js goes to."""
    import re
    import socket
    import time
    import urllib.request
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = subprocess.Popen(
        [sys.executable, "-m", "streamlit", "run", "hub.py", "--server.headless=true",
         "--server.address=127.0.0.1", f"--server.port={port}",
         "--browser.gatherUsageStats=false"],
        cwd=PY, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def get(path):
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as r:
            return r.status, r.headers.get_content_type(), r.read()
    try:
        for _ in range(100):
            try:
                get("/_stcore/health")
                break
            except OSError:
                time.sleep(0.2)
        status, kind, body = get("/app/static/paused.html")
        assert (status, kind) == (200, "text/html") and b'content="paused"' in body
        kinds = [get(f"/app/static/{f}")[1]
                 for f in re.findall(r'(?:url\(|href=)"([^"]+)"', body.decode())]
        assert sorted(kinds) == ["font/woff2", "font/woff2", "image/svg+xml"]
    finally:
        server.terminate()
        server.wait(10)


PAUSED_STUB = """
const card = {kids: [], replaceChildren(...k) { this.kids = k; }};
Object.assign(document, {createElement: () => ({}), getElementById: () => card});
globalThis.setTimeout = (fn, ms) => { const t = setInterval(() => { clearInterval(t); fn(); }, ms); };
let answer = () => "ok", asked = [];
globalThis.fetch = async (u, o) => { asked.push([now, u]);
  const text = await answer(o.signal); return {ok: text !== "503", text: async () => text}; };
AbortSignal.timeout = (ms) => ({after: (fn) => setTimeout(fn, ms)});
location.origin = "https://aiui.example";
location.search = "?minutes=20&to=%2Fchat%3Fresume%3Dabc123";
const fire = (type, more) =>
  handlers[type]?.({type, isTrusted: true, screenX: 0, screenY: 0, ...more});
"""


def paused(tmp_path, body, before=""):
    """`body` after the paused page has started; `before` sets the scene."""
    html = (PY / "static" / "paused.html").read_text(encoding="utf-8")
    script = html.split('<script type="module">')[1].split("</script>")[0]
    main = tmp_path / "paused.mjs"
    main.write_text("const out = (v) => console.log(JSON.stringify(v));\n"
                    f"{STUB}\n{PAUSED_STUB}\n{before}\n"
                    # its own scope, as in the browser; the rules handed out
                    f"const {{message, safeTarget}} = (() => {{\n{script}\n"
                    f"return {{message, safeTarget}}; }})();\n{body}", encoding="utf-8")
    done = subprocess.run(["node", str(main)], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@needs_node
def test_the_paused_page_says_so_and_waits(tmp_path):
    text, left, other = paused(tmp_path, """
        await run(60 * MIN);
        out([card.textContent, [...left, ...asked],
             ["1", "0.5", null].map((n) => message(n).split(" without")[0])]);""")
    assert text == ("Paused after 20 minutes without activity — move the mouse or press "
                    "any key to continue. Your chat is saved.")
    assert left == []
    assert other == ["Paused after 1 minute", "Paused after 0.5 minutes",
                     "Paused after some time"]


@needs_node
def test_only_a_real_gesture_resumes(tmp_path):
    none, text, spin, left = paused(tmp_path, """
        fire("focus"); fire("visibilitychange");
        fire("pointermove", {screenX: 500});       // the page appeared under it
        fire("pointermove", {screenX: 502});
        fire("visibilitychange");                  // away, and back elsewhere
        fire("pointermove", {screenX: 900});
        for (const key of ["Control", "Alt", "Shift", "Meta"]) fire("keydown", {key});
        fire("wheel", {isTrusted: false});
        document.hidden = true; fire("wheel"); document.hidden = false;
        await run(5000); const none = left.length + asked.length;
        fire("pointermove", {screenX: 910});
        fire("keydown", {key: "a"});               // already on its way: once
        await run(5000);
        out([none, card.kids[1], card.kids[0].className, left]);""")
    assert none == 0
    assert (text, spin) == ("Reconnecting…", "spin")
    assert left == ["/chat?resume=abc123"]


@needs_node
@pytest.mark.parametrize("name", ["keydown", "pointerdown", "wheel", "touchstart"])
def test_each_gesture_resumes(tmp_path, name):
    assert paused(tmp_path, f"""
        fire("{name}", {{key: "a"}}); await run(1000); out(left.length);""") == 1


@needs_node
def test_it_waits_for_a_healthy_server_before_leaving(tmp_path):
    """Down, then answering something else, then up: one question every 2 s,
    "Reconnecting…" all the while, and only then the app."""
    early, text, asked, left = paused(tmp_path, """
        answer = () => { if (now < 6000) throw Error("down");
                         return now < 10000 ? "503" : now < 14000 ? "<html>" : "ok"; };
        fire("keydown", {key: "a"}); await flush(); await run(13000);
        const early = left.length, text = card.kids[1];
        await run(60000); out([early, text, asked, left]);""")
    assert early == 0 and text == "Reconnecting…"
    assert asked == [[t, "/_stcore/health"] for t in range(0, 15000, 2000)]
    assert left == ["/chat?resume=abc123"]


@needs_node
@pytest.mark.parametrize("answer", [
    '() => { throw Error("down"); }',
    '(signal) => new Promise((_, no) => signal.after(() => no(Error("timeout"))))'],
    ids=["refused", "held open"])
def test_after_a_minute_it_goes_anyway(tmp_path, answer):
    before, after = paused(tmp_path, f"""
        answer = {answer};
        fire("wheel"); await run(59000); const before = left.length;
        await run(4000); out([before, left]);""")
    assert before == 0 and after == ["/chat?resume=abc123"]


@needs_node
def test_the_paused_page_follows_no_other_site(tmp_path):
    assert paused(tmp_path, """
        out(["https://evil.example/x", "//evil.example", "javascript:alert(1)", null,
             "/search?resume=a&admin=1", "/..//evil.example"]
            .map((t) => safeTarget(t, location.origin)));""") == [
        "/", "/", "/", "/", "/search?resume=a&admin=1", "/evil.example"]


@needs_node
def test_only_the_draft_is_stored(tmp_path):
    assert node(tmp_path, """
        box.value = "half a question"; m.default({data}); await run(21 * MIN);
        out([left.length, Object.keys(store)]);""") == [1, ["aiui_draft"]]


# --- the server half ------------------------------------------------------------

TURNS = [{"role": "user", "content": "an old question"},
         {"role": "assistant", "content": "an old answer"}]


@pytest.fixture
def hub(fs, gateway, monkeypatch):  # noqa: F811
    """`hub(**query)` opens the chat page as the hub does; `.sent` is the data
    the browser script was handed on the last run."""
    import streamlit as st
    from streamlit.testing.v1 import AppTest
    monkeypatch.setenv("AIUI_MCP_URL", "http://127.0.0.1:9")
    sent = []
    monkeypatch.setattr(st.components.v2, "component",
                        lambda name, **k: lambda key, data, **kw:
                        sent.append(data) if name == "aiui_idle" else None)   # not chat_nav.py's
    real = st.get_option
    monkeypatch.setattr(st, "get_option", lambda o:
                        True if o == "server.enableStaticServing" else real(o))

    def open_(**query):
        at = AppTest.from_string(
            f"import runpy, sys\nsys.path.insert(0, {str(PY)!r})\nimport idle\n"
            "idle.restore_mode()\nwith idle.watch():\n"
            f"    runpy.run_path({str(PY / 'chat' / 'app_chat.py')!r})\n",
            default_timeout=60)
        for k, v in query.items():
            at.query_params[k] = v
        at.run()
        assert not at.exception, [e.value for e in at.exception]
        return at
    return SimpleNamespace(open=open_, sent=sent, fs=fs)


def shown(at):
    return " ".join(m.value for m in at.markdown)


def test_continue_reopens_the_same_chat(hub):
    hub.fs.seed_chat("chat", "abc123", USER, "My chat", messages=TURNS, updated_at="2026-12-25T00:00:00+00:00")
    at = hub.open(resume="abc123")
    assert "an old answer" in shown(at)
    assert at.session_state["chat_session_id"] == "abc123"
    assert at.session_state["chat_name"] == "My chat"
    assert "resume" not in at.query_params
    assert hub.sent[-1] == {"limitMs": 20 * 60_000, "canPause": True,
                            "session": "abc123", "admin": False}
    # reopening is not a change: the stored chat keeps its place in the list
    assert hub.fs.docs[CHAT]["abc123"]["updated_at"] == "2026-12-25T00:00:00+00:00"


def test_a_resume_link_never_opens_somebody_elses_chat(hub):
    hub.fs.seed_chat("chat", "abc123", "other@example.invalid", "Theirs", messages=TURNS, updated_at="")
    at = hub.open(resume="abc123")
    assert "an old answer" not in shown(at)
    assert at.session_state["chat_messages"] == []


def test_the_admin_mark_grants_nothing(monkeypatch, hub):
    import ui_mode
    at = hub.open(admin="1")
    assert at.session_state[ui_mode.MODE_KEY] is True      # dev mode may toggle
    monkeypatch.delenv("AIUI_DEV_LOCAL")
    monkeypatch.delenv("AIUI_OWNERS", raising=False)
    assert not ui_mode.may_toggle("visitor@example.invalid")


def test_a_question_whose_reply_failed_is_stored_before_a_pause(hub):
    at = hub.open()
    assert hub.sent[-1]["canPause"] is True and hub.sent[-1]["session"] is None
    at.session_state["chat_messages"] = TURNS[:1]
    at.session_state["chat_session_id"] = "new1"
    at.run()
    assert plain(hub.fs.docs, "chat", "new1")["messages"] == TURNS[:1]
    assert hub.sent[-1]["canPause"] is True and hub.sent[-1]["session"] == "new1"


def test_a_chat_that_cannot_be_stored_is_never_paused(hub, monkeypatch):
    at = hub.open()

    def down(*a, **k):
        raise RuntimeError("store down")
    monkeypatch.setattr(session_store, "save_session", down)
    at.session_state["chat_messages"] = TURNS
    at.session_state["chat_session_id"] = "new1"
    at.run()
    assert hub.sent[-1]["canPause"] is False


def test_zero_minutes_mounts_nothing(hub, monkeypatch):
    monkeypatch.setenv("AIUI_IDLE_MINUTES", "0")
    hub.open()
    assert hub.sent == []


def test_a_page_that_stops_is_watched_too(monkeypatch):
    from streamlit.testing.v1 import AppTest
    mounts = []
    monkeypatch.setattr(idle, "_mount", lambda: mounts.append(1))
    head = f"import sys\nsys.path.insert(0, {str(PY)!r})\nimport idle, streamlit as st\n"
    AppTest.from_string(head + "with idle.watch(only_if_stopped=True):\n    st.stop()\n").run()
    assert mounts == [1]
    AppTest.from_string(head + "with idle.watch(only_if_stopped=True):\n    pass\n").run()
    assert mounts == [1]


def test_the_real_component_mounts(monkeypatch):
    """The other tests replace the component; this one lets Streamlit take
    idle.js and the data for real."""
    import streamlit as st
    from streamlit.testing.v1 import AppTest
    real, asked = st.get_option, []
    monkeypatch.setattr(st, "get_option", lambda o: (asked.append(o) or True)
                        if o == "server.enableStaticServing" else real(o))
    at = AppTest.from_string(f"import sys\nsys.path.insert(0, {str(PY)!r})\n"
                             "import idle\nwith idle.watch():\n    pass\n").run()
    assert asked and not at.exception, [e.value for e in at.exception]
    assert "bidi_component" in [e.type for e in at.main]


# --- a new API key on screen ------------------------------------------------------

def test_a_new_api_key_on_screen_is_never_paused(admin, monkeypatch):  # noqa: F811
    """The key cannot be shown again, so no run may pause until the user has
    said it is saved."""
    import streamlit as st
    from streamlit.testing.v1 import AppTest
    sent = []
    monkeypatch.setattr(st.components.v2, "component",
                        lambda name, js: lambda key, data: sent.append(data))
    real = st.get_option
    monkeypatch.setattr(st, "get_option", lambda o:
                        True if o == "server.enableStaticServing" else real(o))
    at = AppTest.from_string(
        f"import runpy, sys\nsys.path.insert(0, {str(PY)!r})\nimport idle\n"
        "with idle.watch():\n"
        f"    runpy.run_path({str(PY / 'account' / 'app_account.py')!r})\n",
        default_timeout=60).run()
    assert not at.exception, [e.value for e in at.exception]
    assert sent[-1]["canPause"] is True

    next(b for b in at.button if b.label == "Create key").click()
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert len(at.code) == 3                      # the key and its two snippets
    assert sent[-1]["canPause"] is False

    at.run()
    assert len(at.code) == 3
    assert sent[-1]["canPause"] is False

    next(b for b in at.button if b.label == "I've saved it").click()
    at.run()
    assert not at.code
    assert sent[-1]["canPause"] is True


def test_an_unsaved_key_blocks_the_pause_on_the_other_pages_too(admin, monkeypatch):  # noqa: F811
    """A pause ends the session, and the key waiting on the Account page with it."""
    import streamlit as st
    from streamlit.testing.v1 import AppTest
    sent = []
    monkeypatch.setattr(st.components.v2, "component",
                        lambda name, js: lambda key, data: sent.append(data))
    real = st.get_option
    monkeypatch.setattr(st, "get_option", lambda o:
                        True if o == "server.enableStaticServing" else real(o))
    at = AppTest.from_file(str(PY / "hub.py"), default_timeout=60)     # the home page
    at.run()
    assert sent[-1]["canPause"] is True
    at.session_state["keys_unsaved"] = [{"id": "brg_x", "key": "not-real", "subject": "a@b.c"}]
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert sent[-1]["canPause"] is False
