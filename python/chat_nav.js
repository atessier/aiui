// The browser half of chat_nav.py: what a chat page needs from the browser itself.

// --- the copy button of a message ---------------------------------------------

const ICON = (path) => `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor"
  stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${path}</svg>`;
const COPY = ICON('<rect x="9" y="9" width="12" height="12" rx="2"/>'
  + '<path d="M5 15H4a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1h10a1 1 0 0 1 1 1v1"/>');
const DONE = ICON('<path d="M5 13l4 4L19 7"/>');
export const SHOWN_MS = 1500;       // how long "Copied" stays

// Put text on the clipboard; whether it is there. A page that is not on https or
// localhost has no navigator.clipboard, so there the old way is used.
export async function copy(text) {
  try {
    if (navigator.clipboard) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch (e) { /* refused: try the old way */ }
  const back = document.activeElement;
  const box = document.createElement("textarea");
  box.value = text;
  box.readOnly = true;              // no keyboard on a phone
  box.style.cssText = "position:fixed;top:0;opacity:0";
  document.body.append(box);
  box.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch (e) { /* not copied */ }
  box.remove();
  if (back && back.focus) back.focus({ preventScroll: true });
  return ok;
}

// Called again when the message changes: the button stays, its text is new.
function copyButton(parent, text) {
  let button = parent.querySelector(".aiui-copy");
  if (!button) {
    button = document.createElement("button");
    button.type = "button";
    button.className = "aiui-copy";
    const show = (icon, word) => {
      button.innerHTML = icon + (word ? `<span role="status">${word}</span>` : "");
      button.title = "Copy this message";
      button.setAttribute("aria-label", word || "Copy this message");
    };
    let timer;
    show(COPY);
    button.addEventListener("click", async () => {
      const ok = await copy(button.aiuiText);
      show(ok ? DONE : COPY, ok ? "Copied" : "Not copied");
      clearTimeout(timer);
      timer = setTimeout(show, SHOWN_MS, COPY);
    });
    parent.append(button);
  }
  button.aiuiText = text;
}

// --- Ctrl+A / Cmd+A inside one message -----------------------------------------

const MESSAGE = '[class*="st-key-aiui_message_"]';
const TEXT = '[class*="st-key-aiui_text_"]';

const messageOf = (node) => {
  const el = node && (node.nodeType === 1 ? node : node.parentElement);
  return el ? el.closest(MESSAGE) : null;
};

// The one message the user is in, or null: that of the selected text, else that of
// the focus, else that of the last click (an empty selection).
export function current(selection, focused) {
  const from = messageOf(selection.anchorNode);
  const one = from && from === messageOf(selection.focusNode) ? from : null;
  return selection.isCollapsed ? messageOf(focused) || one : one;
}

export function selectAll(event) {
  if (!(event.ctrlKey || event.metaKey) || event.altKey || event.shiftKey
      || event.key.toLowerCase() !== "a" || event.defaultPrevented) return;
  const at = event.target;
  if (at.isContentEditable || (at.matches && at.matches("input, textarea, select"))) return;
  const selection = window.getSelection();
  const message = current(selection, document.activeElement);
  if (!message) return;                 // the browser's own "select all"
  event.preventDefault();
  selection.selectAllChildren(message.querySelector(TEXT) || message);
}

// --- the arrow to the latest message ------------------------------------------

const ARROW = ICON('<path d="M12 5v14M6 13l6 6 6-6"/>');
export const SLACK = 24;            // px of the last message that may be hidden
export const LAST_LINES_MS = 1000;

// Whether the end of the last message is below what can be seen. Its end and not
// its top: a long answer, or one being written, is higher than the window.
export function isAway(messageEnd, seenEnd) {
  return messageEnd > seenEnd + SLACK;
}

const lastMessage = () => [...document.querySelectorAll(MESSAGE)].pop();

function scrollerOf(el) {
  for (let e = el.parentElement; e; e = e.parentElement) {
    if (e.scrollHeight > e.clientHeight && /auto|scroll/.test(getComputedStyle(e).overflowY)) return e;
  }
  return document.scrollingElement;
}

const isRunning = () => {
  const app = document.querySelector('[data-testid="stApp"]');
  return !!app && app.getAttribute("data-test-script-state") === "running";
};

// One look at the page: show or hide the arrow. After a tap (`going`) the page is
// kept at the end of an answer that is still being written, until the answer is done
// or the user scrolls up; the arrow stays hidden from when the end was reached.
export function look(nav) {
  const last = nav.button && lastMessage();
  if (!last) {
    if (nav.button) nav.button.hidden = true;
    nav.going = null;
    return;
  }
  const page = scrollerOf(last);
  if (page.scrollTop < nav.top - 2 && page.scrollHeight >= nav.height) nav.going = null;
  nav.top = page.scrollTop;
  nav.height = page.scrollHeight;
  const bottom = document.querySelector('[data-testid="stBottom"]');
  const seen = bottom ? bottom.getBoundingClientRect().top : window.innerHeight;
  const away = isAway(last.getBoundingClientRect().bottom, seen)
    && page.scrollTop + page.clientHeight < page.scrollHeight - 2;
  // the last lines of an answer are drawn just after the script has ended
  if (isRunning() || nav.going === null || !nav.arrived) nav.ended = null;
  else if (nav.ended === null) nav.ended = Date.now();
  else if (Date.now() - nav.ended > LAST_LINES_MS) nav.going = null;
  if (nav.going !== null) {
    // The smooth scroll is left alone until it is where it was sent. What was written
    // since then is a small step, taken at once: smooth steps would never catch up.
    if (page.scrollTop + page.clientHeight >= nav.going - 2) {
      nav.arrived = true;
      if (page.scrollHeight > nav.going) go(nav, "auto");
    }
  }
  const hide = !away || (nav.going !== null && nav.arrived);
  if (nav.button.hidden !== hide) nav.button.hidden = hide;
}

export function go(nav, behavior = "smooth") {
  const last = lastMessage();
  if (!last) return;
  const page = scrollerOf(last);
  nav.going = page.scrollHeight;    // how high the page was when it set off
  const still = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  page.scrollTo({ top: page.scrollHeight, behavior: still ? "auto" : behavior });
}

function latestButton(nav, parent) {
  let button = parent.querySelector(".aiui-latest");
  if (!button) {
    button = document.createElement("button");
    button.type = "button";
    button.className = "aiui-latest";
    button.title = "Go to the latest message";
    button.setAttribute("aria-label", button.title);
    button.innerHTML = ARROW;
    button.hidden = true;
    button.addEventListener("click", () => { nav.arrived = false; go(nav); });
    parent.append(button);
  }
  nav.button = button;
}

function install() {
  const nav = { button: null, going: null, arrived: false, ended: null, top: 0, height: 0, due: false };
  const soon = () => {              // at most one look per frame
    if (nav.due || !nav.button) return;
    nav.due = true;
    requestAnimationFrame(() => { nav.due = false; look(nav); });
  };
  document.addEventListener("keydown", selectAll);
  document.addEventListener("scroll", soon, { capture: true, passive: true });
  window.addEventListener("resize", soon);
  new MutationObserver(soon).observe(document.body,
    { childList: true, characterData: true, subtree: true });
  // the user scrolls the chat (and not the sidebar): the page is theirs again
  const stop = (e) => {
    if ((e.type !== "wheel" || e.deltaY < 0) && e.target.closest('[data-testid="stMain"]')) nav.going = null;
  };
  for (const name of ["wheel", "touchmove"]) {
    document.addEventListener(name, stop, { capture: true, passive: true });
  }
  nav.soon = soon;
  return nav;
}

// Streamlit calls this on every mount and data change; what listens to the whole
// page is there once.
export default function ({ data, parentElement }) {
  const nav = window.__aiuiNav || (window.__aiuiNav = install());
  if (data.latest) latestButton(nav, parentElement);
  else copyButton(parentElement, data.copy);
  nav.soon();
}
