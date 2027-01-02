"""The screens between sign-in and the app: make the encryption key, or give it.
Also "Lock", changing the key, starting over when it is lost, and at an unlock the encryption
of what was stored before there was any.

`require_unlocked(user)` is called right after `session_store.require_login()`,
by the hub and again by every page, so a page opened by its URL is no way past
it. It returns once this session holds the user's data key (vault.py), and ends
the run on one of its screens until then.

Without a store (no project, no credentials) there is nothing to encrypt and
nothing is saved: the app opens as it always has.
"""
from __future__ import annotations

import os
import time

import streamlit as st

import agents_store
import attachments
import idle
import session_cache
import session_store
import tab_key
import theme
import ui_mode
import vault
from account import api_keys

_NEW_KEY = "_vault_new"         # {"user", "key", "dek"} until the user has saved the key
_TO_TAB_KEY = "_vault_to_tab"   # the user key, on its way to the tab's storage
_LOCKED_KEY = "_vault_locked"   # the tab's copy is not to be used, but removed
_LOST_KEY = "_vault_lost"       # "I lost my key" is open
_ASKING_KEY = "_vault_asking"       # "Change key" is open: it asks for the current one
_CHANGING_KEY = "_vault_changing"   # {"user", "key", "record"} until the user has saved it
_NOTICE_KEY = "_vault_notice"   # (ok, sentence) for the next screen
_FRESH_KEY = "_vault_fresh"     # unlocked, and older chats not looked for yet
OLDER_LEFT_KEY = "_vault_older_left"    # some of them could not be updated
_SENDS = 5                      # runs the key waits for the tab to say it has it

WRONG_KEY_WAIT_S = 1.0

# All a lock leaves in the session: nothing of any chat. A new API key that was
# not saved yet is no chat, and could not be shown again.
_KEEP_ON_LOCK = (ui_mode.MODE_KEY, "_hub_page_config", api_keys.UNSAVED_KEY)

# Where the chats are, whichever page asks: the chat page's own settings.
_CHAT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "chat")


def require_unlocked(user, hub=False) -> None:
    if vault.is_open(user):
        if st.session_state.get(_FRESH_KEY):
            _update_older(user)         # before the tab is given anything: it answers with a rerun
        if hub or not session_store.running_as_page():      # once a run
            _hand_to_tab()
        return
    cfg = session_store.load_config(_CHAT_DIR)
    client, _ = session_cache.fs_client(cfg)
    if client is None:
        return
    if not session_store.is_owner(user):
        st.error("Google sent no address for this account, so its chats cannot be protected.")
        st.stop()
    try:
        record, bound_to = session_store.load_key_record(client, user)
    except Exception as e:
        # Never taken for "no key yet": a new one would lock the old chats for good.
        st.error(f"Your encryption key could not be checked: {e}")
        st.button("Try again")
        st.stop()
    with theme.gate():
        if record is None:
            _setup(client, user)
        else:
            _unlock(cfg, client, user, record, bound_to)
    st.stop()


def lock(notice=None) -> None:
    """Close the chats: the data key and everything read with it leave this
    session, and the user key leaves the tab. Ends the run; `notice` is an
    (ok, sentence) for the screen that follows."""
    vault.close()
    for name in list(st.session_state.keys()):
        if name not in _KEEP_ON_LOCK:
            del st.session_state[name]
    st.session_state[_LOCKED_KEY] = True
    if notice:
        st.session_state[_NOTICE_KEY] = notice
    st.rerun()


def _update_older(user):
    """Bring what this user stored before to its present form (chats a document
    per message, everything encrypted, no address nor plain hash of it, no name or
    picture), and say once how much that was.
    What fails stays as it was, and is tried again at the next unlock, as is all of
    it if this is interrupted."""
    chats, files, errors = session_store.Updated(0, 0, 0, []), attachments.Updated(0, 0, []), []
    try:
        cfg = session_store.load_config(_CHAT_DIR)
        client, _ = session_cache.fs_client(cfg)
        chats_left = not session_store.has_mark(client, user, session_store.MOVED_FIELD)
        files_left = not session_store.has_mark(client, user, session_store.FILES_FIELD)
        if not chats_left and not files_left:
            del st.session_state[_FRESH_KEY]
            return
        with st.spinner("Updating your older chats…"):
            if chats_left:
                session_store.move_profile(client, user)        # one that had no key yet
            session_store.tidy_profile(client, user)
            if chats_left:
                chats = session_store.update_older(client, user)
                errors += chats.errors
                if not chats.errors:
                    session_store.set_mark(client, user, session_store.MOVED_FIELD)
            if files_left:
                files = attachments.update_older(cfg, user)
                errors += files.errors
                # Without a bucket (local development) nobody looked at the images.
                if not files.errors and attachments.bucket_for(cfg)[0] is not None:
                    session_store.set_mark(client, user, session_store.FILES_FIELD)
    except Exception as e:
        errors.append(str(e))
    if chats.encrypted or chats.moved or files.encrypted:
        session_cache.invalidate()
    if chats.encrypted or files.encrypted:
        st.toast(f"Your older chats are now encrypted: {_plural(chats.encrypted, 'chat')} "
                 f"and {_plural(files.encrypted, 'image')}.", icon=":material/lock:", duration="long")
    if chats.moved:
        st.toast(f"Your chats now have room to grow: {_plural(chats.moved, 'chat')} with "
                 f"{_plural(chats.messages, 'message')} moved to the new storage.",
                 icon=":material/folder:", duration="long")
    if files.moved:
        st.toast("Where your images are stored no longer says whose they are: "
                 f"{_plural(files.moved, 'image')} moved.", icon=":material/image:", duration="long")
    st.session_state[OLDER_LEFT_KEY] = bool(errors)
    if errors:
        st.toast(f"{len(errors)} of your older chats or images could not be updated. Chats "
                 "are not listed until they are; this is tried again at your next unlock. "
                 f"({errors[0]})", icon=":material/warning:", duration="long")
    del st.session_state[_FRESH_KEY]


def _plural(n, noun):
    return f"{n} {noun}{'' if n == 1 else 's'}"


def _opened(user, key, dek, record, to_tab=True):
    vault.open_with(user, dek, record)
    st.session_state[_FRESH_KEY] = True
    for name in (_LOCKED_KEY, _LOST_KEY, _NEW_KEY):
        st.session_state.pop(name, None)
    if to_tab:
        st.session_state[_TO_TAB_KEY] = (vault.shown(key), _SENDS)
    st.rerun()


def _hand_to_tab():
    """Give the tab the user key, until it says it has it; a tab that never
    answers (scripts or storage blocked) does not keep it here for good."""
    waiting = st.session_state.get(_TO_TAB_KEY)
    if not waiting:
        return
    text, left = waiting
    if tab_key.mount(keep=text).kept or left <= 1:
        del st.session_state[_TO_TAB_KEY]
    else:
        st.session_state[_TO_TAB_KEY] = (text, left - 1)


def notice():
    """What the last action here had to say, once."""
    said = st.session_state.pop(_NOTICE_KEY, None)
    if said:
        (st.success if said[0] else st.error)(said[1])


def _unwrap(client, user, key, record, bound_to):
    """(data key, record) with this user key; vault.WrongKey if it is not the one.
    A profile from before is moved from the address to the owner on the way."""
    dek = vault.unwrap(record, key, bound_to)
    owner = session_store.owner_id(user)
    if bound_to == owner:
        return dek, record
    new = {**vault.wrap(dek, key, owner, record["version"]),
           "created_at": record.get("created_at")}
    if session_store.move_profile(client, user, record, new):
        return dek, new
    record, bound_to = session_store.load_key_record(client, user)      # another tab did
    if bound_to != owner:
        raise RuntimeError("your profile was changed in that moment")
    return vault.unwrap(record, key, owner), record


def _unlock(cfg, client, user, record, bound_to):
    if st.session_state.pop(_NEW_KEY, None):    # shown here, but another tab was first
        st.session_state[_NOTICE_KEY] = (False, "A key was already made, in another tab: use "
                                                "that one. The key shown here was not used.")
    if st.session_state.get(_LOCKED_KEY):
        tab_key.mount(clear=True)
    else:
        found = tab_key.mount(ask=True).found
        if found:
            try:
                key = vault.parse(found)
                dek, record = _unwrap(client, user, key, record, bound_to)
            except vault.WrongKey:
                st.session_state[_LOCKED_KEY] = True        # an old key, or somebody else's
                st.rerun()
            except Exception as e:
                st.error(f"Your chats could not be opened, try again: {e}")
            else:
                _opened(user, key, dek, record, to_tab=False)
    st.title("Unlock your chats")
    notice()
    st.markdown("Your chats are encrypted. Give your encryption key to open them.")
    with st.form("vault_unlock", border=False, clear_on_submit=True):
        typed = st.text_input("Encryption key", type="password", key="vault_key",
                              autocomplete="current-password")
        asked = st.form_submit_button("Unlock", key="vault_unlock_go", type="primary")
    if asked:
        try:
            key = vault.parse(typed)
            dek, record = _unwrap(client, user, key, record, bound_to)
        except vault.WrongKey as e:
            time.sleep(WRONG_KEY_WAIT_S)
            st.error(f"{e} Check it and try again.")
        except Exception as e:
            st.error(f"Your chats could not be opened, try again: {e}")
        else:
            _opened(user, key, dek, record)
    lost_key(cfg, client, user)


def lost_key(cfg, client, user, first=None):
    """The "I lost my key" button, and starting over once it is open."""
    if st.button("I lost my key", key="vault_lost", type="tertiary"):
        st.session_state[_LOST_KEY] = not st.session_state.get(_LOST_KEY)
    if st.session_state.get(_LOST_KEY):
        if first:
            st.info(first)
        _start_over(cfg, client, user)


def also_agents(client, user):
    """", and your 2 agents with all their results", for what is about to be deleted;
    nothing if there are none."""
    try:
        agents = agents_store.count(client, user)
    except Exception:
        return ", and all your agents with their results"
    return f", and your {_plural(agents, 'agent')} with all results" if agents else ""


def _start_over(cfg, client, user):
    """The key is gone: delete what it protected, and make a new one."""
    st.warning("Nobody can recover a lost key, and starting over permanently deletes all your "
               f"saved chats and files{also_agents(client, user)}.")
    with st.form("vault_start_over", border=False, clear_on_submit=True):
        typed = st.text_input("Type DELETE to confirm", key="vault_typed", autocomplete="off")
        asked = st.form_submit_button("Delete everything and start over", key="vault_start_over_go")
    if not asked:
        return
    if typed.strip() != "DELETE":
        st.warning("Nothing was deleted: type DELETE, in capitals, to confirm.")
        return
    wipe(cfg, client, user)


def wipe(cfg, client, user):
    """Delete the wrapped data key, then every chat and file of this user, and
    end on the screen that makes a new key. Returns only if nothing was deleted."""
    with st.spinner("Deleting…"):
        try:
            # First: from here on nothing that is left can be read, whatever fails next.
            session_store.delete_key_record(client, user)
        except Exception as e:
            st.error(f"Nothing was deleted: {e}")
            return
        ok, text = attachments.delete_all_chats(cfg, client, user)
        agents, errors = agents_store.delete_all(client, user)
    agents_store.forget_unread()
    if agents:
        text += f" Deleted {_plural(agents, 'agent')}."
    if errors:
        ok = False
        text += (" Some agents may be left; delete them on the Agents page: "
                 + "; ".join(errors[:3]))
    session_cache.invalidate()
    if not ok:
        text += " (On the Account page, once you have a new key.)"
    lock((ok, text))


def _setup(client, user):
    """Show a new key once; store it wrapped when the user proves they have it."""
    new = st.session_state.get(_NEW_KEY)
    if not new or new["user"] != user:
        new = {"user": user, "key": vault.new_user_key(), "dek": vault.new_dek()}
        st.session_state[_NEW_KEY] = new
    st.title("Your encryption key")
    notice()
    if not _shown_and_saved(user, new["key"], "Your chats are encrypted with this key before "
                                              "they are saved."):
        return
    record = vault.wrap(new["dek"], new["key"], session_store.owner_id(user))
    try:
        stored = session_store.create_key_record(client, user, record)
    except Exception as e:
        st.error(f"The key could not be set up, try again: {e}")
        return
    if stored:
        _opened(user, new["key"], new["dek"], record)
    st.rerun()      # another tab made one in this very moment: _unlock() says so


def _shown_and_saved(user, key, first):
    """Show a new key; True once the user has typed its last group back."""
    idle.hold()
    text = vault.shown(key)
    st.markdown(f"{first} Only you have it: **save it now, in a password manager or a safe "
                "place**. It is not shown again, and if you lose it nobody can recover your "
                "chats.")
    st.code(text, language=None)
    st.download_button("Download as .txt", data=f"AI UI encryption key for {user}\n\n{text}\n",
                       file_name="ai-ui-encryption-key.txt", mime="text/plain",
                       on_click="ignore")
    with st.form("vault_setup", border=False):
        typed = st.text_input("To continue, type the last group of the key (6 characters)",
                              autocomplete="off", key="vault_last_group")
        asked = st.form_submit_button("I've saved it", key="vault_saved", type="primary")
    if asked and vault.tidy(typed) != vault.last_group(key):
        st.error("That is not the last group of the key above.")
        return False
    return asked


# --- another key for the same chats ------------------------------------------------

def ask_to_change():
    st.session_state[_ASKING_KEY] = True


def _new_key_for(user, typed):
    """Make the new user key, for who gives the current one: an unlocked tab is
    not enough to shut its owner out. Raises vault.WrongKey. It wraps the same
    data key, so no chat changes, and nothing is stored until it is saved."""
    owner = session_store.owner_id(user)
    vault.unwrap(vault.record_for(user), vault.parse(typed), owner)
    key = vault.new_user_key()
    st.session_state[_CHANGING_KEY] = {
        "user": user, "key": key, "record": vault.wrap(vault.dek_for(user), key, owner)}


def _ask_current_key(user):
    st.markdown("To change your key, give the current one first.")
    with st.form("vault_change", border=False, clear_on_submit=True):
        typed = st.text_input("Current encryption key", type="password", key="vault_current",
                              autocomplete="current-password")
        asked = st.form_submit_button("Continue", key="vault_change_go", type="primary")
    if st.button("Cancel", key="vault_change_cancel"):
        del st.session_state[_ASKING_KEY]
        st.rerun()
    if not asked:
        return
    try:
        _new_key_for(user, typed)
    except vault.WrongKey as e:
        time.sleep(WRONG_KEY_WAIT_S)
        st.error(f"{e} Your key was not changed. Check it and try again.")
        return
    del st.session_state[_ASKING_KEY]
    st.rerun()


def changing_key(client, user) -> bool:
    """The rest of "Change key", while it is under way; False when it is not."""
    new = st.session_state.get(_CHANGING_KEY)
    if not new or new["user"] != user:
        if not st.session_state.get(_ASKING_KEY):
            return False
        _ask_current_key(user)
        return True
    saved = _shown_and_saved(user, new["key"], "This is your new key. Until you confirm it below, "
                                               "the old one stays in use.")
    if st.button("Cancel", key="vault_change_cancel"):
        del st.session_state[_CHANGING_KEY]
        st.rerun()
    if not saved:
        return True
    try:
        stored = session_store.replace_key_record(client, user, vault.record_for(user),
                                                  new["record"])
    except Exception as e:
        st.error(f"The change could not be confirmed, so keep both keys and try again: {e}")
        return True
    if not stored:
        lock((False, "Your key was already changed, in another tab: use that one. The key shown "
                     "here was not used."))
    vault.open_with(user, vault.dek_for(user), new["record"])
    del st.session_state[_CHANGING_KEY]
    st.session_state[_TO_TAB_KEY] = (vault.shown(new["key"]), _SENDS)
    st.session_state[_NOTICE_KEY] = (True, "Your key was changed. The old one no longer opens "
                                           "your chats.")
    st.rerun()
