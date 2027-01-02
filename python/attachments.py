"""Chat attachments — turn pasted/dropped files into LLM context.

Chat lets you attach files to a turn (`st.chat_input(
accept_file="multiple")`) and then talk about them. This module is the shared
half: reading a file, turning it into something a model can consume, and
deciding what survives into Firestore.

Two kinds of attachment, handled differently on purpose:

  images     → normalised (RGB, downscaled) bytes, sent to the model as-is.
               The OpenAI-compatible server takes images inline as base64 data
               URIs in the request body; it never fetches a URL. Storage is
               therefore only about *replaying* an old session, never about the
               inference path.
  documents  → text, extracted once and appended to the prompt. The text is
               what the model needs, so the text is what gets persisted, all of
               it; the original file is not kept.

Storage (`gcs_bucket` in config.json):

  Firestore documents cap at 1 MiB, so attachment bytes must never be inlined
  into a saved session. Image bytes go to GCS, encrypted with the user's data
  key (vault.py) under a name that depends on key and content, and the message
  keeps only metadata. With no bucket configured everything
  still works — images just live in st.session_state and are gone once the
  browser session ends, which is the right default for local development.

A server may silently truncate an over-long prompt from the *front*, which would
quietly drop the system prompt and the document the user just attached. So
budget.py decides before sending how much of a document fits the model's window,
and both the user and the model are told of any that does not go whole.
"""

import base64
import hashlib
import io
import logging
import os
import sys
from typing import NamedTuple

import streamlit as st

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import budget
import session_store
import vault

IMAGE_EXTS = ["png", "jpg", "jpeg", "webp", "gif", "bmp"]
DOC_EXTS = [
    "pdf", "docx", "txt", "md", "csv", "tsv", "json", "yaml", "yml", "xml",
    "html", "py", "js", "ts", "tsx", "jsx", "java", "go", "rs", "c", "h",
    "cpp", "sh", "sql", "toml", "ini", "log",
]
ACCEPTED_EXTS = IMAGE_EXTS + DOC_EXTS

# Vision models tokenise a large image into ~1-2k tokens, so the long edge is
# capped well below typical camera output — it costs VRAM and latency without
# telling the model anything more.
MAX_IMAGE_EDGE = 1568

# A PDF is not read further than this: more than a window of a million tokens takes,
# and each page costs time.
PDF_CHARS = 4_000_000

BLOB_KEY = "_attachment_blobs"


# --- extraction ---------------------------------------------------------

def _ext(name):
    return os.path.splitext(name or "")[1].lstrip(".").lower()


def _sha(data):
    return hashlib.sha256(data).hexdigest()[:32]


def _extract_image(data):
    """Normalise to PNG bytes within MAX_IMAGE_EDGE. Returns (bytes, error)."""
    try:
        from PIL import Image
    except ImportError:
        return None, "pillow not installed"
    try:
        img = Image.open(io.BytesIO(data))
        # GIF/PNG can carry palette or alpha; models want plain RGB.
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        if max(img.size) > MAX_IMAGE_EDGE:
            ratio = MAX_IMAGE_EDGE / max(img.size)
            img = img.resize((max(1, int(img.width * ratio)),
                              max(1, int(img.height * ratio))), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue(), None
    except Exception as e:
        return None, f"could not read image: {e}"


def _extract_pdf(name, data):
    """(text, error, how many pages at the end were not read)."""
    try:
        from pypdf import PasswordType, PdfReader
    except ImportError:
        return None, "pypdf not installed — cannot read PDFs", 0
    # Its warnings quote the file they are about, and would go to the server's log.
    logging.getLogger("pypdf").setLevel(logging.CRITICAL + 1)
    try:
        reader = PdfReader(io.BytesIO(data))
        # Most "protected" files open without a password: only copying and printing
        # are restricted.
        if reader.is_encrypted and reader.decrypt("") == PasswordType.NOT_DECRYPTED:
            return None, (f"{name} is password-protected: open it, save a copy without a "
                          "password, and attach that."), 0
        pages, length, unread = [], 0, 0
        for i, page in enumerate(reader.pages, 1):
            text = (page.extract_text() or "").strip()
            if text:
                pages.append(f"--- page {i} ---\n{text}")
                length += len(text)
            if length > PDF_CHARS:
                unread = len(reader.pages) - i
                break
        if not pages:
            return None, ("no text found — it may be a scanned image. "
                          "Attach it as an image instead so a vision model can read it."), 0
        return "\n\n".join(pages), None, unread
    except Exception as e:
        return None, f"could not read PDF: {e}", 0


def _extract_docx(data):
    try:
        import docx
    except ImportError:
        return None, "python-docx not installed — cannot read .docx"
    try:
        doc = docx.Document(io.BytesIO(data))
        parts = [p.text for p in doc.paragraphs if p.text.strip()]
        for table in doc.tables:
            for row in table.rows:
                cells = [c.text.strip() for c in row.cells]
                if any(cells):
                    parts.append(" | ".join(cells))
        text = "\n".join(parts).strip()
        return (text, None) if text else (None, "document is empty")
    except Exception as e:
        return None, f"could not read .docx: {e}"


def _extract_plain(data):
    """The text of a file that has no format of its own. Any bytes at all are valid
    latin-1, and most are UTF-16: text is what has no control characters in it."""
    if not data.strip():
        return None, "the file is empty"
    wide = data[:2] in (b"\xff\xfe", b"\xfe\xff") or b"\0" in data
    for encoding in ("utf-16", "utf-16-le", "utf-16-be") if wide else ("utf-8", "latin-1"):
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        odd = sum(c < " " and c not in "\t\n\r\f\v\b\x1b" or c == "\ufffe" for c in text)
        if odd <= len(text) // 1000 and "\0" not in text:
            return text, None
    return None, "unknown format: it is not a text file"


def extract(name, data):
    """Build one attachment record from raw bytes.

    Returns {kind, name, ext, size, sha, image_bytes|text, error}. A record with
    `error` set is still returned so the UI can show what went wrong next to the
    file it belongs to.
    """
    ext = _ext(name)
    record = {"name": name, "ext": ext, "size": len(data), "sha": _sha(data),
              "kind": "image" if ext in IMAGE_EXTS else "document", "error": None}

    if ext in IMAGE_EXTS:
        image_bytes, err = _extract_image(data)
        record["error"] = err
        if image_bytes:
            record["image_bytes"] = image_bytes
            record["size"] = len(image_bytes)
            record["sha"] = _sha(image_bytes)
        return record

    if ext == "pdf":
        text, err, unread = _extract_pdf(name, data)
        if unread:
            record["pages_unread"] = unread
    elif ext == "docx":
        text, err = _extract_docx(data)
    else:
        text, err = _extract_plain(data)

    record["error"] = err
    if text:
        record["text"] = text
    return record


# --- blob storage -------------------------------------------------------

def _blobs():
    """Per-browser-session image cache. Never persisted."""
    return st.session_state.setdefault(BLOB_KEY, {})


def _bucket_key(cfg):
    """The config fields get_bucket() reads, as a hashable cache key."""
    return (
        (cfg.get("gcs_bucket") or "").strip(),
        cfg.get("gcp_project") or "",
        cfg.get("secret_service_account") or "",
        cfg.get("secret_firebase_config") or "",
    )


@st.cache_resource(show_spinner=False)
def _bucket(key):
    """Keyed on _bucket_key rather than the cfg dict, which is unhashable."""
    name, project, sa_secret, fb_secret = key
    cfg = {"gcs_bucket": name, "gcp_project": project}
    if sa_secret:
        cfg["secret_service_account"] = sa_secret
    if fb_secret:
        cfg["secret_firebase_config"] = fb_secret
    return session_store.get_bucket(cfg)


def bucket_for(cfg):
    key = _bucket_key(cfg)
    if not key[0]:
        return None, ""
    return _bucket(key)


def _owner_prefix(user):
    """The folder that holds everything this user attached, and only that."""
    return f"attachments/{session_store.owner_id(user)}/"


def _older_prefix(user):
    """The folder before that: a plain hash of the address, so anybody who has an
    address can tell whose it is. update_older() empties it; nothing is put there."""
    return f"attachments/{hashlib.sha256(user.encode()).hexdigest()[:16]}/"


SEALED = ".enc"         # what an encrypted object's name ends with


def _path(user, session_id, sha):
    """Where an image was stored before there was encryption."""
    return f"{_older_prefix(user)}{session_id}/{sha}.png"


def _sealed_path(dek, user, session_id, sha):
    """Content-addressed, so re-pasting the same image reuses one object."""
    return f"{_owner_prefix(user)}{session_id}/{vault.file_name(dek, sha)}{SEALED}"


def places(path):
    """Where the image that a chat of this session's user names by `path` can be, the
    likeliest first. The chats are not rewritten when update_older() moves an image:
    the new path follows from the old."""
    folder, _, name = path.rpartition("/")
    if not name.endswith(SEALED):
        sha, _, ext = name.rpartition(".")
        name = f"{vault.file_name(vault.dek_for(), sha or ext)}{SEALED}"
    sealed, user = f"{folder}/{name}", vault.opened_for()
    older = _older_prefix(user) if user else None
    moved = [_owner_prefix(user) + sealed[len(older):]] if older and path.startswith(older) else []
    return list(dict.fromkeys([*moved, sealed, path]))


def _opened(path, stored):
    """The bytes of an object as they were attached. Raises vault.Locked and
    vault.Unreadable; one from before encryption is what it is."""
    dek = vault.dek_for()
    return vault.unseal_file(dek, path, stored) if path.endswith(SEALED) else stored


def own_files(cfg, user):
    """({session id: [blob, …]}, error): everything stored for this user."""
    bucket, err = bucket_for(cfg)
    if bucket is None:
        return {}, err or None
    found, held = {}, set()
    try:
        for prefix in (_owner_prefix(user), _older_prefix(user)):
            for blob in bucket.list_blobs(prefix=prefix):
                sid, _, name = blob.name[len(prefix):].partition("/")
                # not twice, if a move stored the new one and could not delete the old
                if name and held.isdisjoint(places(blob.name)):
                    held.add(blob.name)
                    found.setdefault(sid, []).append(blob)
    except Exception as e:
        return {}, str(e)
    return found, None


def read_file(user, blob):
    """The bytes of one of own_files(), as they were attached."""
    vault.dek_for(user)
    return _opened(blob.name, blob.download_as_bytes())


class Updated(NamedTuple):
    """What update_older() did."""
    encrypted: int      # images that were still stored as they were attached
    moved: int          # encrypted images that were in the older folder
    errors: list


def update_older(cfg, user):
    """Move every image in this user's older folder to the present one, also those whose
    chat is gone. An encrypted one is tied to its path, so it is decrypted and encrypted
    anew; one that this key cannot read is moved as it is, and stays unreadable. The old
    object goes once the new one is stored: safe to stop anywhere and run again."""
    if not session_store.is_owner(user):
        return Updated(0, 0, ["no signed-in address"])
    dek = vault.dek_for(user)
    bucket, err = bucket_for(cfg)
    if bucket is None:
        return Updated(0, 0, [err] if err else [])
    try:
        found = list(bucket.list_blobs(prefix=_older_prefix(user)))
    except Exception as e:
        return Updated(0, 0, [str(e)])
    encrypted = moved = 0
    errors = []
    for blob in found:
        try:
            path = places(blob.name)[0]
            target = bucket.blob(path)
            if not target.exists():
                data = blob.download_as_bytes()
                try:
                    data = vault.seal_file(dek, path, _opened(blob.name, data))
                except vault.Unreadable:
                    pass
                target.upload_from_string(data, content_type="application/octet-stream")
            blob.delete()
            if blob.name.endswith(SEALED):
                moved += 1
            else:
                encrypted += 1
        except Exception as e:
            if not _is_gone(blob):      # it is, if another tab was faster
                errors.append(str(e))
    if found:
        _download.clear()
    return Updated(encrypted, moved, errors)


def _is_gone(blob):
    try:
        return not blob.exists()
    except Exception:
        return False


def delete_all(cfg, user):
    """Delete every stored file of this user, also those whose chat is long
    gone. Returns (how many went, [errors]). The owner is in the object's name
    (_owner_prefix), so nothing is guessed from the chats."""
    if not session_store.is_owner(user):
        return 0, ["no signed-in address"]
    return _delete_under(cfg, _owner_prefix(user), _older_prefix(user))


def delete_all_chats(cfg, client, user):
    """Delete everything stored for this user, in every app, and leave empty
    chats on the pages. Returns (whether nothing is left, a sentence)."""
    chats, errors = session_store.delete_all_sessions(client, user)
    files, file_errors = delete_all(cfg, user)
    errors += file_errors
    for app in session_store.APPS:
        session_store.close_in_page(app)
    text = (f"Deleted {chats} chat{'' if chats == 1 else 's'} and "
            f"{files} attached file{'' if files == 1 else 's'}.")
    if errors:
        text += (f" {len(errors)} error{'' if len(errors) == 1 else 's'}, so something may be "
                 "left; try again: " + "; ".join(errors[:3]))
    return not errors, text


class Deleted(NamedTuple):
    """What delete_chat() did."""
    chat: bool          # the chat itself is gone
    files: int          # how many of its files went
    untied: int         # files it names that are not in its own folder: left alone
    errors: list        # sentences; the chat is still there if there are any

    def problem(self):
        """What the user must be told, or None."""
        said = list(self.errors)
        if self.untied:
            said.append(untied_sentence(self.untied))
        return " ".join(said) or None


def untied_sentence(n):
    return (f"{n} attached file{'' if n == 1 else 's'} could not be tied to its chat, so "
            f"{'it was' if n == 1 else 'they were'} left in storage.")


def delete_chat(cfg, client, app, user, session_id):
    """Delete one chat of this user with the files in its folder. The files go
    first: if one cannot be deleted the chat stays, to be tried again, rather
    than leaving a file nobody can find. Never raises."""
    # An empty id would make the folder below everything the user has.
    if not session_id or "/" in session_id:
        return Deleted(False, 0, 0, ["That is not a chat."])
    files = 0
    try:
        try:
            data = session_store.load_session(client, app, user, session_id)
        except vault.Unreadable:            # its owner may still delete it
            data = {}
        if data is None:                    # not theirs, or gone already
            return Deleted(False, 0, 0, [])
        folders = tuple(f"{prefix}{session_id}/"
                        for prefix in (_owner_prefix(user), _older_prefix(user)))
        named = {r.get("gcs_path") for m in data.get("messages") or []
                 for r in m.get("attachments") or [] if r.get("gcs_path")}
        files, errors = _delete_under(cfg, *folders)
        if errors:
            return Deleted(False, files, 0, errors)
        gone = session_store.delete_session(client, app, user, session_id)
        return Deleted(gone, files, len([p for p in named if not p.startswith(folders)]), [])
    except Exception as e:
        return Deleted(False, files, 0, [str(e)])


def _delete_under(cfg, *prefixes):
    """Delete every object whose name starts with one of these: (how many, [errors]).
    The long messages kept there (session_store.is_body) go too, and are not counted:
    they are the chat, not files somebody attached."""
    bucket, err = bucket_for(cfg)
    if bucket is None:
        return 0, [err] if err else []      # "" : no bucket, nothing was stored
    deleted, errors = 0, []
    try:
        blobs = [blob for prefix in prefixes for blob in bucket.list_blobs(prefix=prefix)]
    except Exception as e:
        return 0, [str(e)]
    for blob in blobs:
        try:
            blob.delete()
            deleted += not session_store.is_body(blob.name)
        except Exception as e:
            errors.append(str(e))
    st.session_state.pop(BLOB_KEY, None)    # this browser session's copies …
    _download.clear()                       # … and the process's
    return deleted, errors


def store(cfg, user, session_id, records):
    """Upload image attachments, encrypted, and stamp each record with its
    `gcs_path`. Without this user's data key nothing is uploaded.

    Always caches bytes in the session first, so a bucket that is missing or
    misconfigured degrades to session-only storage instead of breaking the turn.
    """
    for r in records:
        if r.get("image_bytes"):
            _blobs()[r["sha"]] = r["image_bytes"]

    bucket, err = bucket_for(cfg)
    if bucket is None:
        return err or None
    try:
        dek = vault.dek_for(user)
    except vault.Locked:
        return None         # no store, so no key: nothing of this chat is saved

    for r in records:
        data = r.get("image_bytes")
        if not data or r.get("gcs_path"):
            continue
        path = _sealed_path(dek, user, session_id, r["sha"])
        try:
            blob = bucket.blob(path)
            if not blob.exists():
                blob.upload_from_string(vault.seal_file(dek, path, data),
                                        content_type="application/octet-stream")
            r["gcs_path"] = path
        except Exception as e:
            return f"could not store attachment: {e}"
    return None


@st.cache_data(ttl=600, show_spinner=False)
def _download(key, path):
    """An object as stored: this cache is the whole process's."""
    bucket, _ = _bucket(key)
    if bucket is None:
        return None
    try:
        return bucket.blob(path).download_as_bytes()
    except Exception:
        return None


def _load(cfg, record):
    """Image bytes for a record: session cache first, then GCS. None if gone;
    raises as _opened() does."""
    data = _blobs().get(record.get("sha"))
    if data:
        return data
    key, path = _bucket_key(cfg), record.get("gcs_path")
    if path and key[0]:
        for place in places(path):
            data = _download(key, place)
            if data:
                data = _blobs()[record["sha"]] = _opened(place, data)
                return data
    return None


def load_image(cfg, record):
    """Image bytes for a record, or None when they cannot be had."""
    try:
        return _load(cfg, record)
    except (vault.Locked, vault.Unreadable):
        return None


def _why_missing(cfg, record):
    try:
        return "" if _load(cfg, record) else " — not retained"
    except (vault.Locked, vault.Unreadable):
        return f" — {vault.UNREADABLE[0].lower()}{vault.UNREADABLE[1:]}"


# --- turning records into model context ---------------------------------

def persistable(records):
    """Strip raw bytes so a message can go into a Firestore document.

    Document *text* is kept — it is what the model reads, and keeping it means a
    reloaded session still has the document in context. Image bytes are never
    kept: they live in GCS (via `gcs_path`) or nowhere.
    """
    out = []
    for r in records:
        meta = {k: r[k] for k in ("name", "ext", "size", "sha", "kind") if k in r}
        for key in ("gcs_path", "error", "text", "sent", "cut", "pages_unread"):
            if r.get(key):
                meta[key] = r[key]
        out.append(meta)
    return out


def _why_unread(cfg, record, send_images):
    """Why the model does not get what is in this file, or "" if it does."""
    name, error = record["name"], " ".join(str(record.get("error") or "").split())
    if error:
        # a sentence about the file has its name already
        return error[len(name):].strip().removeprefix("is ") if error.startswith(f"{name} ") \
            else error
    if record.get("kind") != "image":
        return "" if record.get("text") else "no text was found in it"
    if not send_images:
        return "the model in use cannot see images"
    if record.get("image_bytes") or cfg is None:
        return ""
    return _why_missing(cfg, record).removeprefix(" — ").replace(
        "not retained", "the image was not kept")


def unread_note(cfg, records, send_images=True):
    """What the model is told of the files it cannot be given. Without it, it would
    know nothing of them and answer as if it had read them."""
    lines = [f'The file "{r["name"]}" could not be read: {why[:300].rstrip(".")}.'
             for r in records for why in [_why_unread(cfg, r, send_images)] if why]
    if not lines:
        return ""
    return "\n".join(lines) + ("\nTell the user which file could not be read, and why. Do not "
                               "guess what is in it.")


def document_context(records):
    """The document half of the prompt: extracted text, wrapped; whole, but for what
    budget.fit() found no room for."""
    blocks = []
    for r in records:
        if r.get("text"):
            blocks.append(f'<attached_file name="{r["name"]}">\n{budget.sent_text(r)}'
                          f'{budget.model_note(r)}\n</attached_file>')
    if not blocks:
        return ""
    return ("The user attached the following file(s). Use them to answer.\n\n"
            + "\n\n".join(blocks))


def images(cfg, records):
    """Image bytes for the model, in attachment order. Missing blobs skipped."""
    out = []
    for r in records:
        if r.get("kind") != "image":
            continue
        data = r.get("image_bytes") or load_image(cfg, r)
        if data:
            out.append(data)
    return out


def data_urls(cfg, records):
    """As `images`, but base64 data URIs — the shape LangChain's `image_url` wants."""
    return [f"data:image/png;base64,{base64.b64encode(d).decode()}"
            for d in images(cfg, records)]


def prompt_with_context(text, records, cfg=None, send_images=True):
    """User text plus document context and what could not be read, as one string."""
    return "\n\n".join(part for part in (document_context(records),
                                         unread_note(cfg, records, send_images), text) if part)


def openai_messages(cfg, messages, send_images=True, max_images=4):
    """Build OpenAI-format `messages` from stored history.

    Every message is a fresh dict. The stored history holds only the user's
    typed text plus attachment metadata; document text and image bytes are
    folded in here and never written back — mutating the stored messages
    instead would push image bytes into the session that goes to Firestore,
    which caps at 1 MiB per document.

    Images ride along as `image_url` content parts with data URIs, and are
    re-sent so follow-up questions can still see them, but each one costs
    ~1-2k tokens of context and VRAM, so only the newest `max_images`
    survive; older turns keep their text and lose their pictures.
    """
    payload = []
    per_msg_images = []  # parallel list: blobs per message (newest-first budgeting)
    for m in messages:
        records = m.get("attachments") or []
        content = [{"type": "text",
                    "text": prompt_with_context(m.get("content", ""), records, cfg,
                                                send_images)}]
        blobs = []
        if send_images:
            blobs = images(cfg, records)
        payload.append({"role": m["role"], "content": content})
        per_msg_images.append((payload[-1], blobs))

    left = max_images
    for msg, blobs in reversed(per_msg_images):
        if not blobs:
            continue
        if left <= 0:
            blobs.clear()
        elif len(blobs) > left:
            blobs[:] = blobs[:left]
            left = 0
        else:
            left -= len(blobs)
        for b in blobs:
            msg["content"].append({
                "type": "image_url",
                "image_url": {"url": f"data:image/png;base64,{base64.b64encode(b).decode()}"},
            })

    return payload


# --- UI -----------------------------------------------------------------

def render(cfg, records, show_images=True):
    """Show a turn's attachments: image previews, then a chip per file."""
    if not records:
        return

    if show_images:
        previews = [(r, load_image(cfg, r)) for r in records if r.get("kind") == "image"]
        previews = [(r, d) for r, d in previews if d]
        # Four to a row, so a turn with many images wraps instead of losing some.
        for start in range(0, len(previews), 4):
            row = previews[start:start + 4]
            for col, (r, data) in zip(st.columns(4), row):
                col.image(data, caption=r["name"], width="stretch")

    chips = []
    for r in records:
        human = budget.human(r.get("size", 0))
        if r.get("error"):
            name, error = r["name"], r["error"]
            # a sentence about the file has its name already
            chips.append(f":material/warning: `{name}`" + (error[len(name):] if error.startswith(f"{name} ")
                                           else f" — {error}"))
        elif r.get("kind") == "image":
            chips.append(f'`{r["name"]}` ({human}{_why_missing(cfg, r)})')
        else:
            chips.append(f'`{r["name"]}` ({human})')
    st.caption(" · ".join(chips))
    for said in filter(None, map(budget.notice, records)):
        st.warning(said, icon=":material/content_cut:")


def read(files):
    """Uploaded files as records; nothing is stored yet."""
    return [extract(f.name, f.read()) for f in files or []]


def prepare(files, cfg, user, session_id):
    """Read uploaded files into records and store their blobs.

    Returns (records, error) — `error` describes a storage problem only; the
    records are usable either way.
    """
    records = read(files)
    if not records:
        return [], None
    return records, store(cfg, user, session_id, records)
