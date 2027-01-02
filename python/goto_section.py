"""Bring a part of the page into view once: for a link that leads to a section, as Streamlit has none."""
import streamlit as st

_JS = """
const done = new WeakSet();
export default function ({ data, parentElement }) {
  if (done.has(parentElement)) return;
  done.add(parentElement);
  let left = 10;                        // what is above it may still grow: for 2 seconds, or until somebody moves
  const events = ["wheel", "touchstart", "pointerdown", "keydown"], stop = () => { left = 0; };
  for (const e of events) window.addEventListener(e, stop, { once: true, passive: true });
  const go = () => {
    if (left-- <= 0) { for (const e of events) window.removeEventListener(e, stop); return; }
    document.querySelector(data.to)?.scrollIntoView({ block: "start" });
    setTimeout(go, 200);
  };
  go();
}
"""


def show(key) -> None:
    """The container with this key."""
    st.components.v2.component("aiui_goto", js=_JS)(key=f"aiui_goto_{key}", data={"to": f".st-key-{key}"})
