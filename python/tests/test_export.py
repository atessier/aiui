"""The Account page's "Download all my chats".

    .venv/bin/python -m pytest python/tests/test_export.py -q
"""
import io
import json
import os
import zipfile
from datetime import datetime, timezone

import pytest

import attachments
import export_chats
import session_store
import vault
from conftest import TEST_DEK
from test_account import ME, OTHER, FakeBucket, account, click, ran, shown  # noqa: F401
from test_session_cache import fs   # noqa: F401  (fixture re-export)

DAY = "2026-12-24T10:30:00+00:00"
TURNS = [
    {"role": "user", "content": "Where to?", "attachments": [
        {"name": "map.jpg", "kind": "image", "sha": "a",
         "gcs_path": attachments._path(ME, "c1", "a")},
        {"name": "notes.txt", "kind": "document", "sha": "n", "text": "the notes"}]},
    {"role": "assistant", "content": "Montréal 🦊", "answered_by": "CA-1",
     "answered_model": "Qwen4", "reasoning": "private thoughts",
     "steps": [{"kind": "search", "label": "searched\n“cities”", "ok": True},
               {"kind": "fetch", "label": "read a page", "ok": False, "reason": "tool error"}]}]


@pytest.fixture
def world(account, monkeypatch):  # noqa: F811
    bucket = FakeBucket()
    monkeypatch.setattr(attachments, "bucket_for", lambda cfg: (bucket, None))
    account.bucket = bucket
    account.client, _ = session_store.get_client({})
    return account


def add(world, sid, title="Trip", messages=TURNS, user=ME, app="chat", dek=TEST_DEK, day=DAY):
    world.fs.seed_chat(app, sid, user, title, messages, day, dek)


def export(world):
    made = export_chats.build({}, world.client, ME)
    files = {}
    for part in made.parts:
        z = zipfile.ZipFile(io.BytesIO(part.data))
        assert z.testzip() is None and len(part.data) <= export_chats.PART_BYTES
        assert not files.keys() & set(z.namelist())
        files.update({n: z.read(n) for n in z.namelist()})
    return made, files


def folders_in(part):
    return {n.split("/")[0] for n in zipfile.ZipFile(io.BytesIO(part.data)).namelist()
            if "/" in n}


def test_a_chat_its_text_its_whole_and_its_files(world):
    add(world, "c1", "Trip")
    world.bucket.put(attachments._path(ME, "c1", "a"), b"PNG")
    made, files = export(world)
    assert set(files) == {"README.txt", "2026-12-24_Trip/chat.md", "2026-12-24_Trip/chat.json",
                          "2026-12-24_Trip/attachments/map.jpg"}
    assert files["2026-12-24_Trip/attachments/map.jpg"] == b"PNG"
    text = files["2026-12-24_Trip/chat.md"].decode()
    assert text.startswith("# Trip\n\nChat · updated 2026-12-24 05:30 EST\n\n## You\n\nWhere to?")
    assert "Attached: map.jpg, notes.txt" in text
    assert ("## Assistant\n\n- Tool: searched “cities”\n- Tool: read a page (failed: tool error)"
            "\n\nMontréal 🦊\n\n*Answered by CA-1 · Qwen4*") in text
    assert "private thoughts" not in text
    whole = json.loads(files["2026-12-24_Trip/chat.json"])
    assert whole["messages"] == TURNS and whole["title"] == "Trip"
    assert (whole["app"], whole["id"], whole["updated_at"]) == ("chat", "c1", DAY)
    readme = files["README.txt"].decode()
    assert ME in readme and "Chats:    1" in readme and "Files:    1" in readme
    assert "Not in the export" not in readme
    assert (made.chats, made.files, made.problems) == (1, 1, [])


def test_the_creation_time_is_given_when_the_store_has_it(world):
    text, _ = export_chats.chat_files(ME, {
        "app": "chat", "id": "x", "updated_at": DAY,
        "created_at": datetime(2026, 12, 1, 8, 5, tzinfo=timezone.utc)},
        {"title": "T", "messages": []})
    assert "created 2026-12-01 03:05 EST · updated 2026-12-24 05:30 EST" in text


def test_nothing_of_another_user_is_in_it(world):
    add(world, "c1", messages=[{"role": "user", "content": "look", "attachments": [
        {"name": "x.png", "gcs_path": attachments._path(OTHER, "theirs", "a")}]}])
    add(world, "theirs", "Their secret", user=OTHER)
    add(world, "s1", "A search", app="search_ui", messages=[])
    world.bucket.put(attachments._path(OTHER, "theirs", "a"), b"THEIR FILE")
    made, files = export(world)
    assert made.chats == 2 and world.bucket.read == []          # not even fetched
    assert not any(b"THEIR" in d or b"Their secret" in d for d in files.values())
    assert "2026-12-24_A search/chat.md" in files
    assert any("x.png" in p and "not in storage" in p for p in made.problems)


def test_an_empty_account_gives_only_the_readme(world):
    made, files = export(world)
    assert list(files) == ["README.txt"] and b"Chats:    0" in files["README.txt"]


def test_names_that_collide_or_are_not_safe(world):
    for i, title in enumerate(["Same", "same", "../../etc/passwd", "a/b\\c:d*?\x00\u202e", "...",
                               "x" * 200, ""]):
        add(world, f"c{i}", title, messages=[])
    both = [{"role": "user", "content": "", "attachments": [
        {"name": n, "gcs_path": attachments._path(ME, "c0", s)}
        for n, s in (("a.png", "1"), ("A.png", "2"), ("../../x.png", "3"), ("CON.png", "4"))]}]
    add(world, "c0", "Same", messages=both)
    for s in "1234":
        world.bucket.put(attachments._path(ME, "c0", s), s.encode())
    made, files = export(world)
    folders = {n.split("/")[0] for n in files if "/" in n}
    assert len(folders) == 7 == made.chats and len({f.casefold() for f in folders}) == 7
    assert {"2026-12-24_etc passwd", "2026-12-24_a b c d", "2026-12-24_" + "x" * 60,
            "2026-12-24_untitled", "2026-12-24_Untitled (2)"} <= folders
    for name in files:
        assert ".." not in name and "\\" not in name and not name.startswith("/")
        assert all(ord(c) > 31 and c != "\u202e" for c in name)
        assert len(name.split("/")[0]) <= 11 + 60 + 4
    got = {n.split("/attachments/")[1]: d for n, d in files.items() if "/attachments/" in n}
    assert got == {"a.png": b"1", "A (2).png": b"2", "x.png": b"3", "_CON.png": b"4"}


@pytest.mark.parametrize("name, safe", [
    ("photo.jpg", "photo.jpg"), ("../../x.png", "x.png"), ("a/b\\c", "a b c"), ("", "untitled"),
    (". .", "untitled"), ("nul", "_nul"), ("é\n\tà", "é à"), ("y" * 80 + ".pdf", "y" * 56 + ".pdf")])
def test_safe_name(name, safe):
    assert export_chats.safe_name(name) == safe


def with_files(world, n, sizes, day):
    """Chat number n with files of these sizes (random bytes: nothing shrinks)."""
    names = [f"f{n}_{i}.png" for i in range(len(sizes))]
    paths = [attachments._path(ME, f"c{n}", name[:-4]) for name in names]
    add(world, f"c{n}", f"Chat {n}", day=f"2026-12-{day:02d}T10:00:00+00:00", messages=[
        {"role": "user", "content": "x", "attachments": [
            {"name": name, "gcs_path": path} for name, path in zip(names, paths)]}])
    for path, size in zip(paths, sizes):
        world.bucket.put(path, os.urandom(size))


@pytest.fixture
def small(monkeypatch):
    """The same limits, a hundred times smaller."""
    monkeypatch.setattr(export_chats, "PART_BYTES", 300_000)
    monkeypatch.setattr(export_chats, "README_BYTES", 10_000)
    monkeypatch.setattr(export_chats, "MAX_FILE_BYTES", 2_000_000)


def test_a_large_export_is_split_between_chats_never_inside_one(world, small):
    for n in range(6):
        with_files(world, n, [60_000, 60_000], 20 - n)
    made, files = export(world)
    assert [p.chats for p in made.parts] == [2, 2, 2] and made.files == 12
    assert [p.name.rsplit("-", 1)[1] for p in made.parts] == \
        ["part1of3.zip", "part2of3.zip", "part3of3.zip"]
    held = [folders_in(p) for p in made.parts]
    assert not held[0] & held[1] and not held[1] & held[2] and not held[0] & held[2]
    for n in range(6):
        folder = f"2026-12-{20 - n}_Chat {n}"
        assert {f"{folder}/chat.md", f"{folder}/chat.json", f"{folder}/attachments/f{n}_0.png",
                f"{folder}/attachments/f{n}_1.png"} <= set(files)
    # README.txt is in part 1 alone, and says what each part holds
    readmes = ["README.txt" in zipfile.ZipFile(io.BytesIO(p.data)).namelist() for p in made.parts]
    assert readmes == [True, False, False]
    text = files["README.txt"].decode()
    for n, folders in enumerate(held, 1):
        section = text.split(f"Part {n} of 3:\n")[1].split("\n\n")[0]
        assert {line[4:] for line in section.splitlines()} == folders


def test_a_file_too_large_for_a_part_is_listed(world, small):
    with_files(world, 1, [300_001, 5_000], 20)
    made, files = export(world)
    line = "File f1_0.png (0.3 MB) of chat “Chat 1”: over the 0 MB a ZIP may have"
    assert made.problems == [line] and line in files["README.txt"].decode()
    assert made.files == 1 and "2026-12-20_Chat 1/attachments/f1_1.png" in files
    assert world.bucket.read == [attachments._path(ME, "c1", "f1_1")]   # never fetched


def test_a_chat_whose_files_do_not_fit_in_one_part_keeps_what_does(world, small):
    with_files(world, 1, [150_000, 150_000, 50_000], 20)
    made, files = export(world)
    assert len(made.parts) == 1 and made.files == 2
    assert "f1_1.png" in made.problems[0] and "do not fit in one ZIP" in made.problems[0]


def test_over_the_limit_for_all_files_the_text_is_still_all_there(world, small, monkeypatch):
    monkeypatch.setattr(export_chats, "MAX_FILE_BYTES", 200_000)
    for n in range(3):
        with_files(world, n, [90_000], 20 - n)
    made, files = export(world)
    assert made.chats == 3 and sum(n.endswith("chat.md") for n in files) == 3
    assert made.files == 2 and len(world.bucket.read) == 2      # the third is never fetched
    assert "f2_0.png" in made.problems[0] and "limit for all files" in made.problems[0]


def test_what_cannot_be_read_is_listed_and_the_rest_exported(world):
    add(world, "c1")
    add(world, "bad", dek=vault.new_dek())
    path = attachments._path(ME, "c1", "a")
    world.bucket.put(path, b"PNG")
    world.bucket.put(attachments._path(ME, "gone", "z"), b"old")
    world.bucket.stuck = {path}
    made, files = export(world)
    assert made.chats == 1 and made.files == 0
    said = " ".join(made.problems)
    assert "Chat bad" in said and "Cannot be read with this key" in said
    assert "map.jpg" in said and "bucket is down" in said
    assert "1 stored file(s) of chats that no longer exist" in said


def test_a_bucket_that_cannot_be_listed_is_said_once(world, monkeypatch):
    add(world, "c1")
    monkeypatch.setattr(attachments, "bucket_for", lambda cfg: (None, "no access"))
    made, _ = export(world)
    assert made.chats == 1 and made.problems == ["Attached files could not be listed: no access"]


def test_locked_there_is_no_export(world, monkeypatch):
    add(world, "c1")

    def locked(user=None):
        raise vault.Locked("locked")
    monkeypatch.setattr(vault, "dek_for", locked)
    with pytest.raises(vault.Locked):
        export(world)
    at = world()
    assert "account_export_go" not in [b.key for b in at.button]


# --- on the page ------------------------------------------------------------------

def test_built_on_the_click_offered_and_then_dropped(world, monkeypatch, capfd):
    add(world, "c1", "MARKER title")
    built = []
    real = export_chats.build
    monkeypatch.setattr(export_chats, "build", lambda *a: built.append(a[2]) or real(*a))
    at = world()
    assert not built and "[Download first](#your-chats)" in shown(at)
    click(at, "account_export_go")
    assert built == [ME]
    offer = at.get("download_button")
    assert [b.proto.label for b in offer] == ["Save the ZIP (1 chat, 0.0 MB)"]
    assert "map.jpg" in " ".join(t.value for t in at.text)      # missing, and said
    kept = at.session_state["account_export"]
    kept["drop_at"] = [0]
    ran(at)
    assert "account_export" not in at.session_state and not at.get("download_button")
    assert "MARKER" not in "".join(capfd.readouterr())


def test_a_failed_export_says_so(world, monkeypatch):
    add(world, "c1")
    at = world()

    def down(*a):
        raise RuntimeError("store is down")
    monkeypatch.setattr(export_chats, "build", down)
    click(at, "account_export_go")
    assert any("store is down" in e.value for e in at.error)
    assert not at.get("download_button")


def test_a_button_for_each_part_gone_after_its_download(world, small, monkeypatch):
    for n in range(4):
        with_files(world, n, [120_000], 20 - n)
    at = click(world(), "account_export_go")
    labels = [b.proto.label for b in at.get("download_button")]
    assert [x.split(" (")[0] for x in labels] == ["Save part 1 of 2", "Save part 2 of 2"]
    kept = at.session_state["account_export"]
    kept["drop_at"] = [0, kept["drop_at"][1]]
    ran(at)
    assert [b.proto.label.split(" (")[0] for b in at.get("download_button")] == \
        ["Save part 2 of 2"]
    assert at.session_state["account_export"]["export"].parts[0] is None


# --- one archived chat -----------------------------------------------------------------

def test_one_archived_chat_is_downloaded_alone_with_its_files(world):
    picture = [{"role": "user", "content": "hi", "attachments": [
        {"name": "fox.png", "kind": "image", "sha": "b",
         "gcs_path": attachments._path(ME, "s1", "b")}]}]
    add(world, "s1", "A search", app="search_ui", messages=picture)
    add(world, "s2", "Another", app="search_ui", messages=[])
    add(world, "c1")
    world.bucket.put(attachments._path(ME, "s1", "b"), b"png")
    world.bucket.put(attachments._path(ME, "c1", "a"), b"map")
    at = click(world(), "account_download_search_ui_s1")
    kept = at.session_state["account_export"]
    assert kept["of"] == "search_ui_s1" and kept["export"].problems == []
    part, = kept["export"].parts
    z = zipfile.ZipFile(io.BytesIO(part.data))
    assert sorted(z.namelist()) == ["2026-12-24_A search/attachments/fox.png",
                                    "2026-12-24_A search/chat.json",
                                    "2026-12-24_A search/chat.md", "README.txt"]
    assert part.name.startswith("ai-ui-chat-2") and b"AI UI: one chat" in z.read("README.txt")
    assert "1 chat and 1 file" in shown(at)
    click(at, "account_download_search_ui_s2")          # it takes the place of the first
    assert at.session_state["account_export"]["of"] == "search_ui_s2"
    assert shown(at).count("in 1 ZIP") == 1


@pytest.mark.parametrize("only", [("search_ui", "gone"), ("search_ui", "theirs"), ("chat", "s1")])
def test_a_chat_that_is_not_mine_or_not_there_is_not_exported(world, only):
    add(world, "s1", app="search_ui")
    add(world, "theirs", app="search_ui", user=OTHER)
    with pytest.raises(ValueError, match="no longer exists"):
        export_chats.build({}, world.client, ME, only)
