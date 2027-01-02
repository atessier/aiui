"""The agents on the Home page: a line for each, with how it goes. What they found stays on the Agents page:
new results are counted as for the sidebar's badge, and nothing sealed is read for it. A grocery planner's line has its best mix,
which is in the agent's own document, sealed: the browser opens it."""
import html
import re

import streamlit as st

import agent_format
import agents_browser
import agents_shared as shared
import agents_store
import theme
import times


SHOWN = 3


def _go(form=None, results=None):
    """To the Agents page: with this form open, or at the results of this agent."""
    if form:
        st.session_state[shared.FORM_KEY] = form
    if results:
        st.session_state[shared.OPEN_KEY] = st.session_state[shared.GOTO_KEY] = results
        if st.session_state.get(shared.FORM_KEY) == results:        # its card would be the form
            st.session_state[shared.FORM_KEY] = None
    st.switch_page(shared.PAGE, query_params={shared.RESULTS: "open"} if results else None)


def as_read(text):
    """What was made for where HTML is drawn, as plain text."""
    return html.unescape(re.sub(r"<[^>]*>", "", text))


def _status(client, agent, run, now):
    if agent["status"] != agents_store.ACTIVE:
        return shared.STATUS.get(agent["status"], ("off", "unknown"))[1]
    state = shared.state_of(run)
    if state == "queued":
        said = shared.queue_in_words(run, agents_store.runner(client), now)
        return said[0].lower() + said[1:]
    if state == "running":
        said = shared.progress_in_words(run, now)
        if said == "Running now":
            return "running"
        return f"{'stalled' if shared.stalled(run, now) else 'running'}: {said[0].lower()}{said[1:]}"
    return "active"


def _say(client, user, agent, new, run):
    now = times.now()
    if agent["kind"] == agent_format.GROCERY and agent["headline"]:
        status = as_read(_status(client, agent, run, now))
        agents_browser.show_headline(user, agent, " · ".join([
            agent_format.KINDS[agent["kind"]], *([status] if status != "active" else [])]), run["next"])
        return
    last = "not run yet"
    if agent["last"]:
        last = f"last run {times.tagged(agent['last'])}"
        if agent["kept"] is not None:
            last += f", {agent['kept']} kept"
    st.caption(" · ".join([
        agent_format.KINDS.get(agent["kind"], "Unknown kind"), _status(client, agent, run, now),
        f":primary-badge[{new} new]" if new else "no new results", last,
        *([f"next run {shared.next_in_words(run['next'], now)}"] if run["next"] else [])]), unsafe_allow_html=True)


def _follow(client, user, agent, new):
    """The line of an agent that runs or waits to, looked at again every few seconds as its card is."""
    was = shared.state_of(agent["run"])
    try:
        run = agents_store.run_of(client, user, agent["id"])
    except agents_store.NotFound:       # deleted in another tab
        run = None
    except Exception:                   # a connection that was lost: looked at again in a moment
        run = agent["run"]
    if not run or shared.state_of(run) != was:
        agents_store.forget_unread()
        st.rerun()
    _say(client, user, agent, new, run)


def section(client, user, key):
    """`client`: None if nothing is saved here, and so no agents."""
    with theme.home_card("Agents"):
        if client is None:
            st.caption("Agents need saved data, and nothing is saved here.")
            return
        try:
            found = agents_store.overview(client, user, key)
        except Exception as e:
            print(f"[aiui:agents] home: {type(e).__name__}", flush=True)
            st.caption("Your agents could not be read. Try again in a moment.")
            found = None
        if found:
            new = agents_store.unread_of_each(client, user)
            for agent in found[:SHOWN]:
                with st.container(key=f"agents_home_{agent['id']}", gap=None):
                    if st.button(shared.as_text(shared.name_of(agent)), key=f"agents_home_open_{agent['id']}", type="tertiary"):
                        _go(results=agent["id"])
                    if agent["status"] == agents_store.ACTIVE and shared.state_of(agent["run"]):
                        st.fragment(_follow, run_every=shared.REFRESH_S)(client, user, agent, new.get(agent["id"], 0))
                    else:
                        _say(client, user, agent, new.get(agent["id"], 0), agent["run"])
        elif found is not None and key is None:
            st.caption("Agents are not enabled yet")
        elif found is not None:
            line = st.container(horizontal=True, vertical_alignment="center", gap="small")
            line.markdown("No agents yet.", width="content")
            if line.button("Create one", key="agents_home_new", type="tertiary"):
                _go(form="new")
        st.page_link(shared.PAGE, label="See all", icon=":material/arrow_forward:", width="stretch")
