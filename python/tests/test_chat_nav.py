"""What the Chat page needs from the browser (chat_nav.py, chat_nav.js). The browser half
runs in node on a stub page; the page itself runs in AppTest with a mock gateway. How it
looks and scrolls is measured in a real browser and is in results.md."""
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from test_user_picker import REPLY, gateway_env, mock, user_page       # noqa: F401

PY = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PY))

import streamlit as st                          # noqa: E402

CSS = re.sub(r"/\*.*?\*/", "", (PY / "static" / "theme.css").read_text(), flags=re.S)
needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

# As little of a page as the script touches. `timers` are run by hand.
STUB = """
const timers = [], on = {}, clipboard = [], old = [];
let refuse = false, oldWorks = true;
globalThis.window = globalThis;
globalThis.addEventListener = () => {};
globalThis.requestAnimationFrame = (f) => f();
globalThis.MutationObserver = class { observe() {} };
globalThis.setTimeout = (fn, ms, ...a) => timers.push(() => fn(...a));
globalThis.clearTimeout = () => {};
const set = (o, k, v) => Object.defineProperty(globalThis, k, {value: v, configurable: true, writable: true});
set(0, "navigator", {clipboard: {writeText: async (t) => {
  if (refuse) throw new Error("no"); clipboard.push(t); }}});
class El {
  constructor(tag) { this.tag = tag; this.kids = []; this.style = {}; this.on = {}; this.attrs = {}; }
  append(e) { this.kids.push(e); }
  remove() {} select() { old.push(this.value); } focus() {}
  setAttribute(k, v) { this.attrs[k] = v; }
  addEventListener(n, f) { this.on[n] = f; }
  querySelector(s) { return this.kids.find((k) => "." + k.className === s) || null; }
}
set(0, "document", {createElement: (t) => new El(t), body: new El("body"), activeElement: null,
  execCommand: () => { if (!oldWorks) throw new Error("no"); return true; },
  addEventListener: (n, f) => { on[n] = f; }});
const parentElement = new El("div");
"""


def node(tmp_path, body):
    """Run `body` with chat_nav.js loaded as `m`; what it passes to out()."""
    (tmp_path / "nav.mjs").write_text((PY / "chat_nav.js").read_text(encoding="utf-8"), encoding="utf-8")
    main = tmp_path / "main.mjs"
    main.write_text("import * as m from './nav.mjs';\nconst out = (v) => console.log(JSON.stringify(v));\n"
                    f"{STUB}\n{body}", encoding="utf-8")
    done = subprocess.run(["node", str(main)], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


# --- the copy button ------------------------------------------------------------

@needs_node
def test_a_tap_copies_the_markdown_and_says_so_for_a_moment(tmp_path):
    text = "## A\n\n- **b** & <c>\n"
    copied, during, after, buttons = node(tmp_path, f"""
        m.default({{data: {{copy: "old"}}, parentElement}});
        m.default({{data: {{copy: {json.dumps(text)}}}, parentElement}});      // the message changed
        const b = parentElement.kids[0]; await b.on.click();
        const during = b.innerHTML; timers.at(-1)();
        out([clipboard, during, b.innerHTML, parentElement.kids.length]);""")
    assert copied == [text] and buttons == 1
    assert "Copied" in during and "Copied" not in after and "<svg" in after


@needs_node
@pytest.mark.parametrize("how", ["refuse = true;", "navigator.clipboard = undefined;"])
def test_without_the_clipboard_api_the_old_way(tmp_path, how):
    assert node(tmp_path, how + " out([await m.copy('x'), clipboard, old]);") == [True, [], ["x"]]


@needs_node
def test_it_never_says_copied_when_it_is_not(tmp_path):
    said = node(tmp_path, """refuse = true; oldWorks = false;
        m.default({data: {copy: "x"}, parentElement});
        const b = parentElement.kids[0]; await b.on.click(); out(b.innerHTML);""")
    assert "Not copied" in said


@pytest.fixture
def mounts(monkeypatch):
    """What the page hands to the browser, by key: the last run's."""
    sent = {}
    monkeypatch.setattr(st.components.v2, "component", lambda name, **k: lambda key, data=None, **kw:
                        sent.__setitem__(key, data))
    return sent


def test_each_message_with_text_has_its_own_text(gateway_env, mock, mounts):      # noqa: F811
    at = user_page(mock, gateway_env)
    at.session_state["chat_messages"] = [
        {"role": "user", "content": "**q**"},
        {"role": "assistant", "content": "# a\n\n- b", "answered_by": "CA-1", "answered_model": "M"},
        {"role": "user", "content": ""}]                # a file alone
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert {k: v for k, v in mounts.items() if k.startswith("aiui_copy_")} == {
        "aiui_copy_0": {"copy": "**q**"}, "aiui_copy_1": {"copy": "# a\n\n- b"}}
    assert "CA-1 · M" in [c.value for c in at.main.caption]


def test_a_new_turn_has_them_at_once(gateway_env, mock, mounts):                  # noqa: F811
    at = user_page(mock, gateway_env)
    at.chat_input[0].set_value("hello").run()
    assert not at.exception, [e.value for e in at.exception]
    assert mounts["aiui_copy_0"] == {"copy": "hello"}
    assert mounts["aiui_copy_1"]["copy"].strip() == REPLY


def test_the_real_component_mounts(gateway_env, mock):                            # noqa: F811
    at = user_page(mock, gateway_env)
    at.session_state["chat_messages"] = [{"role": "user", "content": "q"}]
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert at.main.get("bidi_component")


# --- Ctrl+A ----------------------------------------------------------------------

SELECT = """
const said = [];
const at = (msg, more = {}) => ({nodeType: 1, closest: () => msg, matches: () => false, ...more});
const A = {querySelector: () => "text A"}, B = {querySelector: () => null};
const press = (anchor, focus, active, key = {}, target = at(null)) => {
  let stopped = false; said.length = 0;
  document.activeElement = active;
  window.getSelection = () => ({anchorNode: anchor, focusNode: focus,
    isCollapsed: anchor === focus, selectAllChildren: (e) => said.push(e === B ? "B" : e)});
  m.selectAll({key: "a", ctrlKey: true, target, preventDefault: () => { stopped = true; }, ...key});
  return [stopped, ...said];
};
const a = at(A), a2 = {nodeType: 3, parentElement: at(A)}, b = at(B), none = at(null);
"""


@needs_node
@pytest.mark.parametrize("what, want", [
    ("press(a, a, none)", [True, "text A"]),                    # a click in a message
    ("press(a, a2, none)", [True, "text A"]),                   # a part of it is selected
    ("press(a, a, none, {ctrlKey: false, metaKey: true})", [True, "text A"]),
    ("press(a, a, none, {key: 'A'})", [True, "text A"]),        # caps lock
    ("press(null, null, b)", [True, "B"]),                      # the focus; no text of its own
    ("press(a, a, b)", [True, "B"]),                            # the focus is newer than the click
    ("press(a, b, none)", [False]),                             # two messages
    ("press(none, none, none)", [False]),                       # elsewhere
    ("press(null, null, null)", [False]),
    ("press(a, a, none, {ctrlKey: false})", [False]),           # a plain "a"
    ("press(a, a, none, {shiftKey: true})", [False]),
    ("press(a, a, none, {key: 'c'})", [False]),
    ("press(a, a, a, {}, at(A, {matches: () => true}))", [False]),      # typing in a box
])
def test_select_all_stays_in_one_message(tmp_path, what, want):
    assert node(tmp_path, f"{SELECT} out({what});") == want


@needs_node
def test_it_listens_once(tmp_path):
    assert node(tmp_path, """let n = 0; const add = document.addEventListener;
        document.addEventListener = (k, f) => { n += k === "keydown"; add(k, f); };
        for (const copy of ["a", "b"]) m.default({data: {copy}, parentElement: new El("div")});
        out([n, on.keydown === m.selectAll]);""") == [1, True]


# --- the arrow -------------------------------------------------------------------

# A page 1000 px high in a window of 400, over an input that starts at 400: the last
# message ends 20 px before the page does. `sent` is where it was told to scroll.
PAGE = """
const sent = []; let running = false;
const page = {scrollTop: 0, scrollHeight: 1000, clientHeight: 400, parentElement: null,
  scrollTo: ({top, behavior}) => sent.push([top, behavior])};
const last = {parentElement: page, getBoundingClientRect: () =>
  ({bottom: page.scrollHeight - 20 - page.scrollTop})};
let messages = [last];
document.querySelectorAll = () => messages;
document.querySelector = (s) => s.includes("stBottom") ? {getBoundingClientRect: () => ({top: 400})}
  : {getAttribute: () => running ? "running" : "notRunning"};
globalThis.getComputedStyle = () => ({overflowY: "auto"});
let still = false; globalThis.matchMedia = () => ({matches: still});
m.default({data: {latest: true}, parentElement});
const b = parentElement.kids[0], nav = window.__aiuiNav;
const to = (top) => { page.scrollTop = top; m.look(nav); return !b.hidden; };
"""


@needs_node
def test_the_arrow_is_there_only_when_the_end_is_out_of_view(tmp_path):
    assert node(tmp_path, PAGE + """
        const seen = [to(0), to(300), to(570), to(600), to(500)];
        messages = []; out([...seen, to(0)]);""") == [True, True, False, False, True, False]


@needs_node
def test_a_tap_scrolls_smoothly_to_the_end(tmp_path):
    assert node(tmp_path, PAGE + """
        to(0); b.on.click(); const during = to(200), there = to(600);
        still = true; to(0); b.on.click(); out([during, there, nav.going !== null, sent]);""") == [
            True, False, True, [[1000, "smooth"], [1000, "auto"]]]      # auto: less motion is asked for


@needs_node
def test_while_it_streams_the_page_stays_at_the_end(tmp_path):
    """The smooth scroll is not started over by every new line; once it is there, each
    line is followed at once, and the arrow does not come back in between."""
    assert node(tmp_path, PAGE + """
        running = true; to(0); b.on.click();
        page.scrollHeight = 1100; to(300); const before = sent.length;
        const shown = [to(600)]; page.scrollHeight = 1200; shown.push(to(700)); shown.push(to(800));
        let now = 5000; Date.now = () => now;
        running = false; to(800); now += 500; page.scrollHeight = 1240; to(800); to(840);
        now += 2000; page.scrollHeight = 1700; const after = to(840);       // a new thing, not that answer
        out([before, sent.slice(1), shown, nav.going, after]);""") == [
            1, [[1100, "auto"], [1200, "auto"], [1240, "auto"]], [False, False, False], None, True]


@needs_node
def test_scrolling_up_ends_the_following(tmp_path):
    assert node(tmp_path, PAGE + """
        running = true; to(0); b.on.click(); to(600); const following = nav.going !== null;
        const shown = to(400), n = sent.length; page.scrollHeight = 1300; to(400);
        out([following, shown, nav.going, sent.length - n]);""") == [True, True, None, 0]


@needs_node
def test_the_wheel_ends_it_too_but_not_over_the_sidebar(tmp_path):
    assert node(tmp_path, PAGE + """
        const chat = {closest: () => ({})}, side = {closest: () => null}, said = [];
        for (const e of [{target: side, deltaY: -9}, {target: chat, deltaY: 9}, {target: chat, deltaY: -9}]) {
          nav.going = 1000; on.wheel({type: "wheel", ...e}); said.push(nav.going);
        }
        out(said);""") == [1000, 1000, None]


def test_the_arrow_looks_like_the_theme():
    rule = re.search(r"^\.aiui-latest \{(.*?)\}", CSS, re.S | re.M).group(1)
    for part in ("width: 40px", " height: 40px", "border: 1px solid #3DD6B5", "border-radius: 50%"):
        assert part in rule
    assert "shadow" not in CSS


def test_the_chat_page_has_one_arrow(gateway_env, mock, mounts):                  # noqa: F811
    user_page(mock, gateway_env)
    assert mounts == {"aiui_latest_button": {"latest": True}}


def test_the_copy_button_is_a_thumb_wide():
    rule = re.search(r"^\.aiui-copy \{(.*?)\}", CSS, re.S | re.M).group(1)
    assert "min-width: 44px" in rule and " height: 44px" in rule
