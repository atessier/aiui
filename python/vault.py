"""The encryption keys: made, wrapped, and held for one browser session.

  * the **user key**, 128 random bits, is given to the user once and to nobody
    else: it is never stored, logged, sent to the gateway or put in a message;
  * the **data key** (DEK), 256 random bits, encrypts what is stored. The user's
    profile holds it only wrapped: AES-256-GCM under a key derived from the user
    key with HKDF-SHA256. Unwrapped it lives in this session's memory alone.

So what is stored can be read only while its owner has given their key here, and
a lost user key cannot be replaced by anybody. Nothing here draws a page or
reaches Firestore: unlock.py and session_store.py do.
"""
from __future__ import annotations

import base64
import hmac
import json
import secrets
from datetime import datetime, timezone

import streamlit as st
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

USER_KEY_BYTES = 16
DEK_BYTES = 32
SALT_BYTES = 16
NONCE_BYTES = 12
INFO = b"aiui user key wraps data key, v1"

_OPEN_KEY = "_vault_open"       # {"user", "dek", "record"} while unlocked


class WrongKey(Exception):
    """Not the key of this record. Says no more: never what was typed."""

    def __init__(self):
        super().__init__("That key does not open your chats.")


class Locked(Exception):
    """No data key in this session, or no longer the right one."""


UNREADABLE = "Cannot be read with this key"


class Unreadable(Exception):
    """A stored chat or file this data key does not decrypt."""

    def __init__(self):
        super().__init__(UNREADABLE)


# --- the user key, as people see it ------------------------------------------

def new_user_key() -> bytes:
    return secrets.token_bytes(USER_KEY_BYTES)


def shown(user_key: bytes) -> str:
    """ABCD-EFGH-IJKL-MNOP-QRST-UVWXYZ: 26 base32 characters, so the last group
    has six."""
    text = base64.b32encode(user_key).decode().rstrip("=")
    return "-".join([text[i:i + 4] for i in range(0, 20, 4)] + [text[20:]])


def tidy(typed: str) -> str:
    """What was meant: case, spaces and dashes do not count, and 0, 1 and 8,
    which base32 does not have, are the letters they look like."""
    kept = "".join(c for c in str(typed or "").upper() if c.isalnum())
    return kept.translate(str.maketrans("018", "OIB"))


def last_group(user_key: bytes) -> str:
    return shown(user_key).rsplit("-", 1)[1]


def parse(typed: str) -> bytes:
    try:
        key = base64.b32decode(tidy(typed) + "======")
    except ValueError:
        raise WrongKey() from None
    if len(key) != USER_KEY_BYTES:
        raise WrongKey()
    return key


# --- the data key, wrapped -----------------------------------------------------

def new_dek() -> bytes:
    return secrets.token_bytes(DEK_BYTES)


def _bound(*parts) -> bytes:
    """Associated data naming what a ciphertext belongs to; as JSON, so that no
    two lists of parts can read the same."""
    return json.dumps(parts).encode()


def _wrapping_key(user_key: bytes, salt: bytes) -> bytes:
    return HKDF(algorithm=SHA256(), length=32, salt=salt, info=INFO).derive(user_key)


def wrap(dek: bytes, user_key: bytes, user: str, version: int = 1) -> dict:
    """The record the profile holds. `version` counts the user's keys."""
    salt, nonce = secrets.token_bytes(SALT_BYTES), secrets.token_bytes(NONCE_BYTES)
    sealed = AESGCM(_wrapping_key(user_key, salt)).encrypt(
        nonce, dek, _bound("dek", user, version))
    return {"version": version, "salt": salt, "wrapped": nonce + sealed,
            "created_at": datetime.now(timezone.utc).isoformat()}


def unwrap(record: dict, user_key: bytes, user: str) -> bytes:
    """The data key; WrongKey if this is not the key that wrapped it."""
    try:
        blob = bytes(record["wrapped"])
        return AESGCM(_wrapping_key(user_key, bytes(record["salt"]))).decrypt(
            blob[:NONCE_BYTES], blob[NONCE_BYTES:],
            _bound("dek", user, record["version"]))
    except (InvalidTag, KeyError, TypeError, ValueError):
        raise WrongKey() from None


# --- a chat, sealed ----------------------------------------------------------------

SEAL_VERSION = 1


def _chat_part(app, doc_id, user, part) -> bytes:
    if isinstance(part, int):
        return _bound("message", SEAL_VERSION, app, doc_id, part, user)
    return _bound(part, SEAL_VERSION, app, doc_id, user)


def seal(dek: bytes, app: str, doc_id: str, user: str, content, part="chat") -> dict:
    """`content` in one AES-256-GCM blob, tied to its chat, app, owner and the
    `part` of the chat it is: a message's index, "title", or "chat" for all of it
    in one, as it was stored before. A new random nonce each time, so writing the
    same thing twice gives two different blobs."""
    nonce = secrets.token_bytes(NONCE_BYTES)
    # surrogatepass: a half emoji in a reply must not cost the whole chat
    text = json.dumps(content, ensure_ascii=False, separators=(",", ":"))
    return {"v": SEAL_VERSION, "data": nonce + AESGCM(dek).encrypt(
        nonce, text.encode("utf-8", "surrogatepass"),
        _chat_part(app, doc_id, user, part))}


def unseal(dek: bytes, app: str, doc_id: str, user: str, enc: dict, part="chat"):
    try:
        if enc["v"] != SEAL_VERSION:
            raise Unreadable()
        blob = bytes(enc["data"])
        return json.loads(AESGCM(dek).decrypt(blob[:NONCE_BYTES], blob[NONCE_BYTES:],
                                              _chat_part(app, doc_id, user, part)))
    except (InvalidTag, KeyError, TypeError, ValueError):
        raise Unreadable() from None


# --- a file, sealed ----------------------------------------------------------------

_FILE_MARK = b"\x01"            # the format's version, first byte of every file


def seal_file(dek: bytes, path: str, data: bytes) -> bytes:
    """An attachment as the bucket holds it, tied to its place there."""
    nonce = secrets.token_bytes(NONCE_BYTES)
    return _FILE_MARK + nonce + AESGCM(dek).encrypt(nonce, data, _bound("file", 1, path))


def unseal_file(dek: bytes, path: str, blob: bytes) -> bytes:
    start = 1 + NONCE_BYTES
    try:
        if blob[:1] != _FILE_MARK:
            raise Unreadable()
        return AESGCM(dek).decrypt(blob[1:start], blob[start:], _bound("file", 1, path))
    except (InvalidTag, ValueError):
        raise Unreadable() from None


def file_name(dek: bytes, sha: str) -> str:
    """The name a file with this content gets: the same one each time, so that
    pasting an image again reuses its object, yet telling nobody without the
    data key which image it is, as its plain hash would."""
    return hmac.new(dek, b"file name\0" + sha.encode(), "sha256").hexdigest()[:32]


# --- this session ----------------------------------------------------------------

def open_with(user: str, dek: bytes, record: dict) -> None:
    st.session_state[_OPEN_KEY] = {"user": user, "dek": dek, "record": record}


def is_open(user: str) -> bool:
    return (st.session_state.get(_OPEN_KEY) or {}).get("user") == user


def opened_for() -> str | None:
    """Whose chats this session has open."""
    return (st.session_state.get(_OPEN_KEY) or {}).get("user")


def dek_for(user: str | None = None) -> bytes:
    """The data key of this user; without a name, of whoever this session is
    open for."""
    if not (is_open(user) if user else st.session_state.get(_OPEN_KEY)):
        raise Locked("your chats are locked; reload the page to give your encryption key")
    return st.session_state[_OPEN_KEY]["dek"]


def record_for(user: str) -> dict:
    """The profile's record as it was when this session was unlocked."""
    dek_for(user)
    return st.session_state[_OPEN_KEY]["record"]


def close() -> None:
    st.session_state.pop(_OPEN_KEY, None)
