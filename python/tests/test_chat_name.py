"""The chat's name (polish item C6): every chat has one, shown prominently at
the top of the chat, and the user can rename it.

The name is derived from the first user message (session_store.make_title —
the same derivation the session list has always used) until the user renames
it with the pencil: a name box opens, Enter (or the Save button, which
Enter triggers inside the form) commits the name into the session's document,
and Cancel — or Esc, which triggers it even while the box has focus —
discards the draft. A reopened session keeps its stored name, and New chat
starts over at "New chat".

The mock SSE engine and the counting Firestore fake are the ones from
test_session_cache.py (imported from there, so the two cannot drift apart).

    .venv/bin/python -m pytest python/tests/test_chat_name.py -q
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from conftest import form_of, plain  # noqa: E402
from test_session_cache import page  # noqa: E402,F401  (fixture re-export)

CHAT_APP = str(Path(__file__).resolve().parent.parent / "chat" / "app_chat.py")

PENCIL = "chat_rename_btn"
SAVE = "chat_rename_save"
CANCEL = "chat_rename_cancel"
BOX = "chat_rename_input"


def run_page(AppTest):
    at = AppTest.from_file(CHAT_APP, default_timeout=90)
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def send(at, text):
    """One turn through the mock engine."""
    at.chat_input[0].set_value(text)
    at.run()
    assert not at.exception, [e.value for e in at.exception]


def click(at, key):
    next(b for b in at.button if b.key == key).click()
    at.run()
    assert not at.exception, [e.value for e in at.exception]


def boxes(at):
    """The name box, when it is open."""
    return [t for t in at.text_input if t.key == BOX]


def titles(fake):
    """The stored session titles — what "saved with the session" means."""
    return [plain(fake.docs, "chat", sid)["title"]
            for sid in fake.docs.get("aiui_chat_sessions", {})]


def name_shown(at):
    """The chat's name: the one subheader of the main area."""
    names = [str(s.value) for s in at.main.subheader]
    assert len(names) <= 1, names
    return names[0] if names else None


# --- the name is derived from the first message ---------------------------------

def test_a_fresh_chat_is_named_new_chat(page):
    at = run_page(page[1])
    assert name_shown(at) == "New chat", [str(s.value) for s in at.subheader]


def test_the_name_follows_the_first_user_message(page):
    fake, AppTest = page
    at = run_page(AppTest)
    send(at, "hello there")
    assert name_shown(at) == "hello there", [str(s.value) for s in at.subheader]
    assert "hello there" in titles(fake), titles(fake)


def test_a_long_first_message_is_truncated_like_a_title(page):
    fake, AppTest = page
    at = run_page(AppTest)
    send(at, "x" * 50)
    assert name_shown(at) == "x" * 40 + "…", name_shown(at)


# --- the rename control ----------------------------------------------------------

def test_the_pencil_opens_the_name_box_with_the_current_name(page):
    fake, AppTest = page
    at = run_page(AppTest)
    send(at, "hello there")
    click(at, PENCIL)
    assert boxes(at), "the name box did not open"
    assert boxes(at)[0].value == "hello there"


def test_saving_a_new_name_updates_the_chat_and_the_document(page):
    fake, AppTest = page
    at = run_page(AppTest)
    send(at, "hello there")
    click(at, PENCIL)
    at.text_input(key=BOX).set_value("Trip plans")
    click(at, SAVE)
    assert name_shown(at) == "Trip plans", [str(s.value) for s in at.subheader]
    assert not boxes(at), "the box stayed open"
    assert "Trip plans" in titles(fake), titles(fake)
    assert "hello there" not in titles(fake), titles(fake)


def test_cancel_discards_the_draft(page):
    fake, AppTest = page
    at = run_page(AppTest)
    send(at, "hello there")
    click(at, PENCIL)
    at.text_input(key=BOX).set_value("Draft name")
    click(at, CANCEL)
    assert name_shown(at) == "hello there", name_shown(at)
    assert not boxes(at), "the box stayed open"
    assert "Draft name" not in titles(fake), titles(fake)


def test_an_empty_name_is_not_saved(page):
    fake, AppTest = page
    at = run_page(AppTest)
    send(at, "hello there")
    click(at, PENCIL)
    at.text_input(key=BOX).set_value("")
    click(at, SAVE)
    assert name_shown(at) == "hello there", name_shown(at)
    assert "hello there" in titles(fake), titles(fake)


def test_save_and_cancel_are_in_one_form_without_a_border(page):
    """Esc must cancel even while the box has focus: the Cancel button carries
    shortcut="Esc", and Streamlit's hotkeys let Escape through into focused
    inputs (the general editable-target suppression spares Escape). Enter presses
    the first button of the form."""
    at = run_page(page[1])
    click(at, PENCIL)
    assert form_of(at, SAVE) == ([("Save", "primary", ""), ("Cancel", "secondary", "escape")],
                                 False)
    assert boxes(at)[0].proto.form_id == "chat_rename_form"


def test_after_a_cancel_the_box_opens_with_the_name_again(page):
    at = run_page(page[1])
    send(at, "hello there")
    click(at, PENCIL)
    at.text_input(key=BOX).set_value("Draft name")
    click(at, CANCEL)
    click(at, PENCIL)
    assert boxes(at)[0].value == "hello there"


# --- the name travels with the session --------------------------------------------

def test_opening_a_session_restores_its_stored_name(page):
    fake, AppTest = page
    fake.seed_chat("chat", "s1", "dev@example.invalid", "Grandma's list",
        messages=[{"role": "user", "content": "old question"}],
        updated_at="2026-01-01T00:00:00+00:00")
    at = run_page(AppTest)
    next(b for b in at.button if "Grandma" in str(b.label)).click()
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert name_shown(at) == "Grandma's list", name_shown(at)
    # a later turn keeps the stored name rather than re-deriving one
    send(at, "another question")
    assert "Grandma's list" in titles(fake), titles(fake)


def test_new_chat_starts_over(page):
    fake, AppTest = page
    at = run_page(AppTest)
    send(at, "hello there")
    click(at, PENCIL)
    at.text_input(key=BOX).set_value("Trip plans")
    click(at, SAVE)
    assert name_shown(at) == "Trip plans", name_shown(at)
    next(b for b in at.button if "New chat" in str(b.label)).click()
    at.run()
    assert not at.exception, [e.value for e in at.exception]
    assert name_shown(at) == "New chat", name_shown(at)