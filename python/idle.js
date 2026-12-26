// The browser half of idle.py: after `limitMs` without a user action, leave the
// app for the static paused page. Leaving the document is what closes
// Streamlit's websocket; nothing in the app's own page can, because its client
// reconnects whatever closes.

export const PAUSED_URL = "/app/static/paused.html";
export const DRAFT_KEY = "aiui_draft";
const CHAT_BOX = '[data-testid="stChatInputTextArea"]';

// --- the rules (no DOM: test_idle.py runs these in node) ---------------------

// Streamlit's script state. Anything that is not known to be finished counts
// as a reply still being written, so an unknown state never pauses.
export function isBusy(scriptState) {
  return !["notRunning", "compilationError"].includes(scriptState);
}

// One look at the clock: the new time of last activity, and whether to pause.
// A busy script is activity, so the wait starts again when the reply ends.
export function check({ now, lastAction, limitMs, canPause, scriptState }) {
  if (isBusy(scriptState)) return { lastAction: now, pause: false };
  return { lastAction,
           pause: limitMs > 0 && canPause && now - lastAction >= limitMs };
}

// Whether an event counts as the user being here: never in a hidden tab.
export function isAction(hidden) {
  return !hidden;
}

// Where the paused page returns to: the same page, and what the server needs to reopen it.
export function resumeUrl(pathname, { session, admin }) {
  const q = new URLSearchParams();
  if (session) q.set("resume", session);
  if (admin) q.set("admin", "1");
  const s = q.toString();
  return pathname + (s ? "?" + s : "");
}

// The paused page's address: all it needs is in here, nothing is stored for it.
export function pausedUrl(pathname, config) {
  return PAUSED_URL + "?" + new URLSearchParams(
    { minutes: config.limitMs / 60000, to: resumeUrl(pathname, config) });
}

// --- the page ----------------------------------------------------------------

function scriptState() {
  const app = document.querySelector('[data-testid="stApp"]');
  return app ? app.getAttribute("data-test-script-state") : null;
}

function saveDraft() {
  const box = document.querySelector(CHAT_BOX);
  if (box && box.value) {
    sessionStorage.setItem(DRAFT_KEY,
      JSON.stringify({ path: location.pathname, text: box.value }));
  } else {
    sessionStorage.removeItem(DRAFT_KEY);
  }
}

// Put the draft back once the chat box exists. It is dropped from storage only
// after it is in the box.
function restoreDraft() {
  let draft = null;
  try { draft = JSON.parse(sessionStorage.getItem(DRAFT_KEY)); } catch (e) {}
  if (!draft || draft.path !== location.pathname) return;
  const timer = setInterval(() => {
    const box = document.querySelector(CHAT_BOX);
    if (!box || box.disabled || isBusy(scriptState())) return;
    clearInterval(timer);
    if (!box.value) {
      // React only notices a value set through the native setter.
      Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")
        .set.call(box, draft.text);
      box.dispatchEvent(new Event("input", { bubbles: true }));
    }
    sessionStorage.removeItem(DRAFT_KEY);
  }, 200);
}

function install(config) {
  const w = { config, lastAction: Date.now(), leaving: false };

  const due = () => {
    const r = check({ now: Date.now(), lastAction: w.lastAction,
                      limitMs: w.config.limitMs, canPause: w.config.canPause,
                      scriptState: scriptState() });
    w.lastAction = r.lastAction;
    return r.pause;
  };

  const tick = async () => {
    if (w.leaving || !due()) return;
    w.leaving = true;
    try {
      // Never leave for a page that is not there; and the user may have come
      // back while it was being fetched, so look again.
      const res = await fetch(PAUSED_URL, { cache: "no-store" });
      const there = res.ok && (await res.text()).includes('content="paused"');
      if (there && due()) {
        saveDraft();
        location.replace(pausedUrl(location.pathname, w.config));
        return;
      }
    } catch (e) { /* server unreachable: try again at the next tick */ }
    w.leaving = false;
  };

  const acted = () => { if (isAction(document.hidden)) w.lastAction = Date.now(); };
  for (const name of ["pointerdown", "pointermove", "keydown", "input",
                      "wheel", "touchstart"]) {
    window.addEventListener(name, acted, { capture: true, passive: true });
  }
  // Coming back to the tab is an action, unless the time already ran out while
  // it was hidden (a sleeping computer runs no timers).
  document.addEventListener("visibilitychange", async () => {
    if (document.hidden) return;
    await tick();
    acted();
  });
  if (config.limitMs > 0) {
    setInterval(tick, Math.min(15000, Math.max(250, config.limitMs / 4)));
  }
  restoreDraft();
  return w;
}

// Streamlit calls this on every mount and data change; the timer is one per
// document, and later calls only refresh what it knows.
export default function ({ data }) {
  if (window.__aiuiIdle) window.__aiuiIdle.config = data;
  else window.__aiuiIdle = install(data);
}
