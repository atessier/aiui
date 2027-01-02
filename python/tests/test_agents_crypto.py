"""What Python seals for an owner, the browser's code opens, and nobody else.

The browser's code (agents_browser.js and the bundled libsodium) runs in node; PyNaCl
seals, as the runner on the rig does.

    .venv/bin/python -m pytest python/tests/test_agents_crypto.py -q
"""
import base64
import hashlib
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from conftest import owned

import agent_format
import vault

nacl_public = pytest.importorskip("nacl.public", reason="pip install pynacl")

PY = Path(__file__).resolve().parent.parent
OWNER, OTHER = owned("dev@example.invalid"), owned("other@example.invalid")
AGENT, RESULT = "a" * 32, "b" * 32
CONTENT = {"group": "match", "title": "RTX 4060 Ti 16 Go, très bon état 👍", "price": 380.0,
           "source": "Kijiji", "reasons": ["Under the target"], "link": "https://example.com/1",
           "first_seen": "2026-12-29", "dropped_from": 420.0}


def locked(record, owner=OWNER):
    return {"owner": owner, "version": record["version"], "salt": agent_format.b64(record["salt"]),
            "wrapped": agent_format.b64(record["wrapped"])}


def browser(user_key, record, boxes=(), owner=OWNER, typed=None):
    ask = {"typed": typed or vault.shown(user_key), "locked": locked(record, owner),
           "boxes": [{"place": p, "sealed": agent_format.b64(s)} for p, s in boxes]}
    done = subprocess.run(["node", str(PY / "tests" / "agents_open.mjs")], input=json.dumps(ask),
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def place(kind="result", owner=OWNER, agent=AGENT, id=RESULT):
    return {"kind": kind, "owner": owner, "agent": agent, "id": id}


class Person:
    def __init__(self, owner=OWNER):
        self.owner, self.key, self.dek = owner, vault.new_user_key(), vault.new_dek()
        self.record = vault.wrap(self.dek, self.key, owner)
        self.public = base64.b64decode(browser(self.key, self.record, owner=owner)["publicKey"])

    def open(self, *boxes):
        return browser(self.key, self.record, boxes, self.owner)["opened"]


@pytest.fixture(scope="module")
def me():
    return Person()


def sealed_for(person, content=CONTENT, **where):
    p = place(**where)
    data = agent_format.payload(p["kind"], p["owner"], p["agent"], p["id"], content)
    return nacl_public.SealedBox(nacl_public.PublicKey(person.public)).encrypt(data)


def test_the_browser_opens_what_pynacl_sealed_and_not_what_was_changed(me):
    box = sealed_for(me)
    # one bit in the sender's temporary key, in the tag, in the text, and at the end; then cut
    changed = [box[:i] + bytes([box[i] ^ 1]) + box[i + 1:] for i in (0, 33, 60, len(box) - 1)]
    changed += [box[:-1], box[:40], b"", box + b"\0"]
    assert me.open((place(), box)) == [CONTENT]
    assert me.open(*((place(), c) for c in changed)) == [None] * len(changed)


def test_the_helper_for_the_runner_is_the_same_box(me):
    run = {"sources": [{"source": "kijiji", "ok": False, "error": "blocked by site", "found": 0}]}
    data = agent_format.payload("run", OWNER, AGENT, RESULT, run)
    assert me.open((place("run"), agent_format.seal(me.public, data))) == [run]


@pytest.mark.parametrize("elsewhere", [{"kind": "run"}, {"owner": OTHER}, {"agent": "c" * 32},
                                       {"id": "d" * 32}])
def test_a_result_opens_only_at_its_own_place(me, elsewhere):
    assert me.open((place(**elsewhere), sealed_for(me))) == [None]


def test_nobody_else_opens_it(me):
    other = Person(OTHER)
    assert other.public != me.public
    assert other.open((place(), sealed_for(me))) == [None]


def test_the_pair_is_the_libsodium_one_and_outlives_a_changed_key(me):
    """The same derivation worked out here, and "Change key" wraps the same data key."""
    from cryptography.hazmat.primitives.hashes import SHA256
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    private = HKDF(algorithm=SHA256(), length=32, salt=OWNER.encode(),
                   info=b"aiui agent results x25519 v1").derive(me.dek)
    assert bytes(nacl_public.PrivateKey(private).public_key) == me.public
    new = vault.new_user_key()
    record = vault.wrap(me.dek, new, OWNER, 2)
    assert browser(new, record, [(place(), sealed_for(me))])["opened"] == [CONTENT]


def test_the_key_as_typed_and_a_wrong_one(me):
    sloppy = vault.shown(me.key).lower().replace("-", " ").replace("o", "0").replace("i", "1")
    assert browser(me.key, me.record, typed=sloppy)["publicKey"] == agent_format.b64(me.public)
    for typed in (vault.shown(vault.new_user_key()), "ABCD", "é" * 26):
        said = browser(me.key, me.record, typed=typed)
        assert set(said) == {"error"} and typed not in said["error"]


def test_libsodium_is_the_pinned_one_and_from_no_other_place():
    """The files of npm's libsodium 0.9.0 and libsodium-wrappers 0.9.0, unchanged."""
    want = {"libsodium.mjs": "a1a14dbec7859ddd1c8ed7749143653f06155d82e038e5106fbf2c2ea6942a6f",
            "libsodium-wrappers.mjs":
                "20ee63d0983c7428d8ce4fa82707aed0a07f7ce6dba1bcbb5e88b890f32ebbc6"}
    for name, sha in want.items():
        data = (PY / "static" / "sodium" / name).read_bytes()
        assert hashlib.sha256(data).hexdigest() == sha
    assert (PY / "static" / "sodium" / "LICENSE").exists()
    js = (PY / "agents_browser.js").read_text()
    assert "https://" not in js.replace("https://…", "") and "localStorage" not in js


def test_the_server_cannot_open_a_result():
    """No code for it, and the library is not in what the app installs."""
    for path in PY.glob("*.py"):
        text = path.read_text()
        assert "agent results x25519" not in text and "SealedBox(PrivateKey" not in text, path
    assert "nacl" not in (PY / "chat" / "requirements.txt").read_text().lower()


# --- the brief and the memory --------------------------------------------------------

SECRET = "a fake agent key, for tests"


def test_a_brief_opens_with_the_secret_at_its_place_only():
    keys, brief = agent_format.Keys(SECRET), {"what": "GPU 16 Go 👍", "target": 400}
    enc = keys.seal_brief(OWNER, AGENT, brief)
    assert keys.open_brief(OWNER, AGENT, enc) == brief and b"GPU" not in enc["data"]
    assert keys.seal_brief(OWNER, AGENT, brief)["data"] != enc["data"]
    bad = {**enc, "data": enc["data"][:-1] + bytes([enc["data"][-1] ^ 1])}
    for where in ((keys, OTHER, AGENT, enc), (keys, OWNER, "c" * 32, enc), (keys, OWNER, AGENT, bad),
                  (keys, OWNER, AGENT, {}), (keys, OWNER, AGENT, None),
                  (agent_format.Keys(SECRET + "2"), OWNER, AGENT, enc)):
        with pytest.raises(agent_format.Unreadable):
            where[0].open_brief(*where[1:])


def test_a_short_secret_is_refused():
    with pytest.raises(ValueError):
        agent_format.Keys("short")


def test_a_fingerprint_needs_the_secret_and_differs_by_agent():
    keys = agent_format.Keys(SECRET)
    one = keys.fingerprint(OWNER, AGENT, "kijiji", "1700000001")
    assert one == agent_format.Keys(SECRET + "\n").fingerprint(OWNER, AGENT, "kijiji", "1700000001")
    others = {agent_format.Keys(SECRET + "2").fingerprint(OWNER, AGENT, "kijiji", "1700000001"),
              keys.fingerprint(OTHER, AGENT, "kijiji", "1700000001"),
              keys.fingerprint(OWNER, "c" * 32, "kijiji", "1700000001"),
              keys.fingerprint(OWNER, AGENT, "kijiji", "1700000002"),
              hashlib.sha256(b"kijiji1700000001").hexdigest()}
    assert len(others) == 5 and one not in others


def test_away_after_thirty_days():
    now = datetime(2026, 12, 29, tzinfo=timezone.utc)
    for days, away in ((0, False), (30, False), (31, True)):
        assert agent_format.is_away((now - timedelta(days=days)).isoformat(), now) is away
    assert agent_format.is_away(None)
