"""Everything a user has stored, as ZIPs: "Download all my chats".

    README.txt
    2026-12-24_Trip plans/chat.md          to read
                          chat.json        the whole stored chat
                          attachments/…    its files

`build()` takes the signed-in address and reads nothing that is not its own: the
chats through session_store's owner query, the files from the address's own
folder in the bucket. `chat_files()` is the one place where a stored chat becomes
text; it decrypts, so the session must be unlocked.

Cloud Run refuses a response over 32 MiB, so an export is as many numbered ZIPs
of at most PART_BYTES as it takes, each chat whole in one of them and README.txt
in the first. They are made in memory (on Cloud Run /tmp is memory as well), with
at most MAX_FILE_BYTES of attachments in all: the rest is listed instead.
"""
from __future__ import annotations

import io
import json
import re
import unicodedata
import zipfile
import zlib
from datetime import datetime, timezone
from typing import NamedTuple

import attachments
import session_store
import vault

MAX_FILE_BYTES = 200_000_000
PART_BYTES = 30_000_000
README_BYTES = 1_000_000        # kept free in part 1, whose README.txt comes last
APP_NAMES = {"chat": "Chat", "search_ui": "Search Bot"}
SPEAKERS = {"user": "You", "assistant": "Assistant"}


class Part(NamedTuple):
    name: str
    data: bytes
    chats: int


class Export(NamedTuple):
    parts: list             # of Part
    chats: int
    files: int
    problems: list          # what is not in it, a line each; also in README.txt


# --- names ---------------------------------------------------------------------

_RESERVED = re.compile(r"(con|prn|aux|nul|com\d|lpt\d)(\..*)?", re.I)


def safe_name(text, limit=60):
    """A file name every system takes: no path, nothing invisible, and neither
    empty nor one of Windows' own."""
    text = unicodedata.normalize("NFC", str(text or ""))
    text = "".join(" " if c in '<>:"/\\|?*' or unicodedata.category(c)[0] == "C" else c
                   for c in text)
    text = " ".join(text.split()).strip(". ")
    stem, dot, ext = text.rpartition(".")
    if len(text) > limit and dot and len(ext) <= 8:
        text = stem[:limit - len(ext) - 1].rstrip(". ") + dot + ext
    text = text[:limit].strip(". ")
    return f"_{text}" if _RESERVED.fullmatch(text) else text or "untitled"


def unique(name, taken):
    """`name`, or "name (2)" …: case does not tell two files apart everywhere."""
    stem, dot, ext = name.rpartition(".")
    if not stem or len(ext) > 8:
        stem, dot, ext = name, "", ""
    n, found = 1, name
    while found.casefold() in taken:
        n += 1
        found = f"{stem} ({n}){dot}{ext}"
    taken.add(found.casefold())
    return found


# --- one chat ------------------------------------------------------------------

def _when(value):
    """A Firestore timestamp or our own ISO text, as a person reads it."""
    text = value.isoformat() if isinstance(value, datetime) else str(value or "")
    return f"{text[:10]} {text[11:16]} UTC" if len(text) >= 16 else ""


def _one_line(value):
    return " ".join(str(value or "").split())


def _message_text(m):
    out = [f"## {SPEAKERS.get(m.get('role'), str(m.get('role') or '?').capitalize())}", ""]
    for step in m.get("steps") or []:
        failed = "" if step.get("ok", True) else f" (failed: {_one_line(step.get('reason'))})"
        out.append(f"- Tool: {_one_line(step.get('label') or step.get('kind'))}{failed}")
    if m.get("steps"):
        out.append("")
    out += [str(m.get("content") or ""), ""]
    names = [_one_line(a.get("name")) for a in m.get("attachments") or []]
    if names:
        out += ["Attached: " + ", ".join(names), ""]
    who = " · ".join(_one_line(m[k]) for k in ("answered_by", "answered_model") if m.get(k))
    if who:
        out += [f"*Answered by {who}*", ""]
    return "\n".join(out)


def chat_files(user, stored, content):
    """(chat.md, chat.json) of one chat: its document as session_store.chat_summaries
    gives it, its content as load_session does. Every readable copy of a stored chat
    is made here."""
    created, updated = _when(stored.get("created_at")), _when(stored.get("updated_at"))
    title = _one_line(content.get("title")) or "Untitled"
    head = [f"# {title}", "", f"{APP_NAMES.get(stored['app'], stored['app'])}"
            + (f" · created {created}" if created else "")
            + (f" · updated {updated}" if updated else ""), ""]
    text = "\n".join(head + [_message_text(m) for m in content["messages"]])
    whole = {"format": "aiui-chat", "version": 1, "app": stored["app"], "id": stored["id"],
             "user": user, "created_at": created, "updated_at": stored.get("updated_at"),
             "pinned": bool(stored.get("pinned_at")), **content}
    return text, json.dumps(whole, indent=2, ensure_ascii=True)


# --- the ZIP -------------------------------------------------------------------

def _size(n):
    return f"{n / 1e6:.1f} MB" if n >= 1e5 else f"{max(1, round(n / 1e3))} KB"


class _Parts:
    """The ZIPs being filled, one chat at a time; a chat is never split."""

    def __init__(self):
        self.done, self.names = [], []      # finished ZIPs' buffers; folders of each part
        self._new()

    def _new(self):
        self.names.append([])
        self.out = io.BytesIO()
        self.zip = zipfile.ZipFile(self.out, "w", zipfile.ZIP_DEFLATED)
        # Part 1 also gets README.txt, last of all, when it is known what is where.
        self.used = _END if len(self.names) > 1 else _END + README_BYTES

    def add(self, folder, entries):
        need = sum(_cost(name, data, stored) for name, data, stored in entries)
        if self.names[-1] and self.used + need > PART_BYTES:
            self._finish()
            self._new()
        for name, data, stored in entries:
            self.zip.writestr(name, data, zipfile.ZIP_STORED if stored else None)
        self.used += need
        self.names[-1].append(folder)

    def _finish(self):
        self.done.append((self.zip, self.out))
        if len(self.done) > 1:              # part 1 stays open for its README.txt
            self.zip.close()

    def close(self, readme):
        self._finish()
        first = self.done[0][0]
        first.writestr("README.txt", readme.encode("utf-8", "replace"))
        first.close()
        return [out.getvalue() for _, out in self.done]


_END = 22           # a ZIP's closing record


def _cost(name, data, stored):
    """At most what an entry adds to a ZIP: its two headers and its bytes."""
    return 120 + 2 * len(name.encode()) + len(data if stored else zlib.compress(data))


def build(cfg, client, user, only=None) -> Export:
    """`only` is the (app, id) of one chat to export alone. Raises when the chats cannot
    be read at all, or that one is not there; what is missing for any other reason is
    in `problems`."""
    if not session_store.is_owner(user):
        raise ValueError("no signed-in address")
    vault.dek_for(user)
    now = datetime.now(timezone.utc)
    chats = session_store.chat_summaries(client, user)
    if only:
        chats = [c for c in chats if (c["app"], c["id"]) == only]
        if not chats:
            raise ValueError("that chat no longer exists")
    blobs, problem = attachments.own_files(cfg, user)
    if only:
        blobs = {sid: held for sid, held in blobs.items() if sid == only[1]}
    problems = [f"Attached files could not be listed: {problem}"] if problem else []
    total = files = done = 0
    parts, folders = _Parts(), set()
    for stored in chats:
        mine = blobs.pop(stored["id"], [])
        try:
            content = session_store.load_session(client, stored["app"], user, stored["id"])
            if content is None:
                raise ValueError("deleted during the export")
        except vault.Locked:
            raise
        except Exception as e:
            problems.append(f"Chat {stored['id']} ({_when(stored.get('updated_at'))}), with "
                            f"{len(mine)} file(s): {e}")
            continue
        text, whole = chat_files(user, stored, content)
        title = _one_line(content.get("title")) or "Untitled"
        day = str(stored.get("updated_at") or "")[:10] or "undated"
        folder = unique(f"{day}_{safe_name(title).replace('.', '_')}", folders)
        entries = [(f"{folder}/chat.md", text.encode("utf-8", "replace"), False),
                   (f"{folder}/chat.json", whole.encode(), False)]
        # What one ZIP can take of this chat, whichever part it ends up in.
        room = PART_BYTES - README_BYTES - _END - sum(_cost(*e) for e in entries)
        held = {blob.name for blob in mine}
        named = {next((p for p in attachments.places(path) if p in held), path): a.get("name")
                 for m in content["messages"] for a in m.get("attachments") or []
                 for path in [a.get("gcs_path")] if path}
        taken = set()
        for blob in mine:
            name = named.pop(blob.name, None) or \
                blob.name.rsplit("/", 1)[1].replace(attachments.SEALED, ".png")
            said = f"File {_one_line(name)} ({_size(int(blob.size or 0))}) of chat “{title}”"
            path = f"{folder}/attachments/{unique(safe_name(name), taken)}"
            size = int(blob.size or 0)
            cost = _cost(path, b"", True) + size
            why = (f"over the {_mb(PART_BYTES)} a ZIP may have" if size > PART_BYTES else
                   f"the chat's files do not fit in one ZIP of {_mb(PART_BYTES)}" if cost > room
                   else f"over the {_mb(MAX_FILE_BYTES)} limit for all files"
                   if total + size > MAX_FILE_BYTES else None)
            if not why:
                try:
                    data = attachments.read_file(user, blob)
                except Exception as e:
                    why = str(e)
            if why:
                problems.append(f"{said}: {why}")
                continue
            total += size
            room -= cost
            files += 1
            entries.append((path, data, True))
        parts.add(folder, entries)
        done += 1
        if not problem:
            problems += [f"File {_one_line(name)} of chat “{title}”: not in storage"
                         for name in named.values()]
    left = sum(len(b) for b in blobs.values())
    if left:
        problems.append(f"{left} stored file(s) of chats that no longer exist")
    made = parts.close(_readme(now, user, done, files, problems, parts.names, only))
    stem = f"ai-ui-chat{'' if only else 's'}-{now:%Y-%m-%d}"
    names = [f"{stem}.zip"] if len(made) == 1 else \
        [f"{stem}-part{n}of{len(made)}.zip" for n in range(1, len(made) + 1)]
    return Export([Part(n, d, len(f)) for n, d, f in zip(names, made, parts.names)],
                  done, files, problems)


def _mb(n):
    return f"{n // 1_000_000} MB"


def _readme(now, user, chats, files, problems, parts, only=None):
    lines = ["AI UI: one chat" if only else "AI UI: all my chats", "",
             f"Exported: {now:%Y-%m-%d %H:%M} UTC", f"Account:  {user}",
             f"Chats:    {chats}", f"Files:    {files}", ""]
    if chats:
        lines += ["Each folder is one chat: chat.md to read, chat.json the whole chat as stored,",
                  "attachments/ its files. Images were converted to PNG when they were attached,",
                  "whatever their name says. Of documents only the text was kept: it is in",
                  "chat.json.", ""]
    if problems:
        lines += ["Not in the export:", *(f"  - {p}" for p in problems), ""]
    if chats:
        for n, folders in enumerate(parts, 1):
            lines += [f"Part {n} of {len(parts)}:", *(f"  - {f}" for f in folders), ""]
    return "\n".join(lines)
