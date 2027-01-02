"""Account — the hub page about the signed-in person and what is kept of them.

A page of `hub.py` (`/account`), in user and admin mode. The one identity here
is the address `session_store.require_login()` returned: every read, rename and
delete is made for it, and nothing the page sends can name another.

One function per section, in page order at the bottom of the file; a new one
(an "Encryption key", say) is a function and a line there.
"""
import os
import sys
import time

import streamlit as st

# python/ holds the shared modules; already on sys.path when this runs as a page
# of hub.py, but not when the file is run on its own.
PY = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PY)
import account_home
import agents_store
import attachments
import dev_local
import export_chats
import goto_section
import session_cache
import session_store
import theme
import times
import ui_mode
import unlock
import vault
from account import api_keys, encryption_key

APP_ID = "account"

# The chat page's own settings: the project and bucket its sessions are in.
_cfg = session_store.load_config(os.path.join(PY, "chat"))

if not session_store.running_as_page():
    st.set_page_config(page_title=theme.TITLE, page_icon=theme.ICON, layout="wide")
    theme.apply()

# Re-checked here, so the page is private when opened by URL too.
USER_EMAIL = session_store.require_login(_cfg)
unlock.require_unlocked(USER_EMAIL)


def who_you_are():
    st.markdown(f"Signed in as **{USER_EMAIL}**")
    dev = dev_local.flag_set()      # no Google session to sign out of
    if st.button("Sign out", key=f"{APP_ID}_sign_out", disabled=dev,
                 help="Dev mode: there is no Google session." if dev else None):
        st.logout()
    st.markdown(f"Your chats are saved in {_cfg.get('stored_in') or 'Google Cloud'}"
                + (", encrypted with your key: the administrator cannot read what is stored."
                   + (" Some older chats or images may not be encrypted yet; that is tried "
                      "again each time you unlock." if st.session_state.get(unlock.OLDER_LEFT_KEY)
                      else "") if vault.is_open(USER_EMAIL) else
                   ". The administrator can technically read them until encryption is enabled."))


# --- the time zone --------------------------------------------------------------

ZONE_KEY = f"{APP_ID}_zone"
BROWSERS = "browser"            # the choice that is no zone: whatever the browser says


def zone_chosen():
    """A callback: keep it, and let the agents' schedules follow."""
    client, _ = session_cache.fs_client(_cfg)
    asked = st.session_state[ZONE_KEY]
    try:
        name = times.choose(client, USER_EMAIL, None if asked == BROWSERS else asked)
    except Exception as e:
        st.session_state.pop(ZONE_KEY)      # it shows what is so
        st.session_state[RESULT_KEY] = (False, f"Your time zone could not be saved: {e}")
        return
    moved = failed = 0
    if client is not None:          # also if it is the same: what could not follow last time does now
        try:
            moved, failed = agents_store.follow_zone(client, USER_EMAIL, agents_store.keys(_cfg), name)
        except Exception as e:
            print(f"[aiui:agents] zone: {type(e).__name__}", flush=True)
            failed = 1
    st.session_state[RESULT_KEY] = (not failed, f"Times are now shown in {name.replace('_', ' ')}."
                                    + (f" The schedule of {plural(moved, 'agent')} follows it." if moved else "")
                                    + (" The schedule of some agents could not be changed: choose the zone again." if failed else ""))


def time_zone():
    st.subheader("Time zone")
    st.session_state.setdefault(ZONE_KEY, times.mine() if times.chosen() else BROWSERS)
    st.selectbox("Times are shown in", [BROWSERS, *times.names()], key=ZONE_KEY, on_change=zone_chosen,
                 help="When you choose another, the schedules of your agents follow it.",
                 format_func=lambda n: f"This browser's zone ({(times.of_browser() or times.TZ).replace('_', ' ')})"
                 if n == BROWSERS else n.replace("_", " "))
    st.markdown(f"It is {times.tagged(times.now())} there.", unsafe_allow_html=True)


# --- your chats --------------------------------------------------------------

RESULT_KEY = f"{APP_ID}_result"     # (ok, sentence) of the last action, for one rerun
RENAMING_KEY = f"{APP_ID}_renaming"
CONFIRM_KEY = f"{APP_ID}_confirm"   # the chats "Delete selected" is asking about
SHOWN_KEY = f"{APP_ID}_shown"
ROWS = 50
COLUMNS = [0.5, 5, 2.2, 1.2, 4]        # the last: what can be done with the chat
ARCHIVED = "search_ui"              # the Search Bot page, whose chats are kept to read
READING_KEY = f"{APP_ID}_reading"   # the archived chat that is open here
SHOWN_ARCHIVED_KEY = f"{APP_ID}_shown_archived"


def done(ok, sentence):
    """Say how an action went after the page has redrawn itself."""
    st.session_state[RESULT_KEY] = (ok, sentence)
    session_cache.invalidate()
    st.rerun()


def plural(n, noun):
    return f"{n} {noun}{'' if n == 1 else 's'}"


def delete(client, chats):
    """Delete these chats and their files, closing any that is open on its
    page. The store checks the owner of each."""
    deleted = files = untied = 0
    errors = []
    for c in chats:
        gone = attachments.delete_chat(_cfg, client, c["app"], USER_EMAIL, c["id"])
        deleted += gone.chat
        files += gone.files
        untied += gone.untied
        if gone.errors:
            errors.append(f"{c['title']}: {'; '.join(gone.errors[:3])}")
        else:
            # gone already (another tab, say) or gone now: not to be shown on
            session_store.close_in_page(c["app"], c["id"])
    text = f"Deleted {plural(deleted, 'chat')} and {plural(files, 'attached file')}."
    if errors:
        text += f" Could not delete {len(errors)}: " + "; ".join(errors[:3])
    if untied:
        text += " " + attachments.untied_sentence(untied)
    done(not errors and not untied, text)


def open_chat(client, c):
    try:
        data = session_store.load_session(client, c["app"], USER_EMAIL, c["id"])
    except Exception as e:
        done(False, f"Could not open the chat: {e}")
    if data is None:
        done(False, "That chat no longer exists.")
    session_store.open_in_page(c["app"], c["id"], data)
    st.switch_page("chat/app_chat.py")


def rename(client, c, title):
    title = title.strip()
    if not title:
        st.warning("A chat needs a name.")
        return
    try:
        renamed = session_store.rename_session(client, c["app"], USER_EMAIL, c["id"], title)
    except Exception as e:
        done(False, f"Could not rename the chat: {e}")
    st.session_state[RENAMING_KEY] = None
    if not renamed:
        done(False, "That chat no longer exists.")
    if st.session_state.get(f"{c['app']}_session_id") == c["id"]:
        st.session_state[f"{c['app']}_name"] = title
    done(True, "Renamed.")


def stop_renaming():
    """Cancel (or Esc): what was typed is not looked at."""
    st.session_state[RENAMING_KEY] = None


def read(client, c):
    """An archived chat under its line: to read, and nothing else."""
    try:
        data = session_store.load_session(client, c["app"], USER_EMAIL, c["id"])
        problem = None if data else "That chat no longer exists."
    except Exception as e:
        problem = f"Could not open the chat: {e}"
    with st.container(border=True, key=f"{APP_ID}_read"):
        if problem:
            st.error(problem)
        else:
            st.caption("Read-only")
            for n, m in enumerate(data["messages"]):
                with theme.message(m["role"], n):
                    if m.get("content"):
                        st.markdown(m["content"])
                    if m.get("warning"):
                        st.warning(m["warning"])
                    attachments.render(_cfg, m.get("attachments"))
        st.button("Close", key=f"{APP_ID}_read_close", on_click=reading, args=(None,))


def reading(ref):
    st.session_state[READING_KEY] = ref


def row(client, c):
    """One line of the table; returns whether it is selected. An archived chat opens
    here, to read, and is not renamed or pinned."""
    archived = c["app"] == ARCHIVED
    ref = f"{c['app']}_{c['id']}"
    cols = st.container(key=f"{APP_ID}_row_{ref}").columns(COLUMNS, vertical_alignment="center")
    selected = cols[0].checkbox("Select", key=f"{APP_ID}_select_{ref}",
                                label_visibility="collapsed")
    if st.session_state.get(RENAMING_KEY) == ref:
        with cols[1].form(f"{APP_ID}_form_{ref}", border=False):
            title = st.text_input("Name", value=c["title"], max_chars=200,
                                  key=f"{APP_ID}_title_{ref}", label_visibility="collapsed")
            if theme.save_or_cancel(f"{APP_ID}_save_{ref}", f"{APP_ID}_cancel_{ref}",
                                    on_cancel=stop_renaming):
                rename(client, c, title)
    else:
        # st.text: a title is whatever was typed, not markdown to render
        cols[1].text(c["title"])
    cols[2].markdown(times.tagged(c["updated_at"]), unsafe_allow_html=True)
    cols[3].text(str(c["messages"]) if c["readable"] else "—")
    actions = cols[4].container(horizontal=True, horizontal_alignment="right", gap="xxsmall",
                                key=f"{APP_ID}_actions_{ref}")
    if actions.button("Open", type="tertiary", key=f"{APP_ID}_open_{ref}",
                      disabled=not c["readable"],
                      on_click=reading if archived else None, args=(ref,) if archived else None):
        if not archived:
            open_chat(client, c)
    if archived and actions.button("Download", type="tertiary", key=f"{APP_ID}_download_{ref}",
                                   disabled=not c["readable"]):
        if collect(client, ref, (c["app"], c["id"])):
            st.rerun()
    if not archived and actions.button("Rename", type="tertiary", key=f"{APP_ID}_rename_{ref}",
                      disabled=not c["readable"] or st.session_state.get(RENAMING_KEY) == ref):
        st.session_state[RENAMING_KEY] = ref
        st.rerun()
    # one pinned before counts among the ten, so it can still be unpinned
    if (c["pinned_at"] or not archived) and actions.button("Unpin" if c["pinned_at"] else "Pin", type="tertiary",
                      key=f"{APP_ID}_pin_{ref}", **session_cache.pin_look(c)):
        problem = session_cache.toggle_pin(client, USER_EMAIL, c)
        done(not problem, problem or ("Unpinned." if c["pinned_at"] else "Pinned."))
    if actions.button("Delete", type="tertiary", key=f"{APP_ID}_delete_{ref}"):
        delete(client, [c])
    if archived:
        save_export(ref)
        if st.session_state.get(READING_KEY) == ref:
            read(client, c)
    return selected


# --- download all, or one archived chat -----------------------------------------------

# {"of": None or the archived chat's ref, "export", "drop_at": [per part]} until downloaded
EXPORT_KEY = f"{APP_ID}_export"
EXPORT_KEPT_S = 600                     # a ZIP nobody fetches
EXPORT_FETCH_S = 60                     # one the browser is fetching


def fetched(n):
    """Part n is on its way; the others get their full time again."""
    kept = st.session_state.get(EXPORT_KEY)
    if kept:
        now = time.time()
        kept["fetched"].add(n)
        kept["drop_at"] = [at if i in kept["fetched"] and i != n else
                           now + (EXPORT_FETCH_S if i == n else EXPORT_KEPT_S)
                           for i, at in enumerate(kept["drop_at"])]


@st.fragment(run_every="30s")
def drop_export():
    """Nothing is kept: each ZIP leaves the server's memory soon after its
    download, and in any case after EXPORT_KEPT_S."""
    kept = st.session_state.get(EXPORT_KEY)
    if not kept:
        return
    parts, now = kept["export"].parts, time.time()
    old = [i for i, part in enumerate(parts) if part and now >= kept["drop_at"][i]]
    for i in old:
        parts[i] = None
    if not any(parts):
        del st.session_state[EXPORT_KEY]
    if old:
        st.rerun()


def collect(client, of=None, only=None):
    """Make the ZIPs; whether that worked. Why not is said here."""
    st.session_state.pop(EXPORT_KEY, None)          # not two of them in memory
    try:
        with st.spinner("Collecting your chats…"):
            export = export_chats.build(_cfg, client, USER_EMAIL, only)
    except Exception as e:
        st.error(f"Your chats could not be collected: {e}")
        return False
    st.session_state[EXPORT_KEY] = {
        "of": of, "export": export, "fetched": set(),
        "drop_at": [time.time() + EXPORT_KEPT_S] * len(export.parts)}
    return True


def download_all(client):
    if st.button("Download all my chats", key=f"{APP_ID}_export_go",
                 help="Every chat and its files, readable without your key, as one ZIP or "
                      "several of up to 30 MB."):
        collect(client)
    save_export(None)


def save_export(of):
    """The ZIPs that were made of this, where it was asked for."""
    kept = st.session_state.get(EXPORT_KEY)
    if not kept or kept["of"] != of:
        return
    export = kept["export"]
    many = len(export.parts)
    st.markdown(f"{plural(export.chats, 'chat')} and {plural(export.files, 'file')}, in "
                f"{plural(many, 'ZIP')}. " + ("Download each part. " if many > 1 else "")
                + "They are not encrypted: keep them somewhere safe.")
    for n, part in enumerate(export.parts):
        if part:                # None once downloaded
            label = f"Save part {n + 1} of {many}" if many > 1 else "Save the ZIP"
            st.download_button(f"{label} ({plural(part.chats, 'chat')}, "
                               f"{len(part.data) / 1e6:.1f} MB)", data=part.data,
                               file_name=part.name, mime="application/zip", type="primary",
                               key=f"{APP_ID}_export_save_{n}", on_click=fetched, args=(n,))
    if export.problems:
        shown = "\n".join(f"- {p}" for p in export.problems[:10])
        more = len(export.problems) - 10
        st.warning("Not in the export (README.txt has the whole list):")
        st.text(shown + (f"\n- and {more} more" if more > 0 else ""))
    drop_export()


def ask_to_delete(refs):
    st.session_state[CONFIRM_KEY] = refs


def delete_selected(client, selected):
    """The button, then the question. The answer counts only for the very chats
    the question named: tick or untick one and it is asked again."""
    refs = [(c["app"], c["id"]) for c in selected]
    if not refs or st.session_state.get(CONFIRM_KEY) != refs:
        st.session_state.pop(CONFIRM_KEY, None)
        st.button(f"Delete selected ({len(refs)})", key=f"{APP_ID}_delete_selected",
                  disabled=not refs, on_click=ask_to_delete, args=(refs,))
        return
    st.warning(f"Delete {plural(len(refs), 'chat')} and the files attached to "
               f"{'it' if len(refs) == 1 else 'them'}? This cannot be undone.")
    yes, no = st.columns([1, 5])
    if yes.button(f"Yes, delete {plural(len(refs), 'chat')}", key=f"{APP_ID}_confirm_yes",
                  type="primary"):
        st.session_state.pop(CONFIRM_KEY, None)
        delete(client, selected)
    no.button("Cancel", key=f"{APP_ID}_confirm_no", on_click=ask_to_delete, args=(None,))


# A fragment: ticking a row redraws this section alone. A full run would ask
# the key service everything again.
@st.fragment
def your_chats():
    st.subheader("Your chats", anchor="your-chats")
    client, _ = session_cache.fs_client(_cfg)
    with st.spinner("Loading your chats…"):
        chats, err = session_cache.chat_summaries(_cfg, USER_EMAIL)
    if err:
        st.error(f"Your chats could not be read: {err}")
        return
    download_all(client)
    if not chats:
        st.caption("No saved chats.")
        return
    old = [c for c in chats if c["app"] == ARCHIVED]
    st.caption(f"{plural(len(chats) - len(old), 'chat')}. Deleting one also deletes its attached "
               "files, and cannot be undone.")
    selected = rows(client, [c for c in chats if c["app"] != ARCHIVED], SHOWN_KEY, "")
    if old:
        st.subheader("Search Bot (archived)")
        st.caption(f"{plural(len(old), 'chat')} of a page that is gone: to read, download "
                   "or delete.")
        selected += rows(client, old, SHOWN_ARCHIVED_KEY, "_archived")
    delete_selected(client, selected)


def rows(client, chats, shown_key, suffix):
    """A table of these chats; returns the selected ones."""
    if not chats:
        return []
    head = st.container(key=f"{APP_ID}_rows_head{suffix}")
    for col, name in zip(head.columns(COLUMNS), ["", "Title", "Last updated", "Messages"]):
        col.markdown(f"**{name}**" if name else "")
    pinned, others = session_cache.by_pin(chats)    # as in the sidebar
    chats = pinned + others                         # these by last update
    count = st.session_state.get(shown_key, ROWS)
    selected = [c for c in chats[:count] if row(client, c)]
    if len(chats) > count and st.button("Show more", key=f"{APP_ID}_more{suffix}"):
        st.session_state[shown_key] = count + ROWS
        st.rerun()
    return selected


# --- delete all --------------------------------------------------------------

def delete_all_chats():
    st.subheader("Delete all my chats")
    client, err = session_cache.fs_client(_cfg)
    agents = unlock.also_agents(client, USER_EMAIL) if client else ""
    st.markdown(f"This permanently deletes all your chats and attached files{agents}. Usage counts "
                "used for limits are kept, without any message content. "
                "Your encryption key goes with them, and you get a new one. "
                "[Download first](#your-chats)")
    with st.form(f"{APP_ID}_delete_all_form", clear_on_submit=True):
        typed = st.text_input("Type DELETE to confirm", key=f"{APP_ID}_typed")
        asked = st.form_submit_button("Delete all my chats", key=f"{APP_ID}_delete_all")
    if not asked:
        return
    if typed.strip() != "DELETE":
        st.warning("Nothing was deleted: type DELETE, in capitals, to confirm.")
        return
    if client is None:
        done(False, f"Nothing was deleted: {err}")
    unlock.wipe(_cfg, client, USER_EMAIL)


times.settle(session_cache.fs_client(_cfg)[0], USER_EMAIL)
st.title("Account")
_result = st.session_state.pop(RESULT_KEY, None)
if _result:
    (st.success if _result[0] else st.error)(_result[1])
with st.container(key="aiui_account"):
    unlock.notice()
    who_you_are()
    st.divider()
    if encryption_key.render(USER_EMAIL, _cfg):
        st.divider()
    time_zone()
    st.divider()
    with st.container(key=f"{APP_ID}_api_keys"):
        if api_keys.render(USER_EMAIL, _cfg):
            st.divider()
    your_chats()
    st.divider()
    delete_all_chats()
    st.divider()
    theme.version_line("page")
if st.query_params.get(account_home.SECTION) == account_home.API_KEYS[account_home.SECTION]:
    goto_section.show(f"{APP_ID}_api_keys")

with st.sidebar:
    if not session_store.running_as_page():
        ui_mode.render_foot(USER_EMAIL)     # else the hub draws it
