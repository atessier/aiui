// The browser half of tab_key.py: the user key in this tab's sessionStorage,
// which survives the idle pause and ends with the tab. Never localStorage, never
// a cookie.

export const NAME = "aiui_user_key";

// One request from the server (no DOM: test_encrypt.py runs this in node).
export function act(data, storage, send) {
  if (!data) return;
  if (data.clear) {
    storage.removeItem(NAME);
  } else if (data.keep) {
    storage.setItem(NAME, data.keep);
    send("kept", true);         // the server forgets its copy
  } else if (data.ask) {
    const key = storage.getItem(NAME);
    if (key) send("found", key);
  }
}

export default function ({ data, setTriggerValue }) {
  try {
    act(data, window.sessionStorage, setTriggerValue);
  } catch (e) { /* storage is blocked: the key is typed again next time */ }
}
