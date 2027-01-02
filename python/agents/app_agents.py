"""Agents: the hub page of the agents (`/agents`): deal finders, and grocery planners (grocery_page.py).

Each person's agents, their briefs and results. The searching is done elsewhere, by the
runner on the rig; here a brief is written, and what was found is shown, opened by the
browser (agents_browser.js). AGENTS-CRYPTO.md has the whole of it.
"""
import os
import re
import sys
from functools import partial
from datetime import time
from types import SimpleNamespace

import streamlit as st

PY = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PY)
import agent_format
import agents_browser
import agents_store
import places
import schedules
import session_cache
import session_store
import theme
import times
import ui_mode
import unlock
import vault
from agents import grocery_page
from agents_shared import (APP_ID, FORM_KEY, OPEN_KEY, REFRESH_S, RESULTS, STATUS, name_of, next_in_words, place, progress_in_words,
                           queue_in_words, schedule_in_words, state_of)

SENTENCE = ("The brief is readable by the server so it can search; saved results open only "
            "with your key.")

# For an agent of before v1.0.9, until its owner saves it.
NOTICE = "Settings updated: single items now up to 20% above target; see Delivery and Schedule"

_cfg = session_store.load_config(os.path.join(PY, "chat"))

if not session_store.running_as_page():
    st.set_page_config(page_title=theme.TITLE, page_icon=theme.ICON, layout="wide")
    theme.apply()

# Re-checked here, so the page is private when opened by URL too.
USER_EMAIL = session_store.require_login(_cfg)
unlock.require_unlocked(USER_EMAIL)

KIND_KEY = f"{APP_ID}_kind"         # the kind chosen for the new agent, once it is
AUTO_KEY = f"{APP_ID}_auto_name"    # the name that the new agent got from its brief
# The fields of a form, whose keys end with the form's id.
FIELDS = ("what", "name", "target", "minimum", "stretch", "multiple", "delivery", "ships_from", "city", "km",
          r"source_\w+?", r"g_\w+?", "every", "hours", "weekday", "day", "at")
ASKED_KEY = f"{APP_ID}_asked"       # the agent "Delete" is asking about
SAID_KEY = f"{APP_ID}_said"         # (ok, sentence) of the last action, for one rerun


def say(ok, sentence):
    st.session_state[SAID_KEY] = (ok, sentence)


def act(sentence, fn, *args):
    """Do it, say how it went, and draw the page again."""
    try:
        fn(*args)
        st.session_state[SAID_KEY] = (True, sentence)
        st.session_state.pop(ASKED_KEY, None)
        close_form(st.session_state.get(FORM_KEY))
    except agents_store.Refused as e:
        st.session_state[SAID_KEY] = (False, str(e))
    except Exception as e:
        st.session_state[SAID_KEY] = (False, f"That did not work, try again: {e}")
    agents_store.forget_unread()
    st.rerun()


def price(value):
    """A price as it was stored, to be checked at a glance: always with its cents."""
    return f"${value:,.2f}"


def matching(plan):
    """How the last run told a match, when it had no model for it; else None."""
    why = plan.get("basic")
    if not why:
        return None
    if why in ("none running", "no models named"):
        why = "no model was running"
    elif why == "unusable answer":
        why = "the model's plan could not be used"
    return f"basic matching ({why})"


def show_plan(plan):
    """What the runner made of the brief. As text: a model wrote it."""
    if plan is None:                    # none yet, or it was of the brief before an edit
        st.text("Plan: made at the next run")
        return
    made = plan.get("plan")
    if made:
        caveats = made.get("caveats") or {}
        said = ["Searching for: " + ", ".join(f"{i} ({caveats[i]})" if caveats.get(i) else i for i in made["items"])]
        if made["must"]:
            said.append(f"Must have: {', '.join(made['must'])}")
        if made["exclude"]:
            said.append(f"Not: {', '.join(made['exclude'])}")
        said.append(f"Counts as a bundle: {made['bundle'] or 'nothing'}")
        st.text("\n".join(said))
    basic = matching(plan)
    if basic:
        st.caption(f"Last run: {basic}")


def run_now(line, agent, allowed):
    """The "Run now" button. The server checks the same limits again."""
    run, active = agent["run"], agent["status"] == agents_store.ACTIVE
    waits = bool(active and run["again"] and not (run["queued"] or run["running"]))
    rule = agents_store.run_now_rule(allowed)
    label = f"Run now ({agents_store.in_words(run['again'])})" if waits else "Run now"
    return line.button(
        label, key=f"{APP_ID}_run_{agent['id']}", disabled=bool(not active or run["queued"] or run["running"] or run["again"]),
        help="A paused agent cannot be run." if not active else f"{rule[0].upper()}{rule[1:]}." if rule else None)


@st.fragment(run_every=REFRESH_S)
def show_progress(client, agent_id, was):
    """How far the run is, looked at again every few seconds. When it has begun or ended the page is drawn
    again, with what it found, and without this."""
    try:
        run = agents_store.run_of(client, USER_EMAIL, agent_id)
    except agents_store.NotFound:       # deleted in another tab
        run = None
    except Exception:                   # a connection that was lost: looked at again in a moment
        st.caption("Queued" if was == "queued" else "Running now")
        return
    if not run or state_of(run) != was:
        st.rerun()
    now = times.now()
    st.caption(queue_in_words(run, agents_store.runner(client), now) if was == "queued" else progress_in_words(run, now),
               unsafe_allow_html=True)


def show_run(client, agent):
    run = agent["run"]
    if agent["status"] != agents_store.ACTIVE:
        return
    st.caption(f"Next run: {next_in_words(run['next'], times.now())}", unsafe_allow_html=True)
    if state_of(run):
        show_progress(client, agent["id"], state_of(run))


def prefill_name(form_id):
    """The name follows the brief's first line until the owner writes another one."""
    field = f"{APP_ID}_name_{form_id}"
    if str(st.session_state.get(field) or "").strip() in ("", st.session_state.get(AUTO_KEY)):
        name = agent_format.first_name(st.session_state.get(f"{APP_ID}_what_{form_id}"))
        st.session_state[field] = st.session_state[AUTO_KEY] = name


def field(name, form_id, first):
    """The key of a field, which starts as `first`. Set again on each run: so what is typed in a field
    stays when the field is hidden, as Streamlit forgets one that is not drawn."""
    key = f"{APP_ID}_{name}_{form_id}"
    st.session_state[key] = st.session_state.get(key, first)
    return key


def close_form(form_id):
    """Close it, and forget what was typed in it."""
    for key in (FORM_KEY, KIND_KEY, AUTO_KEY, *(k for k in st.session_state if re.fullmatch(
            rf"{APP_ID}_(?:{'|'.join(FIELDS)})_{form_id}", str(k)))):
        st.session_state.pop(key, None)


def schedule_fields(form_id, old, hint="Deals often sell within days; daily or more often finds the most."):
    """How often an agent of any kind runs. A time of day it has already stays in its zone; another is in the user's."""
    tz = old["tz"] if old.get("at") else times.mine()
    st.markdown("Schedule")
    every = st.selectbox("How often", list(schedules.EVERY), format_func=schedules.EVERY.get,
                         key=field("every", form_id, old["every"]))
    st.caption(hint)
    said, (left, right) = {"every": every, "tz": tz}, st.columns(2)
    if every == "hours":
        said["hours"] = left.number_input(
            "Hours between two runs", min_value=schedules.HOURS_MIN, max_value=schedules.HOURS_MAX, step=1,
            key=field("hours", form_id, old.get("hours", schedules.HOURS)))
        return said
    if every == "week":
        said["day"] = left.selectbox("On", list(range(7)), format_func=schedules.DAYS.__getitem__,
                                     key=field("weekday", form_id, old["day"] if old["every"] == "week" else 0))
    if every == "month":
        said["day"] = left.number_input("On day", min_value=1, max_value=schedules.DAY_MAX, step=1,
                                        key=field("day", form_id, old["day"] if old["every"] == "month" else 1))
    at = (left if every == "day" else right).time_input(
        "At", step=300, key=field("at", form_id, time.fromisoformat(old.get("at", "09:00"))))
    said["at"] = at.strftime("%H:%M") if at else None
    if tz != times.mine():
        st.caption(f"{place(tz)} time, as this agent's schedule was made for. It follows your time zone when you choose one on Account.")
    return said


def deal_finder_form(client, key, agent=None):
    """The fields of a deal finder's brief, for a new agent or this one. Not a st.form: what is asked
    depends on the delivery, and a form does not tell before it is saved."""
    old = (agent and agent["brief"]) or {}
    form_id = agent["id"] if agent else "new"
    what = st.text_area("What to look for", max_chars=agents_store.WHAT_MAX,
                        key=field("what", form_id, old.get("what", "")),
                        placeholder="A used graphics card with 16 GB, RTX 4060 Ti or better",
                        on_change=None if agent else prefill_name, args=None if agent else (form_id,))
    st.caption('A model on the rig reads the whole brief and makes a search plan of it, which is then shown here. '
               'To add what it missed, begin a line with "also": "also RTX 3090, RX 6800 XT". "No bundles" leaves out '
               'larger things that have the item in them. '
               'While no model runs, only the first line drives the search, and "no …" and "not …" in the '
               'lines after it are read.')
    name = st.text_input("Name", key=field("name", form_id, (agent and agent["name"]) or ""),
                         max_chars=agent_format.NAME_MAX, placeholder="The first line of the brief")

    st.markdown("Prices")
    left, right = st.columns(2)
    # as text: a number field drops the comma of "250,100" and says nothing
    target = left.text_input("Target price (CAD)", placeholder="250 or 250.50",
                             key=field("target", form_id, f"{old['target']:.2f}" if old.get("target") else ""))
    minimum = right.text_input("Minimum price (CAD, optional)", placeholder="None",
                               key=field("minimum", form_id, f"{old['minimum']:.2f}" if old.get("minimum") else ""),
                               help="A listing below this price is left out.")
    left, right = st.columns(2)
    stretch = left.number_input(
        "Stretch (% above target, single items)", min_value=0, max_value=agents_store.STRETCH_MAX, step=5,
        key=field("stretch", form_id, int(old.get("stretch", agent_format.BRIEF_DEFAULTS["stretch"]))),
        help="How far above the target an item alone may be. It is then shown as partial; above that it is left out.")
    multiple = right.number_input(
        "Bundle ceiling (× target)", min_value=1.0, max_value=agents_store.MULTIPLE_MAX, step=0.5, format="%.1f",
        key=field("multiple", form_id, float(old.get("multiple", agents_store.MULTIPLE))),
        help="For bundles only: the most that a larger thing with the item in it may cost, as a multiple of "
             "the target price. For the item alone it is the stretch that counts.")

    st.markdown("Delivery")
    delivery = st.selectbox("How you get it", list(agent_format.DELIVERY), format_func=agent_format.DELIVERY.get,
                            key=field("delivery", form_id, old.get("delivery", "both")))
    # every key is made whatever is drawn, so that what is hidden is saved as it was
    ships_key, km_key = (field("ships_from", form_id, old.get("ships_from", "ca")),
                         field("km", form_id, int(old.get("km", agents_store.KM))))
    stored_city = old.get("city", "")
    city_key = field("city", form_id, places.city(stored_city))
    if delivery != "pickup":
        st.selectbox("Ships from", list(agent_format.SHIPS_FROM), format_func=agent_format.SHIPS_FROM.get, key=ships_key)
    if delivery != "shipped":
        left, right = st.columns(2)
        left.selectbox("City", places.NAMES, index=None, key=city_key, accept_new_options=True, placeholder="Type a city")
        right.number_input("Pickup within (km)", min_value=1, max_value=agents_store.KM_MAX, step=5, key=km_key,
                           help="For Kijiji and Facebook Marketplace. What is shipped has no distance.")
    ships_from, km, city = (st.session_state[k] for k in (ships_key, km_key, city_key))
    if delivery == "shipped":
        city = city or stored_city          # one that nobody knows is not lost either

    st.markdown("Sources")
    line = st.container(horizontal=True, gap="medium")
    asked = agent_format.asked(delivery)
    sources = []
    for source, label in agent_format.SOURCES.items():
        source_key = field(f"source_{source}", form_id, source in old.get("sources", agent_format.SOURCES))
        if source in asked:
            line.checkbox(label, key=source_key)
        if st.session_state[source_key]:
            sources.append(source)

    schedule = schedule_fields(form_id, agent["schedule"] if agent else schedules.DEFAULT)
    line = st.container(horizontal=True, gap="small")
    saved = line.button("Save", key=f"{APP_ID}_save_{form_id}", type="primary")
    line.button("Cancel", key=f"{APP_ID}_cancel_{form_id}", shortcut="Esc", help="Cancel (Esc)",
                on_click=close_form, args=(form_id,))
    if saved:
        brief = {"what": what, "target": target, "minimum": minimum, "multiple": multiple, "stretch": stretch, "city": city, "km": km,
                 "delivery": delivery, "ships_from": ships_from,
                 "sources": sources}
        try:        # said here, under the form, which keeps what was typed
            agents_store.checked(brief)
            agents_store.checked_name(name)
            agents_store.checked_schedule(schedule)
        except agents_store.Refused as e:
            st.error(str(e))
            return
        if agent:
            act("The brief was saved.", agents_store.edit, client, USER_EMAIL, key, agent["id"], brief, name,
                schedule)
        else:
            act("The agent was created.", agents_store.create, client, USER_EMAIL, key, brief, name,
                agent_format.DEAL_FINDER, schedule)


# What this page lends to the kinds that have a module of their own.
UI = SimpleNamespace(field=field, act=act, say=say, schedule_fields=schedule_fields, close_form=close_form, cfg=_cfg, user=USER_EMAIL)
FORMS = {agent_format.DEAL_FINDER: deal_finder_form, agent_format.GROCERY: partial(grocery_page.form, UI)}


def new_agent(client, key):
    """First which kind, then the form of that kind."""
    form = FORMS.get(st.session_state.get(KIND_KEY))
    if form:
        form(client, key)
        return
    kind = st.radio("What kind of agent?", list(FORMS), format_func=agent_format.KINDS.get,
                    key=f"{APP_ID}_kind_choice")
    line = st.container(horizontal=True, gap="small")
    line.button("Continue", key=f"{APP_ID}_kind_go", type="primary",
                on_click=st.session_state.update, args=({KIND_KEY: kind},))
    line.button("Cancel", key=f"{APP_ID}_kind_cancel", on_click=toggle, args=(FORM_KEY, "new"))


def toggle(key, value):
    """A button's callback: open it, or close it if it is open."""
    shut = st.session_state.get(key) == value
    if key == FORM_KEY:
        close_form(value)
    st.session_state[key] = None if shut else value


def shown_agent():
    """The id of the one agent whose results are open, or None."""
    return st.session_state.get(OPEN_KEY) if RESULTS in st.query_params else None


def show(agent_id=None):
    """A button's callback: open the results of this agent, and of no other; or of none."""
    if agent_id:
        st.session_state[OPEN_KEY] = agent_id
        if RESULTS not in st.query_params:      # from one agent to another is no step for the back button
            st.query_params[RESULTS] = "open"
    else:
        st.query_params.pop(RESULTS, None)


def settle_address(ids):
    """Take RESULTS out of the browser's address when nothing is open: the sidebar's link asks for the page
    without it, but leaves it there; and a page that was loaded again does not know whose they were."""
    if shown_agent() not in ids and (RESULTS in st.query_params or OPEN_KEY in st.session_state):
        st.query_params.clear()


def card(client, key, agent, allowed):
    """One agent: its brief in a line, what can be done with it, its results."""
    agent_id, brief, status = agent["id"], agent["brief"], agent["status"]
    form = FORMS.get(agent["kind"])
    deleting = status == agents_store.DELETING
    with st.container(border=True, key=f"aiui_card_agent_{agent_id}"):
        if st.session_state.get(FORM_KEY) == agent_id and key and form and not deleting:
            form(client, key, agent)
            return
        head = st.container(horizontal=True, vertical_alignment="center", gap="small")
        head.text(name_of(agent), width="stretch")
        with head:
            st.caption(agent_format.KINDS.get(agent["kind"], "Unknown kind"), width="content")
            dot, word = STATUS.get(status, ("off", "unknown"))
            theme.model_chip(word, state=dot)
        if agent["notice"] and form:
            st.info(NOTICE)
        if agent["zone_notice"]:
            st.info(f"This agent's schedule follows your new time zone, {place(agent['schedule']['tz'])}: "
                    f"it runs {schedule_in_words(agent['schedule'])} there.")
            if st.button("OK", key=f"{APP_ID}_zone_seen_{agent_id}"):
                act("", agents_store.zone_seen, client, USER_EMAIL, agent_id)
        planner = agent["kind"] == agent_format.GROCERY
        if brief and planner:
            grocery_page.body(UI, client, key, agent)
        elif brief:
            st.caption(" · ".join([
                f"Target: {price(brief['target'])}",
                *([f"Minimum: {price(brief['minimum'])}"] if brief.get("minimum") else []),
                f"single items up to {price(brief['target'] * (1 + brief['stretch'] / 100))}",
                f"bundles up to {price(brief['target'] * brief['multiple'])}",
                *([f"{brief['city']} + {brief['km']} km"] if brief.get("delivery") != "shipped" else []),
                *([f"ships from {agent_format.SHIPS_FROM[brief.get('ships_from', 'ca')]}"]
                  if brief.get("delivery") != "pickup" else []),
                ", ".join(agent_format.SOURCES[s] for s in agent_format.asked(brief["delivery"], brief["sources"])),
                schedule_in_words(agent["schedule"]),
            ]).replace("$", "\\$"))
            if agents_store.city_problem(brief):
                st.warning(agents_store.city_problem(brief))
            show_plan(agent["plan"])
        elif key and form:
            st.warning("The brief cannot be read with the server's present key. Edit the agent "
                       "to write it again.")
        show_run(client, agent)
        line = st.container(horizontal=True, gap="small", key=f"agents_actions_{agent_id}")
        shown = shown_agent() == agent_id
        if not deleting:
            if not planner:             # its week is always on its card
                line.button("Hide results" if shown else "Results", key=f"{APP_ID}_results_{agent_id}",
                            on_click=show, args=(None if shown else agent_id,))
            line.button("Edit", key=f"{APP_ID}_edit_{agent_id}", disabled=key is None or not form,
                        on_click=toggle, args=(FORM_KEY, agent_id))
            if run_now(line, agent, allowed):
                act("The agent will run.", agents_store.request_run, client, USER_EMAIL, agent_id)
            running = status == agents_store.ACTIVE
            if line.button("Pause" if running else "Resume", key=f"{APP_ID}_pause_{agent_id}"):
                act("The agent is paused." if running else "The agent is active again.",
                    agents_store.pause, client, USER_EMAIL, agent_id, running, key)
        line.button("Delete", key=f"{APP_ID}_delete_{agent_id}", on_click=toggle,
                    args=(ASKED_KEY, agent_id))
        if st.session_state.get(ASKED_KEY) == agent_id:
            st.warning("Delete this agent, its brief and all its results? This cannot be undone.")
            sure = st.container(horizontal=True, gap="small")
            if sure.button("Delete the agent", key=f"{APP_ID}_sure_{agent_id}", type="primary"):
                act("The agent was deleted.", agents_store.delete, client, USER_EMAIL, agent_id)
            sure.button("Cancel", key=f"{APP_ID}_unsure_{agent_id}", on_click=toggle,
                        args=(ASKED_KEY, agent_id))
        if planner and brief and not deleting:
            grocery_page.week(UI, client, key, agent)
        elif shown and not planner and not deleting:
            for end in ("top", "bottom"):
                if end == "bottom":
                    agents_browser.show_finds(client, USER_EMAIL, key, agent, say)
                st.button("← All agents", key=f"{APP_ID}_all_{end}_{agent_id}", type="tertiary", on_click=show)


def page():
    st.title("Agents")
    st.markdown("An agent looks for deals and tells you what it found, or plans your week's groceries.")
    st.caption(SENTENCE)
    client, err = session_cache.fs_client(_cfg)
    times.settle(client, USER_EMAIL)
    if client is None or not vault.is_open(USER_EMAIL):
        st.info("Agents need saved data, and nothing is saved here"
                + (f": {err}" if err else "."))
        return
    said = st.session_state.pop(SAID_KEY, None)
    if said:
        if said[1]:
            (st.success if said[0] else st.error)(said[1])
    if st.session_state.get(agents_browser.REPLACED_KEY):
        st.warning("The key that your results are sealed for was not the one of this browser and "
                   "was replaced. Results sealed for the other one cannot be opened.")
    key = agents_store.keys(_cfg)
    if key is None:
        st.info("Agents are not enabled yet")
    try:
        allowed = agents_store.runner(client)
        found = agents_store.list_agents(client, USER_EMAIL, key, allowed)
    except Exception as e:
        st.error(f"Your agents could not be read: {e}")
        return
    settle_address([agent["id"] for agent in found])
    for agent in found:
        card(client, key, agent, allowed)
    if key is None:
        return
    if len(found) >= agents_store.MAX_AGENTS:
        st.caption(f"You have {len(found)} agents, the most there can be. Delete one to make another.")
    elif st.session_state.get(FORM_KEY) == "new":
        with st.container(border=True, key="aiui_card_agent_new"):
            new_agent(client, key)
    else:
        if not found:
            st.markdown("You have no agents yet.")
        st.button("New agent", key=f"{APP_ID}_new", type="primary", icon=":material/add:",
                  on_click=toggle, args=(FORM_KEY, "new"))


page()

with st.sidebar:
    if not session_store.running_as_page():
        ui_mode.render_foot(USER_EMAIL)     # else the hub draws it
