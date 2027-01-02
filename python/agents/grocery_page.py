"""The grocery planner on the Agents page: its form, and what its card has that a deal finder's does not: the list, prices from
photos and receipts, and the week. `ui` is what app_agents.py gives of its own: field, act, say, schedule_fields, close_form, cfg, user.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from datetime import date

import pandas as pd
import streamlit as st

import agent_format
import agents_browser
import agents_store
import grocery
import grocery_model
import mcp_tools
import schedules
import times
from agents_shared import APP_ID, as_text, schedule_in_words

PROPOSE_KEY = f"{APP_ID}_propose"       # the agent that was just made: its list is proposed at once
NAME = "Weekly groceries"
SAVE_S = 60.0


def _plain(value):
    """A cell of a table, as Python has it: None if it is empty."""
    if value is None or value is pd.NaT or (not isinstance(value, str) and pd.isna(value)):
        return None
    return value.item() if hasattr(value, "item") else value


def _rows(table) -> list[dict]:
    return [{k: _plain(v) for k, v in row.items()} for row in table.to_dict("records")]


# --- the form -----------------------------------------------------------------------------------

def _people(ui, form_id, old):
    old = old or [{"age": 35}]
    st.markdown("Household")
    many = st.number_input("How many people", min_value=1, max_value=grocery.PEOPLE_MAX, step=1, key=ui.field("g_people", form_id, len(old)))
    out = []
    for n in range(many):
        was = old[n] if n < len(old) else {"age": 35}
        age, allergies, dislikes = st.columns([1, 2, 2])
        out.append({
            "age": age.number_input(f"Age of person {n + 1}", min_value=0, max_value=120, step=1, key=ui.field(f"g_age{n}", form_id, was["age"])),
            "allergies": allergies.text_input("Allergies (optional)", key=ui.field(f"g_allergies{n}", form_id, was.get("allergies", "")),
                                              max_chars=grocery.TEXT_MAX, placeholder="peanuts, eggs"),
            "dislikes": dislikes.text_input("Dislikes (optional)", key=ui.field(f"g_dislikes{n}", form_id, was.get("dislikes", "")),
                                            max_chars=grocery.TEXT_MAX)})
    return out


def _stores(ui, form_id, old):
    def typed(value):
        return "" if value is None else f"{value:.2f}"
    st.markdown("Stores")
    out = {}
    for store, name in grocery.STORES.items():
        was = old.get(store) or {"how": "no"}
        how_at, fee_at, least_at = st.columns(3)
        how = how_at.selectbox(name, list(grocery.HOW), format_func=grocery.HOW.get, key=ui.field(f"g_how_{store}", form_id, was["how"]))
        fee, least = (ui.field(f"g_{part}_{store}", form_id, typed(was.get(part))) for part in ("fee", "minimum"))
        if how == "delivery":
            fee_at.text_input("Delivery fee (CAD)", key=fee, placeholder="0 if there is none")
            least_at.text_input("Minimum order (CAD)", key=least, placeholder="0 if there is none")
        out[store] = {"how": how, "fee": st.session_state[fee], "minimum": st.session_state[least]}
    st.caption("The fee and the minimum are what you type here: the stores' sites do not show them.")
    return out


def form(ui, client, key, agent=None):
    """What the owner enters, for a new grocery planner or this one."""
    old = (agent and agent["brief"]) or {}
    form_id = agent["id"] if agent else "new"
    name = st.text_input("Name", key=ui.field("name", form_id, (agent and agent["name"]) or NAME), max_chars=agent_format.NAME_MAX)
    people = _people(ui, form_id, old.get("people"))
    left, right = st.columns(2)
    budget = left.text_input("Weekly budget (CAD)", placeholder="220", key=ui.field("g_budget", form_id, f"{old['budget']:.2f}" if old else ""))
    postal = right.text_input("Postal code", placeholder="H2X", key=ui.field("g_postal", form_id, old.get("postal", "")), max_chars=7)
    stores = _stores(ui, form_id, old.get("stores") or {})
    left, right = st.columns(2)
    stop = left.text_input("Cost of one more store stop (CAD)", key=ui.field("g_stop", form_id, f"{old.get('stop_cost', grocery.STOP_COST):.2f}"),
                           help="What another store has to save to be worth the trip. It is part of a mix's total.")
    cap = right.selectbox("At most this many stores", [None, 1, 2, 3], format_func=lambda n: "Any number" if n is None else str(n),
                          key=ui.field("g_cap", form_id, old.get("max_stores")))
    schedule = ui.schedule_fields(form_id, agent["schedule"] if agent else {**grocery.SCHEDULE, "tz": times.mine()},
                                  "Flyers change on Thursday.")
    line = st.container(horizontal=True, gap="small")
    saved = line.button("Save", key=f"{APP_ID}_save_{form_id}", type="primary")
    line.button("Cancel", key=f"{APP_ID}_cancel_{form_id}", shortcut="Esc", help="Cancel (Esc)", on_click=ui.close_form, args=(form_id,))
    if not saved:
        return
    entered = {"people": people, "budget": budget, "postal": postal, "stores": stores, "stop_cost": stop, "max_stores": cap}
    try:            # said here, under the form, which keeps what was typed
        agents_store.checked_brief(agent_format.GROCERY, entered)
        agents_store.checked_name(name)
        agents_store.checked_schedule(schedule)
    except agents_store.Refused as e:
        st.error(str(e))
        return
    if agent:
        ui.act("The planner was saved.", agents_store.edit, client, ui.user, key, agent["id"],
               {**entered, "items": old.get("items", []), "gone": old.get("gone", [])}, name, schedule)
    else:
        def make():
            st.session_state[PROPOSE_KEY] = agents_store.create(client, ui.user, key, entered, name, agent_format.GROCERY, schedule)
        ui.act("The planner was created.", make)


# --- the card -------------------------------------------------------------------------------------------

def summary(agent) -> str:
    """The brief in a line. The postal code is not in it."""
    brief = agent["brief"]
    said = []
    for store in grocery.used(brief):
        its = brief["stores"][store]
        said.append(grocery.STORES[store] + (f" (delivery ${its['fee']:.2f}, minimum ${its['minimum']:.2f})" if its["how"] == "delivery" else ""))
    many = len(brief["people"])
    return " · ".join([
        f"{many} {'person' if many == 1 else 'people'}", f"${brief['budget']:.2f} a week", ", ".join(said),
        f"one more stop counts as ${brief['stop_cost']:.2f}", *([f"at most {brief['max_stores']} store{'s' if brief['max_stores'] > 1 else ''}"]
                                                             if brief["max_stores"] else []), schedule_in_words(agent["schedule"])])


def body(ui, client, key, agent):
    """The part of the card between its title and its buttons."""
    st.caption(summary(agent).replace("$", "\\$"))
    if st.session_state.get(PROPOSE_KEY) == agent["id"]:
        del st.session_state[PROPOSE_KEY]
        _propose(ui, client, key, agent)
    _list(ui, client, key, agent)
    _prices(ui, agent)


def week(ui, client, key, agent):
    """What the last run found, opened by the browser; a swap that is chosen there comes back here."""
    def choose(swap):
        try:
            agents_store.change_brief(client, ui.user, key, agent["id"], lambda brief: grocery.swapped(brief, swap))
            ui.say(True, f"{as_text(swap.get('name'))} is on the list now. The next run counts with it.")
        except agents_store.Refused as e:
            ui.say(False, str(e))
        except Exception as e:
            ui.say(False, f"The list was not changed, try again: {type(e).__name__}")
    agents_browser.show_week(client, ui.user, agent, choose, ui.say)


def _propose(ui, client, key, agent):
    """Ask a model for a list, and store it: the owner's own items stay as they are."""
    try:
        with st.spinner("A model on the rig is making a list for your household…"):
            items, out = grocery_model.propose(ui.cfg, agent["brief"])
        agents_store.change_brief(client, ui.user, key, agent["id"], lambda brief: grocery.proposed(brief, items))
        ui.say(True, "A list was proposed: look it over and change what you like."
               + (f" Left out for an allergy: {as_text(', '.join(out))}." if out else ""))
    except (grocery_model.Failed, agents_store.Refused) as e:
        ui.say(False, f"No list was proposed. {e}")
    except Exception as e:
        ui.say(False, f"No list was proposed, try again: {type(e).__name__}")
    st.rerun()


def _list(ui, client, key, agent):
    items, agent_id = agent["brief"]["items"], agent["id"]
    with st.expander(f"The weekly list ({len(items)})", expanded=not items, key=f"{APP_ID}_list_box_{agent_id}"):
        table = pd.DataFrame([{**i, "by": "you" if i["by"] == grocery.OWNER else "model"} for i in items], columns=["id", "name", "qty", "size", "by"])
        mark = hashlib.sha256(json.dumps(items).encode()).hexdigest()[:8]       # another list, another table
        now = st.data_editor(
            table, key=f"{APP_ID}_list_{agent_id}_{mark}", num_rows="dynamic", hide_index=True, width="stretch",
            column_order=("name", "qty", "size", "by"), disabled=("by",), column_config={
                "name": st.column_config.TextColumn("Item", required=True, max_chars=grocery.NAME_MAX),
                "qty": st.column_config.NumberColumn("Quantity", min_value=1, max_value=grocery.QTY_MAX, step=1, default=1),
                "size": st.column_config.TextColumn("Size of one", help="Like 4 L, 454 g, 2 lb or 12 un", max_chars=20),
                "by": st.column_config.TextColumn("Added by", help="What you add or change is yours: a model does not touch it.")})
        st.caption("A price is looked up by the item's name. Without a size, one pack of any size counts.")
        if any(p["allergies"] for p in agent["brief"]["people"]):
            st.caption("Allergies: items whose name says it are left out of what a model proposes. Always check the labels.")
        line = st.container(horizontal=True, gap="small")
        if line.button("Save the list", key=f"{APP_ID}_list_save_{agent_id}", type="primary", disabled=key is None):
            rows = [r for r in _rows(now) if r["name"] or r["size"]]
            ui.act("The list was saved.", agents_store.change_brief, client, ui.user, key, agent_id, lambda brief: grocery.edited(brief, rows))
        if line.button("Propose a list" if not items else "Propose again", key=f"{APP_ID}_list_ask_{agent_id}", disabled=key is None,
                       help="What you added or changed stays, and what you removed does not come back. Save your changes first."):
            _propose(ui, client, key, agent)


# --- prices from a receipt or a flyer --------------------------------------------------------------------------

def _forget(draft_key, file_key):
    st.session_state.pop(draft_key, None)
    st.session_state[file_key] = uuid.uuid4().hex       # an uploader is emptied by being another one


def save_prices(items) -> str:
    """Give them to the grocery dataset, after its owner confirmed them. What was saved, in words. Raises grocery_model.Failed."""
    try:
        reply = mcp_tools.call_tool(mcp_tools.base_url(), grocery.SERVER, "add_prices", {"items": items}, SAVE_S)
        text = next((b.text for b in reply.content if getattr(b, "text", None)), "")
        said = {} if reply.isError else json.loads(text)
        errors = said["errors"] if not reply.isError else [{"index": None, "error": text[:200]}]
        saved, twice = int(said.get("saved", 0)), int(said.get("duplicates", 0))
    except Exception as e:
        mcp_tools.hub_log(f"grocery add_prices {mcp_tools.error_class(e)}")
        raise grocery_model.Failed("The dataset did not answer, so it is not known whether they were saved. Save them again: the same "
                                   "prices of the same day are kept once.") from None
    mcp_tools.hub_log(f"grocery add_prices {'refused' if errors else 'ok'}")
    if errors:
        raise grocery_model.Failed("Nothing was saved. " + "; ".join(
            (f"line {e['index'] + 1}: " if type(e.get("index")) is int else "") + str(e.get("error")) for e in errors[:5]) + ".")
    return f"{saved} price{'s' if saved != 1 else ''} saved" + (f", {twice} known already" if twice else "") + "."


def _prices(ui, agent):
    agent_id = agent["id"]
    draft_key, file_key = f"{APP_ID}_prices_{agent_id}", f"{APP_ID}_prices_file_{agent_id}"
    draft = st.session_state.get(draft_key)
    with st.expander("Prices from a receipt or a flyer", expanded=bool(draft), key=f"{APP_ID}_prices_box_{agent_id}"):
        if not mcp_tools.base_url():
            st.caption("There is no grocery dataset to save prices to: AIUI_MCP_URL is not set.")
            return
        if draft:
            _review(ui, agent_id, draft, draft_key, file_key)
            return
        file = st.file_uploader("A photo of a receipt, a flyer page or shelf prices, or a PDF", type=grocery_model.FILES,
                                key=f"{APP_ID}_upload_{agent_id}_{st.session_state.get(file_key, '')}")
        st.caption("A model on the rig reads it. You look the prices over before anything is saved, and the file is not kept.")
        if st.button("Read it", key=f"{APP_ID}_prices_read_{agent_id}", disabled=file is None) and file:
            try:
                with st.spinner("Reading…"):
                    st.session_state[draft_key] = {**grocery_model.read(ui.cfg, file.name, file.getvalue(), times.today()), "n": uuid.uuid4().hex}
            except grocery_model.Failed as e:
                st.error(str(e))
                return
            st.rerun()


def _review(ui, agent_id, draft, draft_key, file_key):
    """The table of what was read. Nothing leaves this page before "Save these prices"."""
    def key(name):
        return f"{APP_ID}_prices_{name}_{agent_id}_{draft['n']}"

    def day(name):
        return date.fromisoformat(draft[name]) if draft[name] else None
    st.markdown("Look over what was read, correct it, then save it.")
    for note in draft["notes"]:
        st.warning(note)
    left, right = st.columns(2)
    stores, kinds = list(grocery.PRICED_AT), list(grocery_model.KINDS)
    store = left.selectbox("Store", stores, index=stores.index(draft["store"]) if draft["store"] else None, format_func=grocery.PRICED_AT.get,
                           key=key("store"), placeholder="Choose the store")
    kind = right.selectbox("What it is", kinds, index=kinds.index(draft["kind"]), format_func=grocery_model.KINDS.get, key=key("kind"))
    if kind == "flyer":
        days = {"valid_from": left.date_input("Valid from", day("valid_from"), key=key("from")),
                "valid_to": right.date_input("Valid to", day("valid_to"), key=key("to"))}
    else:
        days = {"date": left.date_input("Day of these prices", day("date"), key=key("date"))}
    columns = ["product", "brand", "size", "unit", "price", "min_qty"]
    now = st.data_editor(
        pd.DataFrame(draft["lines"], columns=columns), key=key("lines"), num_rows="dynamic", hide_index=True, width="stretch", column_config={
            "product": st.column_config.TextColumn("Product", required=True), "brand": st.column_config.TextColumn("Brand"),
            "size": st.column_config.TextColumn("Size", help="Empty for a price by the kg or lb"),
            "unit": st.column_config.SelectboxColumn("Unit", options=list(grocery_model.UNITS)),
            "price": st.column_config.NumberColumn("Price of one (CAD)", min_value=0.01, max_value=9999.0, step=0.01, format="%.2f"),
            "min_qty": st.column_config.NumberColumn("Sold by", min_value=1, max_value=100, step=1, default=1, help='3 for "3 for $9", with 3.00 as the price')})
    line = st.container(horizontal=True, gap="small")
    confirmed = line.button("Save these prices", key=key("save"), type="primary")
    line.button("Discard", key=key("drop"), on_click=_forget, args=(draft_key, file_key))
    if confirmed:
        try:
            items = grocery_model.to_send(store, kind, days, [r for r in _rows(now) if any(r[k] for k in ("product", "price"))], times.today())
            said = save_prices(items)
        except grocery_model.Failed as e:
            st.error(as_text(e))
            return
        _forget(draft_key, file_key)
        ui.say(True, f"{said} The next run counts with them.")
        st.rerun()
