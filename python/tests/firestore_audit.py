"""Judges every call to the fake Firestore (test_session_cache.py), and to the fake bucket
(test_account.py), by whose data it touches. `audit.user` is the address of who is signed in with Google, as the test says; whether
that session is in admin mode is asked of the app at the moment of the call.

What is allowed, and nothing else:
  aiui_<app>_sessions, and the messages under a chat: a query only with `owner ==
      <the HMAC of the signed-in address>`, a document only if it is theirs, before
      and after; and to move what is from before, a query with `user == <the address>`
  users: only one's own profile, never a query; the one from before is only read
      and deleted; and neither the name nor the picture that Google gives is written
  the address itself, or a plain hash of it, is written to neither
  the bucket: only one's own folder, attachments/<the HMAC>/; the one from before,
      attachments/<plain hash>/, is only listed, read and deleted, never written to
  token_ratios: everybody's, one document a model, and written to it only the model
      and numbers by kind of file: no person, no total, no time
  aiui_agents: as the chats, a query only with `owner ==`; what is under an agent only under
      one's own; and no brief is written in clear
  access: one's own record, never to decide about it; an owner in admin mode, all
"""
import hashlib
import re
import sys
from pathlib import Path

from conftest import owned

import attachments
import ui_mode

PY = Path(__file__).resolve().parent.parent
CHATS = re.compile(r"aiui_[a-z_]+_sessions(/[^/]+/messages)?")


GOOGLES = {"name", "picture", "email"}


def older_folder(email):
    """Where the images of an address were stored before, worked out here."""
    return f"attachments/{hashlib.sha256(email.encode()).hexdigest()[:16]}/"


def names(email, text):
    """Whether this text has the address in it, or the start of a plain hash of it."""
    forms = {email, email.lower()}
    return any(sign in text.lower() for sign in {email.lower(), *(
        hashlib.new(kind, form.encode()).hexdigest()[:12]
        for kind in ("sha256", "sha1", "md5", "sha512") for form in forms)})


class Audit:
    def __init__(self, fake, bucket=None):
        self.user, self.problems, self.seen, self.sites = None, [], set(), set()
        self.docs = fake.docs
        fake.watch = self
        if bucket:
            bucket.watch = self.bucket

    def bucket(self, op, name):
        self.seen.add((op, "files"))
        wrong = None
        if not self.user:
            wrong = "nobody is signed in"
        elif op == "write" and names(self.user, name):
            wrong = "a path that tells the address"
        elif not (name or "").startswith(f"attachments/{owned(self.user)}/") and (
                op == "write" or not (name or "").startswith(older_folder(self.user))):
            wrong = "not one's own folder"
        if wrong:
            self.problems.append(f"{op} {name} as {self.user}: {wrong}")

    def __call__(self, op, path, doc_id, filters=(), before=None, after=None):
        if op == "call":
            self.sites.add(_caller())
            return
        kind = "messages" if path.endswith("/messages") else \
            "chats" if CHATS.fullmatch(path) else "under an agent" if path.startswith("aiui_agents/") else path
        self.seen.add((op, kind))
        wrong = self._wrong(op, kind, path, doc_id, filters, before, after)
        if wrong:
            self.problems.append(f"{op} {path}/{doc_id or '*'} as {self.user}: {wrong}")

    def _wrong(self, op, kind, path, doc_id, filters, before, after):
        if not self.user:
            return "nobody is signed in"
        if kind != "access" and names(self.user, repr(after)):
            return "writes the address"
        if kind == "users" and GOOGLES & set(after or ()):
            return "writes what Google says about the person"
        owner = owned(self.user)
        if kind in ("chats", "messages"):
            if not CHATS.fullmatch(path):
                return "not a collection of the app's"
            if op == "query":
                asked = {(f.field, f.op, f.value) for f in filters}
                return None if ("owner", "==", owner) in asked or kind == "chats" and (
                    "user", "==", self.user) in asked else "not filtered on the owner"
            if after is not None and after.get("owner") != owner:
                return "not written as one's own"
            if before is not None and not self._own(before):
                return "somebody else's"
            if kind == "messages":      # may be written in the same commit as, or before, its chat
                chats, chat_id, _ = path.split("/")
                chat = self.docs.get(chats, {}).get(chat_id)
                if chat and not self._own(chat):
                    return "under somebody else's chat"
            return None
        if kind == "aiui_agents":
            if op == "query":
                asked = {(f.field, f.op, f.value) for f in filters}
                return None if ("owner", "==", owner) in asked else "not filtered on the owner"
            if after is not None and (after.get("owner") != owner or
                                      set(after["brief"]) != {"v", "kid", "data"}):
                return "not one's own, or a brief in clear"
            return None if before is None or before.get("owner") == owner else "somebody else's"
        if kind == "under an agent":
            agent = self.docs.get("aiui_agents", {}).get(path.split("/")[1])
            return None if agent and agent.get("owner") == owner else "under somebody else's agent"
        if kind == "users":
            return None if op != "query" and doc_id == owner or \
                op in ("get", "delete") and doc_id == self.user else "not one's own profile"
        if kind == "token_ratios":
            if op not in ("get", "write"):
                return "only read and written, one model at a time"
            if after is not None and (set(after) != {"model", "ratios"} or not all(
                    k in {"typed", *attachments.DOC_EXTS} and type(v) is float and v < 10
                    for k, v in after["ratios"].items())):
                return "more than a model's ratios"
            return None
        if kind == "aiui_runner":
            return None if op == "get" else "only the runner writes it"
        if kind == "access":
            if ui_mode.is_admin(self.user):
                return None
            if op == "query" or doc_id != self.user.lower():
                return "not one's own request, and not an owner in admin mode"
            decided = {k: (after or {}).get(k) for k in ("status", "decided_by", "decided_at")}
            if op == "delete" or op == "write" and decided != {
                    "status": "pending", "decided_by": None, "decided_at": None}:
                return "decides about one's own access"
            return None
        return "a collection this audit does not know"

    def _own(self, doc):
        return doc.get("owner") == owned(self.user) or \
            "owner" not in doc and doc.get("user") == self.user

    def unvisited(self):
        """Lines of the app that name a collection and that no call came from."""
        return sorted(_all_sites() - self.sites)


def _caller():
    """The line of the app that made this call."""
    frame = sys._getframe(1)
    while frame and not _is_app(frame.f_code.co_filename):
        frame = frame.f_back
    return f"{Path(frame.f_code.co_filename).name}:{frame.f_lineno}" if frame else "a test"


def _is_app(name):
    path = Path(name)
    return PY in path.parents and PY / "tests" not in path.parents


def _all_sites():
    return {f"{path.name}:{n}" for path in PY.rglob("*.py")
            if _is_app(str(path)) for n, line in enumerate(path.read_text().splitlines(), 1)
            if re.search(r"\.(collection|collection_group|collections|document_group)\(", line)}
