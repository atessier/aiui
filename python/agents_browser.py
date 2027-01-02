"""The browser's part of the agents (agents_browser.js): it works out the owner's key pair,
gives the server the public key, and opens and draws the results.

The server gives it only what is stored: the wrapped data key and sealed results.
"""
from __future__ import annotations

import base64
from pathlib import Path

import streamlit as st

import agent_format
import agents_shared
import agents_store
import session_store
import times
import vault

_JS = "\n".join((Path(__file__).parent / name).read_text(encoding="utf-8") for name in ("agents_browser.js", "grocery_browser.js"))

_HANDLED_KEY = "_agents_hide_handled_"   # and the agent: the last hide or unhide of this session that was seen to
_KNOWN_KEY = "_agents_key_known"        # this session's browser has said its public key
REPLACED_KEY = "_agents_key_replaced"   # ... and another one was stored


def _component():
    return st.components.v2.component("aiui_agents", js=_JS, isolate_styles=False)


def _locked(user):
    """The wrapped data key, for the browser to unwrap with the user key it has."""
    record = vault.record_for(user)
    return {"owner": session_store.owner_id(user), "version": record["version"],
            "salt": agent_format.b64(record["salt"]),
            "wrapped": agent_format.b64(record["wrapped"])}


def _said(key, name):
    return getattr(st.session_state.get(key), name, None)


def _take_public(client, user, key):
    try:
        raw = base64.b64decode(str(_said(key, "public") or ""), validate=True)
        if len(raw) != 32:
            return
        if agents_store.unlocked(client, user, raw):
            st.session_state[REPLACED_KEY] = True
        st.session_state[_KNOWN_KEY] = True
    except Exception as e:      # tried again on the next run
        print(f"[aiui:agents] public key: {type(e).__name__}", flush=True)


def give_key(client, user) -> None:
    """After an unlock: ask the browser for the public key, on each run until it says it.
    A tab that has no copy of the user key does not answer; the results view asks there."""
    if client is None or not vault.is_open(user) or st.session_state.get(_KNOWN_KEY):
        return
    key = "aiui_agents_key"
    _component()(key=key, data={"locked": _locked(user)},
                 on_public_change=lambda: _take_public(client, user, key))


def show_headline(user, agent, before, coming) -> None:
    """The line of a grocery planner on Home: its best mix is opened in the browser. `coming`: when it runs next, or None."""
    _component()(key=f"aiui_agents_headline_{agent['id']}", data={
        "locked": _locked(user), "agent": agent["id"], "headline": agent["headline"], "before": before,
        "next": coming and (["within 5 minutes", ""] if coming <= times.now() else [times.shown(coming), times.zone_of(coming)])})


WEEKS_SHOWN = 8


def show_week(client, user, agent, choose, say) -> None:
    """The last weeks of a grocery planner. `choose(swap)` is called with a swap that its owner chose there; `say` as for show_results."""
    key = f"aiui_agents_results_{agent['id']}"

    def chosen():
        swap = _said(key, "swap")
        if isinstance(swap, dict):
            choose(swap)
    show_results(client, user, agent["id"], say, WEEKS_SHOWN, {
        "kind": agent["kind"], "current": {i["id"]: i["name"] for i in agent["brief"]["items"]}}, on_swap_change=chosen)


def show_finds(client, user, key, agent, say) -> None:
    """The results of a deal finder, with the lines that they suggest for its brief."""
    at = f"aiui_agents_results_{agent['id']}"

    def add():
        said = _said(at, "exclude")
        try:
            line = agents_store.add_not(client, user, key, agent["id"], said.get("item") if isinstance(said, dict) else None)
            say(True, f"“{agents_shared.as_text(line)}” is in the brief now. The next run makes a new plan by it.")
        except agents_store.Refused as e:
            say(False, str(e))
        except Exception as e:
            say(False, f"The brief was not changed, try again: {type(e).__name__}")
    show_results(client, user, agent["id"], say, more={"nots": agents_store.nots(agent["brief"]) if agent["brief"] and key else None},
                 on_exclude_change=add)


def show_results(client, user, agent_id, say, most=agent_format.RESULTS_KEPT, more=None, **on) -> None:
    """The results of one agent, opened in the browser. `say(ok, sentence)`: for the top of the page. `more`: what its kind adds
    to what the browser gets; `on`: its callbacks."""
    key, handled = f"aiui_agents_results_{agent_id}", _HANDLED_KEY + agent_id

    def hide():
        """The browser sends all that it does not know to be seen to, as of two quick clicks the first may not arrive alone."""
        moves = _said(key, "hide")
        for move in moves if isinstance(moves, list) else ():
            n = move.get("n") if isinstance(move, dict) else None
            if type(n) not in (int, float) or n <= st.session_state.get(handled, 0):
                continue
            st.session_state[handled] = n       # also if it fails: the browser then shows it as it is stored
            try:
                agents_store.hide(client, user, agent_id, move)
            except agents_store.Refused as e:
                say(False, str(e))
            except Exception as e:
                print(f"[aiui:agents] hide: {type(e).__name__}", flush=True)
                say(False, "That was not saved, try again.")
        agents_store.forget_unread()

    def read():
        try:
            agents_store.mark_read(client, user, agent_id, list(_said(key, "read") or []))
        except Exception as e:
            print(f"[aiui:agents] mark read: {type(e).__name__}", flush=True)
        agents_store.forget_unread()

    _component()(key=key, on_read_change=read, on_hide_change=hide,
                 on_public_change=lambda: _take_public(client, user, key),
                 **on, data={"locked": _locked(user), "agent": agent_id, "sources": {**agent_format.SOURCES, "grocery": agent_format.SITES["grocery"]},
                       "handled": st.session_state.get(handled, 0), **(more or {}),
                       "goto": st.session_state.pop(agents_shared.GOTO_KEY, None) == agent_id,
                       **{part: [{**d, "when": [times.shown(d["at"]), times.zone_of(d["at"])]} for d in some]
                          for part, some in agents_store.results(client, user, agent_id, most).items()}})
