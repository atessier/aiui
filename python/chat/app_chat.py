import json
import os
import sys
from urllib.parse import urlparse

import streamlit as st

# python/ holds the shared session_store and llm_backend; already on sys.path
# when this runs as a page of hub.py, but not when the file is run on its own.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import access
import attachments
import budget
import chat_list
import chat_nav
import dev_local
import footer
import idle
import llm_backend
import mcp_tools
import gateway_admin
import rig_gateway
import rig_switch
import server_map
import session_cache
import session_store
import shopping
import theme
import token_table
import tool_loop
import turn_view
import ui_mode
import unlock

APP_ID = "chat"

# Pages of hub.py share one st.session_state, so each app keeps its own
# conversation under its own keys.
MSG_KEY = f"{APP_ID}_messages"
SID_KEY = f"{APP_ID}_session_id"

# The chat's name (C6): what the user chose, kept in session_state. Until a
# name is chosen the chat is named after its first user message — the same
# derivation the session list has always used. The rename control (a pencil, Enter
# to save, Esc to cancel) sits under the title; the chosen name is saved with
# the session like every other field of it.
NAME_KEY = f"{APP_ID}_name"
RENAME_INPUT_KEY = f"{APP_ID}_rename_input"    # widget key of the name box
RENAME_EDIT_KEY = f"{APP_ID}_rename_open"      # is the name box open?
NOT_SENT_KEY = f"{APP_ID}_not_sent"            # {why, text, files} of a message that was refused

# Images from older turns are re-sent so follow-up questions still see them, but
# each one costs ~1-2k tokens of context and VRAM, so only the most recent few.
MAX_IMAGES_IN_CONTEXT = 4

# The enlarged map's iframe height: the sidebar map is server_map.SIDEBAR_HEIGHT
# (180 — sized to the map itself), the dialog is wide enough that the same SVG
# reads at about three times the height.
MAP_DIALOG_HEIGHT = 560

# Sent first on every request.
SYSTEM_PROMPT = "You are a helpful, precise assistant."

# The context meter under the chat box: "used / max tokens" from the last
# reply — what the engine counted (stored on each assistant turn) over the
# window the model declares (rig_gateway.context_window). It sits in the bottom
# of the page with the input (footer.input_slots). Amber from 75%, red from 90%.
METER_AMBER = 0.75
METER_RED = 0.90

# What the Compact button asks the model: summarize the excerpt it is given,
# and from the next message on those turns go as one "earlier messages
# (compacted)" message instead of the raw ones. The chat keeps showing
# everything — compaction changes what is *sent*, not what is stored.
COMPACT_PROMPT = (
    "Summarize the conversation excerpt below so the assistant can continue "
    "without it. Keep facts, decisions, code, file names and open questions; "
    "drop pleasantries. Reply with the summary only.")

# Added only once the conversation has an attachment. Without it the model fills
# gaps in a document with plausible-looking numbers; with it, it says what is
# missing instead. Sent on plain chats too, it made the model answer "hello" with
# a disclaimer that no document was attached.
DOCUMENT_PROMPT = (
    " When answering from attached documents or images, "
    "use only facts they contain. If a number or detail is not stated, say "
    "'not stated in the document' — never estimate or invent figures. "
    "Show simple arithmetic when you combine numbers."
)

# Steadier, more literal answers on documents than the server default of 0.8.
TEMPERATURE = 0.3

_cfg = session_store.load_config(os.path.dirname(os.path.abspath(__file__)))


def get_fs_client():
    """(client, error), built once per process: `session_cache.fs_client` is
    the st.cache_resource that does it, logged as the "client init" step.
    (`app` travels as an argument to the cached list, so both apps of the hub
    get their own cache entry instead of collapsing onto one.)"""
    return session_cache.fs_client(_cfg)


def my_sessions():
    """This user's saved sessions, (list, error) — cached for
    session_cache.SESSION_TTL_S and dropped when one is saved or deleted, so
    an ordinary rerun queries Firestore not at all."""
    return session_cache.session_list(_cfg, APP_ID, USER_EMAIL)


def _run_rig_switch(target, who=None, inst=None):
    """Call rig-switch's switch route and follow the job to the end.

    keep_default mode is always used: only start/stop, the boot default is
    left untouched. There is no force path: a refusal is a refusal. When
    another switch is already running this call waits on the client lock
    (do_switch serialises switches) and the hint below says so. `inst` picks
    which rig-switch instance (machine) to switch — without it the default
    instance. Progress renders into a placeholder while the job runs; the
    outcome is stashed in session_state and the page reruns so it renders
    fresh.
    """
    box = st.empty()
    if rig_switch.switch_locked():
        box.info("Another model switch is in progress — waiting for it to finish.")

    def _progress(job):
        lines = job.get("lines") or []
        box.markdown(
            f"Switching to **{target}** — {job.get('state', '…')}\n\n"
            + "\n".join(f"> {ln}" for ln in lines[-4:]))

    out = rig_switch.do_switch(target, _cfg, keep_default=True,
                               progress=_progress, who=who, inst=inst)
    st.session_state.pop("_switch_reprobed", None)
    st.session_state["_switch_result"] = {"target": target, "out": out}
    st.rerun()


def _render_switch_result():
    """Render the outcome of the last switch, kept until dismissed.

    Refusals render verbatim (message + every warning); a refusal that knows
    what the rig runs offers that model, so the user can pick its backend
    again once the rig is free. A finished job drops the cached backend
    probes, so the next run re-probes and the new model shows up.
    """
    shown = st.session_state.get("_switch_result")
    if not shown:
        return
    out, tgt = shown["out"], shown["target"]
    if st.button("Dismiss", key="_switch_dismiss"):
        st.session_state.pop("_switch_result", None)
        st.session_state.pop("_switch_reprobed", None)
        st.rerun()
    if out.get("refused"):
        # rig-switch's refusal, verbatim: its message and every warning.
        ref = out.get("refused") or {}
        st.error(f"The model switch was refused: "
                 f"{ref.get('message') or ref.get('error') or 'no details'}")
        for w in ref.get("warnings") or []:
            st.warning(str(w))
        running = out.get("running")
        if running and running != "none":
            st.info(f"Currently running: **{running}** — select that model "
                    "again once the server is free.")
    elif out.get("error"):
        st.error(f"The model switch failed: {out['error']}")
    else:
        job = out.get("job") or {}
        st.success(f"Switch to **{tgt}** finished — {job.get('state', '?')}")
        for ln in (job.get("lines") or [])[-5:]:
            st.caption(ln)
        if job.get("state") == "ok" and not st.session_state.get("_switch_reprobed"):
            # The rig just changed: drop the cached probe so the picker
            # re-probes on the next run — once per result, never in a loop.
            # The result stays in session_state, so the message survives.
            st.session_state["_switch_reprobed"] = True
            llm_backend.invalidate_all()
            st.rerun()


# --- rig-switch catalogue: machine · engine backend pairs ---------------------

def _url_port(url):
    """The port of an http(s) URL, or None when it has none / is malformed."""
    try:
        return urlparse(url or "").port
    except ValueError:
        return None


def _catalog_pairs(insts, cfg):
    """[(label, inst, catalog, engine)] — one Backend dropdown option per
    machine · engine pair across every instance whose GET /api/catalog answers.

    Instances without a catalog (dev guard, no token, unreachable, old
    rig-switch) are skipped; when nothing answers the list is empty and the
    caller falls back to the probed-backend rows.
    """
    out, seen = [], set()
    for inst in insts:
        cat = rig_switch.catalog_for(inst, cfg)
        if not cat or not cat.get("models"):
            continue
        machine = str(cat.get("machine") or inst.get("name") or "?")
        for engine in cat.get("engines") or []:
            label, n = f"{machine} · {engine}", 2
            while label in seen:
                label, n = f"{machine} · {engine} #{n}", n + 1
            seen.add(label)
            out.append((label, inst, cat, engine))
    return out


def _catalog_chat_models(cat, engine, cfg, is_owner):
    """The catalog's chat models of one engine, filtered for this user.

    Non-chat entries (image servers) never appear. Restricted models — by the
    catalog flag (an entry without one counts as flagged) or by id pattern —
    are hidden from non-owners; `allowed_models` (config) filters by model id.
    A model whose unit is not installed keeps state "missing": it stays listed
    (so the catalogue is visible) but is never switched to.
    """
    models = [m for m in cat.get("models") or []
              if m.get("engine") == engine and m.get("is_chat", True)]
    if not is_owner:
        models = [m for m in models
                  if not rig_switch.entry_restricted(m)
                  and not rig_switch.is_restricted(str(m.get("id") or ""), cfg)]
    allowed = cfg.get("allowed_models") or []
    if allowed:
        models = [m for m in models
                  if m.get("id") in allowed or m.get("label") in allowed]
    return models


def _transport_row(model, rows):
    """The probed backend row that serves a catalog model — same port.

    The catalogue says what runs on a machine; the rows say where to talk to
    it. First ok row whose URL port matches the model's catalog port.
    """
    port = model.get("port")
    if port is None:
        return None
    for r in rows:
        if r.get("ok") and _url_port(r.get("url")) == port:
            return r
    return None


def settle_status(slot, status, placeholder, reasoning):
    """Close out the waiting indicator once the answer starts arriving.

    A model that produced reasoning keeps its panel — collapsed, so the answer
    stays the focus but the thinking is one click away. A model that produced
    none has nothing worth a panel, so the slot is cleared and the indicator
    disappears instead of leaving an empty box above every reply.
    """
    # Some models return whitespace-only "thinking" even with reasoning off, which
    # would otherwise leave an empty Reasoning box above the reply.
    if reasoning.strip():
        placeholder.markdown(reasoning)
        status.update(label="Reasoning", state="complete", expanded=False)
    else:
        slot.empty()


STEP_WHY = 60       # characters of a failure that fit on the step's line


def render_steps(steps, n, admin=False):
    """The tool steps of one answer, a line each in a box: what the model
    searched, listed, drew and read — the labels only. Of a result nothing is
    stored or shown but the hosts it named (render_sources), so reopening an old session cannot leak a page's text
    either. A page or a site that could not be read says why to everybody
    ("unavailable: 403"); any other failed step only to the person who runs this rig
    (admin mode), and to everyone else that it failed."""
    if not steps:
        return
    with st.container(border=True, gap=None, key=f"aiui_steps_{n}"):
        for s in steps:
            line = str(s.get("label") or s.get("kind") or "tool")
            why = str(s.get("reason") or "") \
                if admin or s.get("kind") in ("fetch", "listings") else ""
            if not s.get("ok", True):
                line += " — unavailable" + (f": {why}" if why and len(why) <= STEP_WHY else "")
            st.caption(line)
            if not s.get("ok", True) and len(why) > STEP_WHY:
                with st.expander("Why it failed"):
                    st.text(why)


def render_unavailable(steps):
    """A search that could not run at all, for everybody: the answer had to do without."""
    for line in dict.fromkeys(f"{s['off']} unavailable: {s.get('reason')}"
                              for s in steps or [] if s.get("off")):
        st.warning(line)


def render_sources(steps):
    """The pages the answer read, once each, then those it only saw in search
    results: the host is all a step keeps."""
    theme.source_chips(*mcp_tools.sources(steps))


def render_images(steps):
    """The pictures an answer produced, under the answer itself: sd-image
    returns a markdown line, and that line is what was asked for — it renders
    even when the model forgot to repeat it."""
    for line in mcp_tools.render_images(steps or []):
        st.markdown(line)


def session_id():
    """The current session id, allocated on first use.

    Attachments are stored under it, so it has to exist before the first
    message is sent rather than at save time.
    """
    if st.session_state.get(SID_KEY) is None:
        st.session_state[SID_KEY] = session_store.new_session_id()
    return st.session_state[SID_KEY]


def chat_name():
    """The name of this chat: what the user typed (NAME_KEY) once they have
    renamed it, and until then the first user message's first line — the same
    derivation the session list has always used (session_store.make_title)."""
    stored = st.session_state.get(NAME_KEY)
    if isinstance(stored, str) and stored.strip():
        return stored.strip()
    return session_store.make_title(st.session_state.get(MSG_KEY) or [])


def _rename_open():
    """The pencil button: toggle the name box. Opening it pre-fills the input with
    the current name — a callback runs before the script, so setting the
    widget's session_state key here is the documented way to pre-fill it."""
    if st.session_state.get(RENAME_EDIT_KEY):
        st.session_state[RENAME_EDIT_KEY] = False
        return
    st.session_state[RENAME_INPUT_KEY] = chat_name()
    st.session_state[RENAME_EDIT_KEY] = True


def _cancel_rename():
    """Cancel (or Esc): close the name box without saving. The typed draft came
    with the click, as Cancel is in the form too, and is not looked at: the pencil
    fills the box anew."""
    st.session_state[RENAME_EDIT_KEY] = False


def _commit_rename():
    """The name box was submitted (Save, or Enter): remember the typed name,
    close the box, and — when the session already has a document — write the
    name into it at once, so a reload shows the new name and the session list
    shows it too. An empty name changes nothing and keeps the box open."""
    typed = str(st.session_state.get(RENAME_INPUT_KEY) or "").strip()
    if not typed:
        return                          # nothing to save; keep the box open
    st.session_state[NAME_KEY] = typed
    st.session_state[RENAME_EDIT_KEY] = False
    if fs_client is not None and st.session_state.get(SID_KEY) \
            and st.session_state.get(MSG_KEY):
        try:
            session_cache.save(fs_client, APP_ID, USER_EMAIL,
                               st.session_state[SID_KEY], typed,
                               st.session_state[MSG_KEY])
        except Exception:
            pass        # the name is kept in session_state; the next turn-save
                    # writes the document with it anyway


if not session_store.running_as_page():
    st.set_page_config(page_title=theme.TITLE, page_icon=theme.ICON, layout="wide")
    theme.apply()

# --- AUTH ---
# Re-checked here so the page stays private when opened by URL, not just via hub.py
USER_EMAIL = session_store.require_login(_cfg)
unlock.require_unlocked(USER_EMAIL)

# Firestore is only reached once the visitor is signed in and allowed
fs_client, fs_err = get_fs_client()
session_store.record_login(fs_client, USER_EMAIL)
idle.open_page(fs_client, APP_ID, USER_EMAIL)   # reopens the chat after a pause


def _state_word(state) -> str:
    """A catalogue state as the words a person reads: running / not running /
    not installed — anything else as it stands."""
    return {"active": "running", "inactive": "not running",
            "missing": "not installed"}.get(str(state), str(state or "?"))


def _direct_sidebar(cfg, user_email, alert):
    """The backend/model picker for when gateway mode is OFF.

    Unchanged behaviour: probe every configured backend, offer the rig-switch
    catalogue pairs when a catalogue answers, else the probed rows. Returns
    what the rest of the page needs. Gateway mode never comes here — see
    rig_gateway.sidebar(). `alert` is where an error that stops the page goes.
    """
    # Probe every backend so the picker can list its models and mark the ones
    # that are down; llm_backend caches the rows for 60 s and the refresh
    # button forces a re-probe on the next run. The press also drops the
    # rig-switch catalog cache so the picker sees the machines as they are.
    if st.button("Re-check servers", icon=":material/refresh:", width="stretch"):
        st.session_state["_recheck"] = True
        rig_switch.invalidate_catalogs()
    rows = llm_backend.backend_status(cfg, force=st.session_state.pop("_recheck", False))
    if not rows:
        alert.info(llm_backend.setup_problem(cfg) or llm_backend.SETUP)
        st.stop()

    # Backends whose model ids (from /v1/models) match a configurable
    # restricted pattern are visible to RIG_SWITCH_OWNERS only — a
    # clean label/url serving a restricted model is hidden too.
    is_owner = rig_switch.is_owner(user_email, cfg)
    if not is_owner:
        rows = [r for r in rows
                if not rig_switch.models_restricted(r.get("models"), cfg)]
        if not rows:
            alert.error("No model servers are configured.")
            st.stop()

    # Catalog mode: when any rig-switch instance answers GET /api/catalog the
    # Backend dropdown becomes machine · engine pairs and the Model dropdown
    # the catalogue of that machine. Picking a model the machine is not
    # running auto-switches that instance (every safeguard is per instance:
    # hold window, lock, token, dev guard). When no catalogue answers (older
    # rig-switch, dev guard) the probed-row picker below is used unchanged.
    pairs = _catalog_pairs(rig_switch.instances(cfg), cfg)

    if pairs:
        plabels = [p[0] for p in pairs]
        if st.session_state.get("backend_picker") not in plabels:
            st.session_state["backend_picker"] = plabels[0]
        picked = st.selectbox("Server", plabels, key="backend_picker")

        # Outcome of the last switch (refusal verbatim, success, error), kept
        # in session_state until dismissed so it survives reruns.
        _render_switch_result()

        _label, inst, cat, engine = pairs[plabels.index(picked)]
        machine = str(cat.get("machine") or _label.split(" · ")[0])

        cm_models = _catalog_chat_models(cat, engine, cfg, is_owner)
        if not cm_models:
            alert.error("No chat models are available to you on this server — "
                     "check its configuration (`allowed_models`).")
            st.stop()

        # Default pick: the configured `model` when the catalogue knows it,
        # else whatever the machine runs now, else the first entry.
        preferred = cfg.get("model")
        default_i = next((i for i, m in enumerate(cm_models)
                          if preferred and preferred in (m.get("id"), m.get("label"))),
                         None)
        if default_i is None:
            default_i = next((i for i, m in enumerate(cm_models)
                              if m.get("state") == "active"), 0)
        options = [f"{m.get('label') or m.get('id')} ({m.get('id')})"
                   + (" — not installed" if m.get("state") == "missing" else "")
                   for m in cm_models]
        selected_opt = st.selectbox("Model", options, index=default_i)
        cm = cm_models[options.index(selected_opt)]
        st.caption(f"Server **{machine}** · engine **{engine}** · "
                   f"{_state_word(cm.get('state'))}")

        # Auto-switch on model pick — only when the pick changed, the machine
        # is not already running it, and this process may switch
        # (can_auto_switch: token + dev guard). "missing" models are never
        # switched to: their unit is not installed.
        pick_key = f"{machine}::{engine}::{cm.get('id')}"
        prev_pick = st.session_state.get("_last_model_pick")
        st.session_state["_last_model_pick"] = pick_key
        if (prev_pick is not None and prev_pick != pick_key
                and cm.get("state") != "missing"
                and rig_switch.can_auto_switch(cfg)
                and rig_switch.current(cfg, inst) != cm.get("id")):
            _run_rig_switch(cm["id"], who=user_email, inst=inst)

        # Where to talk to the model: the probed backend row whose URL port
        # matches the catalogue model's port. With no match the catalogue id
        # goes out as the model name and sending errors with a caption.
        row = _transport_row(cm, rows)
        selected_model = (row["models"] or [cm["id"]])[0] if row and row["ok"] \
            else cm["id"]
        caps = llm_backend.model_caps(cfg, selected_model)
    else:
        # --- Fallback picker: probed backend rows (unchanged behaviour) ---
        labels = [(r["label"] or r["url"]) + ("" if r["ok"] else " — unreachable")
                  for r in rows]
        first_ok = next((i for i, r in enumerate(rows) if r["ok"]), 0)
        if st.session_state.get("backend_picker") not in labels:
            st.session_state["backend_picker"] = labels[first_ok]
        picked = st.selectbox("Server", labels, key="backend_picker")
        row = rows[labels.index(picked)]

        # Outcome of the last switch (refusal verbatim, success, error), kept
        # in session_state until dismissed so it survives reruns.
        _render_switch_result()

        # Auto-switch for every signed-in user: when the picked backend changes
        # to one that maps to a main-rig target that is not running, switch the
        # rig to it (keep_default: only start/stop; server-side token, no force
        # path). Rendered before the unreachable stop below — starting a downed
        # backend is exactly what the switch is for. The first pick of a
        # session never switches; only a change of the picker does.
        label_key = row["label"] or row["url"]
        prev = st.session_state.get("_last_backend_picked")
        st.session_state["_last_backend_picked"] = label_key
        if prev is not None and prev != label_key and rig_switch.can_auto_switch(cfg):
            target = rig_switch.target_for_label(row["label"], row["url"])
            if target and rig_switch.current(cfg) != target:
                _run_rig_switch(target, who=user_email)

        if not row["ok"]:
            alert.error(f"Server **{row['label'] or row['url']}** is unreachable: "
                     f"{row['err'] or 'no response'}")
            st.stop()
        st.caption(f"Server: **{row['label'] or '?'}** · {row['url']}")

        # `allowed_models` in config.json limits the dropdown, so picking a model
        # that would evict the one already loaded on the rig is not possible.
        names = sorted(row["models"] or [])
        allowed = cfg.get("allowed_models") or []
        if allowed:
            names = [m for m in names if m in allowed]
        if not is_owner:
            names = [m for m in names if not rig_switch.is_restricted(m, cfg)]
        if not names:
            alert.error("None of the permitted models are installed on this server.")
            st.stop()

        preferred = cfg.get("model")
        selected_model = st.selectbox(
            "Model", names,
            index=names.index(preferred) if preferred in names else 0,
        )
        caps = llm_backend.model_caps(cfg, selected_model)


    return {"row": locals().get("row"), "cm": locals().get("cm"),
            "machine": locals().get("machine"), "engine": locals().get("engine"),
            "selected_model": selected_model, "caps": caps}


# --- SIDEBAR: BACKEND, MODEL & GENERATION ---
GATEWAY = rig_gateway.enabled()
# The Web access switch (gateway mode only): remembered per signed-in user in
# the Firestore profile, default ON. Off means the request carries no tools.
web_on = False
# User mode: gateway mode on, session not in admin mode. The picker is the
# one Model list, and vision is shown in one place only — the upload itself.
USER_MODE = bool(GATEWAY and not ui_mode.is_admin(USER_EMAIL))


def session_toolset():
    """This session's MCP tools: the list is read from the proxy once, on the
    first answer that uses tools — not on every message, and never at import."""
    ts = st.session_state.get("_mcp_toolset")
    if ts is None:
        ts = mcp_tools.Toolset(serper_key=lambda: session_store.get_serper_key(_cfg),
                               count=rig_gateway.count_request)
        st.session_state["_mcp_toolset"] = ts
    return ts


_alert = st.container()             # above the chat: why the page stops, if it does
with st.sidebar:
    if not session_store.running_as_page():
        theme.brand()               # the hub draws it above its own links
    _chats_slot = st.container(gap="xxsmall")       # the chats, drawn after the turn
    _model_fold = theme.fold("model")
    _load_slot = st.container()     # what a stopped pick needs is not folded away
with _model_fold:
    if GATEWAY:
        # One gateway, one picker, one place that decides what this key may
        # use: no backend list, no rig-switch token, no engine URL is read.
        # Admin mode gets the detailed machine/engine picker; user mode the
        # one Model list (and its Server box for cross-machine families).
        pick = (rig_gateway.sidebar_user if USER_MODE else rig_gateway.sidebar)(_cfg, _alert)
        row = cm = None
        selected_model, caps = pick.model, pick.caps
    else:
        pick = None
        _got = _direct_sidebar(_cfg, USER_EMAIL, _alert)
        row, cm = _got["row"], _got["cm"]
        machine, engine = _got["machine"], _got["engine"]
        selected_model, caps = _got["selected_model"], _got["caps"]
    can_see = "vision" in caps
    can_think = "thinking" in caps
    if not GATEWAY:     # the gateway's pickers say it themselves
        st.caption(" · ".join(w for w in ("vision", "thinking", "tools") if w in caps)
                   or "text only")

    # Whether the reasoning is open while it arrives. A setting without a switch on the
    # page: "stream_reasoning" in config.json. Folded unless that says otherwise.
    show_thinking = can_think and bool(_cfg.get("stream_reasoning"))

    if GATEWAY:
        # The tool switch: on (the default), a question that needs the web is
        # answered with web_search/fetch_url tool calls; off sends no tools at
        # all. Remembered per signed-in user, so it survives sessions.
        web_on = st.toggle(
            "Web access",
            value=session_store.load_web_access(fs_client, USER_EMAIL),
            key="chat_web_access_toggle",
            help="Let the model search the web and read pages to answer. "
                 "Off: questions are answered without any tool.",
        )
        if st.session_state.get("_web_access_saved") != web_on:
            st.session_state["_web_access_saved"] = web_on
            session_store.save_web_access(fs_client, USER_EMAIL, web_on)

    if GATEWAY:
        # A stopped pick gets the explicit Load model door (with the note and
        # the context-length warning) instead of loading silently on send.
        # The conversation estimate is coarse on purpose: ~4 characters a
        # token, enough to say "you are outgrowing this window", not enough
        # to bill anyone.
        _conv_tokens = sum((len(str(m.get("content") or ""))
                            + sum(len(budget.sent_text(r)) for r in m.get("attachments") or [])) // 4
                           for m in st.session_state.get(MSG_KEY, [])
                           if isinstance(m, dict))
        with _load_slot:
            rig_gateway.render_load_panel(pick, cfg=_cfg,
                                          conversation_tokens=_conv_tokens)

    if USER_MODE:
        # Vision in one place: the upload appears only for a model that can
        # see (for an any/ entry, only when every member can — the gateway's
        # weakest-member rule), and nowhere is vision labelled.
        if can_see:
            st.caption("Attach images or documents directly in the chat box below.")
        # The map is drawn in the sidebar block after the chat turn instead:
        # an any/ entry on Auto highlights the machine that gave the answer,
        # which is only known once the reply has come back.
    else:
        st.caption("Attach images or documents directly in the chat box below.")
        if not can_see:
            st.caption(f"`{selected_model}` cannot read images — choose a model with "
                   "image support to send one.")
        if not (_cfg.get("gcs_bucket") or "").strip():
            st.caption("Image storage is not configured — images last for this browser session only.")

# --- MAIN CHAT INTERFACE ---
# --- C6: the chat's name, prominent at the top of the chat -------------------
# Derived from the first user message until the user renames it (pencil opens
# the name box; Save or Enter commits, Esc cancels). The chosen name is saved
# with the session, so the list and a reload show the same name.
#
# The name lives in a slot (_name_slot) inside the name column. The first
# message is appended *after* this point in the script, so the slot is refilled
# right after that append (in the send handler) — otherwise the heading would
# still say "New chat" while the message it summarises is already on screen.
# The pencil button and the name box are rendered once, outside the slot:
# re-creating them would hit their widget keys a second time in one run.
# On the right of the same line: the model, as a chip.
_left, _right = st.container(key="aiui_chat_head").columns(
    [3, 2], vertical_alignment="center")
_head = _left.container(horizontal=True, wrap=False, gap="xsmall", vertical_alignment="center")
_name_slot = _head.container(width="content").empty()
with _name_slot:
    st.subheader(chat_name(), anchor=False, width="content")
if _head.button("", icon=":material/edit:", type="tertiary", key=f"{APP_ID}_rename_btn",
                help="Rename this chat", on_click=_rename_open):
    pass
with _right.container(horizontal=True, horizontal_alignment="right"):
    if GATEWAY:
        _m = pick.listing.get("entry") or {}
        theme.model_chip(rig_gateway.label_of_model(selected_model) or selected_model,
                         str(_m.get("group") or "") if USER_MODE else pick.label,
                         {"active": "ok", "": "off"}.get(pick.state, "warn"))
    else:
        theme.model_chip(selected_model, str((row or {}).get("label") or machine or ""),
                         "ok" if row and row.get("ok") else "warn")
if st.session_state.get(RENAME_EDIT_KEY):
    # A form, so the typed name is only committed when the form is submitted:
    # Save (or Enter in the box) commits it, Cancel or Esc discards the draft.
    # Both are callbacks, running before the script body, so the box state is
    # already settled when this renders.
    with st.form(f"{APP_ID}_rename_form", border=False, width=640):
        st.text_input("Chat name", key=RENAME_INPUT_KEY,
                      placeholder="Name this chat…",
                      label_visibility="collapsed")
        theme.save_or_cancel(f"{APP_ID}_rename_save", f"{APP_ID}_rename_cancel",
                             on_cancel=_cancel_rename, on_save=_commit_rename)


if GATEWAY:
    if pick.starting:
        st.caption("Not running: the first message starts it (about 2 minutes)")
elif row:
    st.caption(f"Connected to {row['label'] or 'the server'} at {row['url']}")
else:
    st.caption(f"Catalogue pick: **{machine} · {engine}** — no server serves "
               f"this machine's port ({cm.get('port')}); messages will fail "
               "until one does.")

# Initialize chat history
if MSG_KEY not in st.session_state:
    st.session_state[MSG_KEY] = []
if SID_KEY not in st.session_state:
    st.session_state[SID_KEY] = None

# Display chat history. With a compaction stored, the turns it summarized
# (everything before the cut) show collapsed as "earlier messages
# (compacted)" — the originals are never deleted, only folded away.
# A summary belongs to the chat it was made of: whatever way that chat was left
# (New chat, another one opened, deleted, resumed), it must not go with the next.
_compact = st.session_state.get("compact") or {}
if _compact and _compact.get("sid") != st.session_state[SID_KEY]:
    del st.session_state["compact"]
    _compact = {}
_cut = int(_compact.get("cut") or 0)
_hist = st.session_state[MSG_KEY]


def _render_message(n, message):
    with theme.message(message["role"], n):
        if message.get("content"):
            chat_nav.text(n).markdown(message["content"])
        if GATEWAY:
            render_images(message.get("steps") or [])
            render_steps(message.get("steps") or [], n, admin=not USER_MODE)
            render_unavailable(message.get("steps"))
            render_sources(message.get("steps"))
        line, tip = "", None
        if message.get("answered_by") and GATEWAY:
            # The machine and model that answered, stored with the turn so a
            # reloaded session shows what answered it, not today's pick.
            line = rig_gateway.answered_caption(
                str(message["answered_by"]),
                model=str(message.get("answered_model") or ""),
                speed=message.get("speed"), usage=message.get("usage"),
                limit=message.get("context_max"))
            tip = rig_gateway.answered_tooltip(message.get("speed")) or None
        attachments.render(_cfg, message.get("attachments"))
        chat_nav.foot(n, message.get("content"), line, tip)


if _cut:
    with st.expander("earlier messages (compacted)", expanded=False):
        for _n, message in enumerate(_hist[:_cut]):
            _render_message(_n, message)
for _n, message in enumerate(_hist[_cut:], _cut):
    _render_message(_n, message)

# The context meter: how full the model's window is after the last reply.
# Used = the engine's own count for the last reply (prompt + completion);
# max = the window the model declares — the engine's /v/models entry in
# direct mode, the cached catalogue or config.json's `model_context` table
# through the gateway. A number nobody gave is a dash. Drawn again once a reply
# has arrived, so it is about the answer on screen.
_max_ctx = rig_gateway.context_window(
    selected_model,
    entry=(llm_backend.model_detail(_cfg, row["backend"], selected_model)
           if not GATEWAY and row else None),
    cfg=_cfg)
_input, _under_input = footer.input_slots()
chat_nav.latest()
_meter = _under_input.container(horizontal=True, wrap=False, vertical_alignment="center")
_meter_slot = _meter.empty()


def draw_meter():
    messages = st.session_state[MSG_KEY]
    usage = next((m["usage"] for m in reversed(messages)
                  if isinstance(m.get("usage"), dict)), None)
    used = rig_gateway.context_used(usage) if usage else None if messages else 0
    share = (used or 0) / _max_ctx if _max_ctx else 0
    with _meter_slot:
        theme.context_meter(used, _max_ctx,
                            "#F87171" if share >= METER_RED
                            else "#F5A524" if share >= METER_AMBER else "#3DD6B5")


draw_meter()

# --- COMPACT: the model summarizes every turn except the last four; from the
# next message on, what is sent becomes [summary] + those last four turns.
# The originals stay in the stored session, collapsed under "earlier messages
# (compacted)"; compacting again folds a bigger span. The summary lives in
# the session only: a reloaded session sends its full history again.
if _meter.button("compact", key="compact_btn", type="tertiary",
             help="Have the model summarize every turn except the last "
                  "four. From the next message on, the chat sends that "
                  "summary plus the last four turns; the originals stay "
                  "stored, collapsed."):
    _hist = st.session_state[MSG_KEY]
    # Everything except the last four turns: up to the fourth-from-last user
    # message. Four turns or fewer leave nothing to summarize.
    _users = [i for i, m in enumerate(_hist) if m.get("role") == "user"]
    _cut = _users[-4] if len(_users) > 4 else -1
    if _cut < 0:
        st.error("Nothing to compact yet — the conversation has four "
                 "turns or fewer.")
    else:
        _excerpt = "\n".join(
            f"{m.get('role', 'user')}: {m.get('content') or ''}"
            for m in _hist[:_cut])
        if GATEWAY:
            _client, _cerr = rig_gateway.client(_cfg)
        else:
            _client, _backend, _cerr = llm_backend.chat_client(
                _cfg, backend=row["backend"] if row else None)
        if _client is None:
            st.error(f"Cannot reach the model server: {_cerr}")
        else:
            with st.status("Compacting…", expanded=False):
                try:
                    _resp = _client.chat.completions.create(
                        model=selected_model,
                        messages=[{"role": "user",
                                   "content": COMPACT_PROMPT + "\n\n" + _excerpt}],
                        temperature=TEMPERATURE)
                    _summary = ((_resp.choices[0].message.content) or "").strip()
                except Exception as e:
                    _summary, _cerr = "", str(e)
            if _summary:
                st.session_state["compact"] = {
                    "sid": session_id(), "cut": _cut, "summary": _summary,
                    "count": len([i for i in _users if i < _cut])}
                st.rerun()
            else:
                st.error("The model returned no summary; nothing was "
                         "compacted." + (f" ({_cerr})" if _cerr else ""))
if _compact:
    st.caption(f"{_compact['count']} turn"
               f"{'s' if _compact['count'] != 1 else ''} compacted — the "
               f"next message sends that summary plus the last four turns. "
               f"The originals stay stored, collapsed above.")


def system_text(with_files):
    """The system message of a request."""
    return tool_loop.system_prompt(
        SYSTEM_PROMPT, web_on, context=_max_ctx,
        shops=web_on and shopping.NAME in session_toolset().names()) + (
        DOCUMENT_PROMPT if with_files else "")


def to_send():
    """The stored turns that go to the model. With a compaction stored, that is
    [summary] + the turns from the cut on (the last four at compact time, plus
    anything appended since); the summarized originals stay stored and collapsed,
    and never ride along raw again."""
    turns = st.session_state[MSG_KEY]
    if not _compact:
        return turns
    return [{"role": "user", "content": "earlier messages (compacted):\n" + _compact["summary"]},
            *turns[_compact["cut"]:]]


def tools_text():
    return json.dumps(session_toolset().schemas()) if GATEWAY and web_on else ""


def token_rates():
    return budget.Rates(token_table.ratios(_cfg, selected_model))


def learn_rate(system, turns, counted):
    """Tell the shared table what the engine counted for a request of these texts."""
    token_table.learn(_cfg, selected_model, budget.sample(
        [(None, system), (None, tools_text()), *budget.text_parts(turns)], counted))


def count_files(records):
    """{id(record): budget.Rates} of the files that the model's engine counted."""
    if not GATEWAY or pick.starting:
        return {}
    exact, rates = {}, token_rates()
    for r in records:
        if r.get("text"):
            count = rig_gateway.count_tokens(selected_model, r["text"], _cfg)
            if count is None:
                break                   # nor will it count the others
            exact[id(r)] = rates.counted(r["text"], count, r.get("ext") or "")
    return exact


def tokens_without_files(prompt, records, history):
    """What a request holds besides the new files' text."""
    images = MAX_IMAGES_IN_CONTEXT if can_see else 0
    rates = token_rates()
    fixed = rates.tokens(system_text(True)) + rates.tokens(tools_text(), "json")
    new = {"content": prompt, "attachments": [r for r in records if not r.get("text")]}
    return (budget.of_history(history, fixed, images, counted=not _compact, rates=rates)
            + budget.of_messages([new], images, rates))


def why_not_send(prompt, records):
    """Settle how much of each new file goes with this message (budget.fit). Returns a
    sentence when the message must not be sent at all, else None."""
    history = to_send()
    taken = tokens_without_files(prompt, records, history)
    left = gateway_admin.remaining_today(USER_EMAIL) if GATEWAY else None
    # A token is at least a byte: what fits even so need not be counted.
    window = _max_ctx or budget.UNKNOWN_WINDOW
    most = taken + sum(budget.size(r.get("text")) + budget.FILE_TOKENS for r in records)
    exact = count_files(records) if most > min(window - budget.reserved(window),
                                               window if left is None else left) else {}
    why, needed = budget.fit(records, taken, _max_ctx, starting=bool(GATEWAY and pick.starting),
                             rates=token_rates(), exact=exact)
    return why or budget.overflow(history, needed, _max_ctx) or budget.over_quota(needed, left)


def has_images(messages):
    return any(part["type"] != "text" for m in messages[1:] for part in m["content"])


def not_sent(why, prompt, records):
    """End this run, and say why on the next one. If the message is in the chat already,
    it is taken out: it would be refused again with every later one."""
    turns = st.session_state[MSG_KEY]
    if len(turns) > _turns_before:
        del turns[_turns_before:]
    st.session_state[NOT_SENT_KEY] = {"why": why, "text": prompt,
                                      "files": [r["name"] for r in records]}
    st.rerun()


# --- CHAT LOGIC ---
_turns_before = len(st.session_state[MSG_KEY])
# A message that was not sent is not in the chat: why, and the text to send again.
_not_sent = st.session_state.pop(NOT_SENT_KEY, None)
if _not_sent:
    st.error(_not_sent["why"])
    if _not_sent["files"]:
        st.caption("Attach again to resend: " + ", ".join(f"`{n}`" for n in _not_sent["files"]))
    if _not_sent["text"]:
        with st.expander("Your message, to copy"):
            st.code(_not_sent["text"], language=None, wrap_lines=True, height=200)

# The upload itself is the signal: in user mode it appears only for a model
# that can see, and a model that cannot offers no files at all.
_chat_files = ({"accept_file": "multiple", "file_type": attachments.ACCEPTED_EXTS}
               if not (USER_MODE and not can_see) else {})
if user_input := _input.chat_input("How can I help you today?", **_chat_files):
    # With accept_file set, st.chat_input returns a ChatInput (text + files);
    # without it, a plain string. Handle both — a text-only model in user mode
    # offers no upload, and its sends must not crash.
    _text = getattr(user_input, "text", user_input)
    _files = getattr(user_input, "files", None) or []
    prompt = (_text or "").strip() if isinstance(_text, str) else ""
    records = attachments.read(_files)
    _why = why_not_send(prompt, records)
    if _why:
        not_sent(_why, prompt, records)
    store_err = attachments.store(_cfg, USER_EMAIL, session_id(), records) if records else None

    # 1. Display user message
    _n = len(st.session_state[MSG_KEY])
    with theme.message("user", _n):
        if prompt:
            chat_nav.text(_n).markdown(prompt)
        files_slot = st.empty()         # drawn again if more has to be cut
        with files_slot.container():
            attachments.render(_cfg, records)
        chat_nav.foot(_n, prompt)
    if store_err:
        st.warning(store_err)
    if records and not can_see and any(r["kind"] == "image" for r in records):
        st.warning(f"`{selected_model}` cannot read images — the image was not "
                   "sent. Pick a model with image support and ask again.")

    # 2. Add to session history. Only the typed text and attachment *metadata*
    #    are stored; document text rides along, so that a reloaded session is still
    #    answerable (session_store puts a long one in the bucket), image bytes never do.
    st.session_state[MSG_KEY].append({
        "role": "user",
        "content": prompt,
        "attachments": attachments.persistable(records),
    })
    # The name at the top rendered before this send, so if this was the first
    # message it still reads "New chat". Refill the slot with the name derived
    # from what was just appended, in place.
    with _name_slot:
        st.subheader(chat_name(), anchor=False, width="content")

    # 3. Generate response
    with theme.message("assistant", _n + 1):
        # The status goes up *before* the request, not on the first chunk: with a
        # thinking model nothing streams back until the reasoning is done, and
        # with a cold model nothing streams until it is in VRAM. Either way the
        # bubble would otherwise sit blank for a long time with no sign of life.
        # It lives in its own slot so it can be removed again if the model turns
        # out to have no reasoning to show.
        status_slot = st.empty()
        # A model that is not running takes about two minutes to load before the
        # first token, through the gateway or not: say so instead of sitting
        # silent under "Thinking…".
        waiting = bool(GATEWAY and pick.starting)
        status = status_slot.status(
            f"Starting `{selected_model}` (about 2 minutes)…" if waiting
            else "Thinking…",
            expanded=show_thinking)
        thinking_placeholder = status.empty()
        response_placeholder = chat_nav.text(_n + 1).empty()
        busy_slot = st.empty()      # a slow tool at work, under what is written so far
        full_response = ""
        reasoning = ""

        if not GATEWAY and row is None:
            # Catalogue pick with no probed backend behind its port: nothing
            # to send to. Guard here rather than earlier so the model list and
            # badges still render.
            st.error(f"No server serves `{selected_model}` on this machine "
                     f"(port {cm.get('port')}) — pick another model or "
                     f"check the server.")
            st.stop()

        if GATEWAY:
            # Never send a request the gateway would refuse: a stopped model
            # on a key without --switch. The picker already greys those out;
            # this is the net for a pick that slipped through (e.g. held in
            # the session from before the catalogue state changed).
            _why = rig_gateway.send_block(selected_model, pick.state)
            if _why:
                st.error(_why)
                st.stop()

        try:
            if GATEWAY:
                client, client_err = rig_gateway.client(_cfg)
                _backend = None
            else:
                client, _backend, client_err = llm_backend.chat_client(_cfg,
                                                                       backend=row["backend"])
            if client is None:
                st.error(f"Cannot reach the model server: {client_err}")
                st.stop()
            def request():
                """What is sent now: made again when a file had to be cut further."""
                # No reasoning/think flags are sent: the chat template on the rig
                # rejects extra reasoning knobs, and thinking models reason anyway.
                # With the tools on the model is also told today's date and that a
                # tool result beats what it remembers from training.
                return ([{"role": "system", "content": system_text(
                            any(m.get("attachments") for m in st.session_state[MSG_KEY]))}]
                        + attachments.openai_messages(
                            _cfg, to_send(),
                            send_images=can_see, max_images=MAX_IMAGES_IN_CONTEXT))

            answered_by = ""
            # The catalogue name of the model that answered — set in the gateway
            # branch below; empty outside it, so the turn simply carries none.
            answered_model = ""
            speed = None
            # What the engine counted for this turn's final request — the
            # context meter's "used". None when no round sent a usage tail.
            usage = None
            steps = []
            no_tool_support = False
            # The Reasoning box streams live: every delta is written into it
            # the moment it arrives, collapsed or open (turn_view) — the
            # "stream_reasoning" setting only decides whether the box starts
            # expanded. The status relabels on the first delta, and settles
            # when the first answer piece comes (the box is final then).
            def _first_reasoning(text):
                status.update(label="Reasoning…")

            def _first_content(reasoning_so_far):
                settle_status(status_slot, status, thinking_placeholder, reasoning_so_far)

            def _busy(text):
                if text:
                    busy_slot.status(text)
                else:
                    busy_slot.empty()

            def ask(messages):
                """(reasoning, answer, steps, done): one turn, drawn as it comes."""
                if GATEWAY:
                    # The tool loop: ask, run any tool call the model asks for
                    # (assembled from the streamed deltas), ask again — at most 8
                    # rounds, then one last request that keeps the tool list but
                    # asks for tool_choice "none", so the model must answer. Rounds
                    # that only read pages have a limit of their own (ReadBudget). The
                    # tools are the session's allowlisted MCP ones plus fetch_url.
                    # The gateway names the machine that answered in
                    # X-Rig-Machine; the loop picks it up from every round.
                    return turn_view.render_events(
                        tool_loop.run_answer(client, selected_model, messages,
                                             temperature=TEMPERATURE,
                                             tools_enabled=web_on,
                                             toolset=session_toolset(),
                                             context=_max_ctx),
                        thinking_placeholder, response_placeholder,
                        on_first_reasoning=_first_reasoning,
                        on_first_content=_first_content, on_busy=_busy)
                stream = client.chat.completions.create(
                    model=selected_model, messages=messages,
                    stream=True, temperature=TEMPERATURE,
                    # The usage tail: what the engine counted for this
                    # request — the context meter's "used".
                    stream_options={"include_usage": True})
                # Thinking models stream their reasoning in `reasoning_content`;
                # plain models never set it, and the box stays empty for them.
                thought, answer, tail = turn_view.render_stream(
                    stream, thinking_placeholder, response_placeholder,
                    on_first_reasoning=_first_reasoning,
                    on_first_content=_first_content)
                return thought, answer, [], {"usage": tail}

            messages = request()
            try:
                reasoning, full_response, steps, done = ask(messages)
            except Exception as e:
                # Longer than the engine's context after all: cut by what it says it was
                # over, and send once more. Not after a tool ran: it would run again.
                refused = budget.too_long(getattr(e, "body", None))
                if refused is None or getattr(e, "tools_ran", 0):
                    raise
                if refused.counted and not has_images(messages):
                    learn_rate(messages[0]["content"], to_send(), refused.counted)
                if not budget.refit(records, tokens_without_files(prompt, records, to_send()[:-1]),
                                    refused, _max_ctx, token_rates()):
                    not_sent(budget.still_too_long(refused, _max_ctx), prompt, records)
                st.session_state[MSG_KEY][-1]["attachments"] = attachments.persistable(records)
                with files_slot.container():
                    attachments.render(_cfg, records)
                messages = request()
                try:
                    reasoning, full_response, steps, done = ask(messages)
                except Exception as again:
                    refused = budget.too_long(getattr(again, "body", None))
                    if refused is None or getattr(again, "tools_ran", 0):
                        raise
                    not_sent(budget.still_too_long(refused, _max_ctx), prompt, records)

            usage = done.get("usage") or None
            if GATEWAY:
                answered_by = done.get("machine", "")
                # The model that answered, by its catalogue name — stored with
                # the turn so a reloaded session shows it, not today's pick.
                answered_model = rig_gateway.label_of_model(selected_model)
                no_tool_support = done.get("no_tool_support", False)
                # How fast this answer came, measured over the stream: the
                # final round's tokens per second and the wait to the first
                # word. The whole answer's time rides in the tooltip.
                speed = done.get("speed") or None

            response_placeholder.markdown(full_response)
            settle_status(status_slot, status, thinking_placeholder, reasoning)
            if GATEWAY:
                render_images(steps)
                render_steps(steps, _n + 1, admin=not USER_MODE)
                render_unavailable(steps)
                render_sources(steps)
                if no_tool_support and not st.session_state.get("_webtools_seen"):
                    # Once per session: the model answered without ever asking
                    # for a tool, so say so once and not under every reply.
                    st.session_state["_webtools_seen"] = True
                    st.caption("This model answered directly, without "
                               "using web tools.")
                if done.get("tool_choice_ignored") and not USER_MODE \
                        and not st.session_state.get("_tool_choice_seen"):
                    # The engine answered tool_choice "none" with a tool call
                    # anyway: the loop dropped it and ended the turn. An
                    # admin hears about it once per session — the user sees
                    # the answer, tool-call markup stripped.
                    st.session_state["_tool_choice_seen"] = True
                    st.caption("The model requested a tool after the round "
                               "limit — the call was dropped.")
            line, tip = "", None
            if answered_by or speed:
                # Which machine gave this answer — the gateway's own header,
                # under its display name — and how fast it was. Remembered for
                # the map drawn after this turn: an any/ entry on Auto
                # highlights the machine there.
                if answered_by:
                    st.session_state[rig_gateway.ANSWERED_KEY] = answered_by
                line = rig_gateway.answered_caption(answered_by, model=answered_model,
                                                    speed=speed, usage=usage, limit=_max_ctx)
                tip = rig_gateway.answered_tooltip(speed) or None
            chat_nav.foot(_n + 1, full_response, line, tip)

            # 4. Add assistant response to history. Reasoning is deliberately not
            #    stored: replaying it back to the model bloats the context and
            #    the chat templates do not expect it.
            turn = {"role": "assistant", "content": full_response}
            if answered_by:
                turn["answered_by"] = answered_by
            if answered_model:
                turn["answered_model"] = answered_model
            if speed:
                # Stored with the turn: a reloaded session says how fast its
                # answers were, not only the one just given.
                turn["speed"] = speed
            if usage:
                # Stored with the turn: the context meter reads the last
                # reply's numbers, and a reloaded session still shows them.
                turn["usage"] = usage
                if _max_ctx:        # the window of the model that answered, then
                    turn["context_max"] = _max_ctx
            if steps:
                turn["steps"] = steps
            st.session_state[MSG_KEY].append(turn)
            draw_meter()

            # 5. Persist the session to Firestore. Saving drops the cached
            #    list in the same step, so the sidebar shows the new name on
            #    the next run rather than up to the TTL later. The name is
            #    chat_name(): what the user typed, or — until they rename —
            #    the first user message, as always.
            if fs_client is not None:
                try:
                    session_cache.save(
                        fs_client, APP_ID, USER_EMAIL, session_id(),
                        chat_name(),
                        st.session_state[MSG_KEY],
                    )
                except Exception as e:
                    st.warning(f"Could not save the session: {e}")

            # 6. What the engine counted tells how much text fits next time. A count
            #    that also covers tool results or images is not of the text alone.
            if usage and not steps and not has_images(messages):
                learn_rate(messages[0]["content"], to_send()[:-1], usage.get("prompt_tokens"))

        except Exception as e:
            # Otherwise the indicator spins forever above the error message.
            status.update(label="Starting…" if waiting else "Thinking…",
                          state="error", expanded=False)
            ref = rig_gateway.refusal_from(e)
            if ref is not None:
                # The gateway's own words — a hold, a busy engine, a model this
                # key may not start — plus what is running right now. A 429 is
                # a limit instead: the person's own allowance, or the service
                # busy when the ceiling was never theirs.
                rig_gateway.show_refusal(ref, draft=prompt)
            else:
                st.error(f"Could not generate a response: {e}")

# --- SIDEBAR: SESSIONS, THEN THE MAP ---
# Rendered after the chat turn (Streamlit still places it in the sidebar), so a
# session saved during this run shows up right away instead of one click later,
# and an Auto answer highlights the machine that gave it in this same run.
# C7: the sessions list comes first and the map sits below it; the Enlarge
# button sits right under it.
def _new_chat():
    st.session_state[MSG_KEY] = []
    st.session_state[SID_KEY] = None
    st.session_state[NAME_KEY] = None
    st.session_state[RENAME_EDIT_KEY] = False


with _chats_slot:
    if fs_client is None:
        st.caption(f"Sessions disabled — {fs_err}")
        if dev_local.flag_set():
            # the same message as ever, plus the one line that says what to run
            st.caption("Local dev sessions: set `AIUI_GCP_PROJECT=<project>` and "
                       "run `gcloud auth application-default login`.")
    else:
        if st.button("New chat", icon=":material/add:", width="stretch"):
            _new_chat()
            st.rerun()

        # The list comes from the cache (session_cache): a plain rerun reads it
        # there and never touches Firestore. Only the first run in the TTL — or
        # one after a save or a delete — queries, and while that query runs the
        # area says so instead of sitting blank.
        with st.spinner("Loading your chats…"):
            saved_sessions, sessions_err = my_sessions()
        if sessions_err:
            st.caption(f"Sessions error: {sessions_err}")
        # why an open or a delete did not go as asked, kept over the rerun that redraws the list
        _problem = st.session_state.pop(f"{APP_ID}_problem", None)
        if _problem:
            st.error(_problem)
        chat_list.render(_cfg, fs_client, APP_ID, USER_EMAIL, saved_sessions, _new_chat)

with st.sidebar:
    if USER_MODE:
        # The map: one inline-SVG component, pins from /catalog, the server in
        # use highlighted. "Enlarge" opens the very same HTML in a large
        # dialog — one st.iframe, no script, no outside requests, catalogue
        # values escaped.
        _cat, _cerr = rig_gateway.catalog()
        if _cat:
            with theme.fold("map"):
                _in_use = rig_gateway.answered_machine(
                    pick.listing or {},
                    st.session_state.get(rig_gateway.ANSWERED_KEY, ""))
                # The frame is sized to the map (server_map.SIDEBAR_HEIGHT), so the
                # button below starts right under it — nothing may come between the
                # two, or the gap this fixes comes back.
                server_map.render(_cat, in_use=_in_use)
                if st.button("Enlarge", icon=":material/open_in_full:", key="map_enlarge",
                             help="Open the server map large"):
                    st.session_state["_map_enlarge"] = True
                if st.session_state.pop("_map_enlarge", False):
                    @st.dialog("Server map", width="large")
                    def _map_dialog():
                        server_map.render(_cat, in_use=_in_use, height=MAP_DIALOG_HEIGHT)
                    _map_dialog()
    if GATEWAY and not USER_MODE:
        # Admin mode: take a machine out of service (or back), with the note
        # users see in the menu and in a refused chat (rig-gateway M1).
        gateway_admin.render_machines()
    if ui_mode.is_admin(USER_EMAIL):
        st.divider()
        access.render_users(_cfg, USER_EMAIL)
    if GATEWAY:
        theme.machine_cards(rig_gateway.machine_cards())
    if not session_store.running_as_page():
        ui_mode.render_foot(USER_EMAIL)     # else the hub draws it
