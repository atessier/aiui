"""aiui's field rules are rig-gateway's field rules — checked here, line by line.

`python/gateway_rules.py` decides what a *subject* (the signed-in email) and a
*label* may be, for two reasons: dev mode refuses to sign in as an address the
gateway would reject, and the mock admin API in `test_keys_page.py` refuses the
same way the real one does. Both are only worth anything if the rule in force
is the gateway's.

So this file does not compare the rule against a copy of itself. It reads
`gateway.py` of rig-gateway (in `RIG_GATEWAY_DIR`, see conftest.py), pulls `EMAIL_RE`, `check_subject` and
`check_label` out of its syntax tree, runs *those*, and puts both through the
same table of values — accepting the same things, refusing the same things,
with the same sentences. It runs against the import branch and against the
verbatim copies, whichever `gateway_rules.SOURCE` says, and against the copies
always. If the gateway tightens its rule and this repo has not followed, a test
here fails.

Skipped when there is no rig-gateway source on this machine (the Cloud Run
image): nothing to compare against, and the copies are then all there is.

    .venv/bin/python -m pytest python/tests/test_gateway_rules.py -q
"""
from __future__ import annotations

import ast
import inspect
import os
import re

import pytest

import gateway_rules

GATEWAY_FILE = gateway_rules.gateway_file()
NAMES = ("EMAIL_RE", "check_subject", "check_label")

# What a subject may be. The first one is the identity dev mode uses by default;
# the second is the one it used to hard-code and the gateway never accepted.
SUBJECT_PROBES = [
    "dev@example.invalid",           # ok — the default dev identity
    "dev@localhost",                 # refused — no dotted domain
    "",                              # refused
    None,                            # refused
    123,                             # refused (str(123) is not an address)
    "  me@example.invalid  ",        # ok, stripped
    "me@example.invalid\n",          # ok, stripped
    "a@b",                           # refused — TLD shorter than two
    "a@b.c",                         # refused
    "a@b.cd",                        # ok
    "two.at@e.invalid",              # ok — a dot in the local part is fine
    "a..b@e.invalid",                # ok — the rule is a shape, not an address book
    "CAPS@Example.INVALID",          # ok
    "ünïcode@example.invalid",       # ok
    "a b@example.invalid",           # refused — space
    "@example.invalid",              # refused — no local part
    "me@",                           # refused
    "x" * 196 + "@e.invalid",        # ok — exactly 200 characters
    "x" * 201 + "@e.invalid",        # refused — one over
]

LABEL_PROBES = [
    "",                              # ok — a label is optional
    None,                            # ok
    "laptop",                        # ok
    "  padded  ",                    # ok, stripped
    "x" * 120,                       # ok — the limit
    "x" * 121,                       # refused — one over
    "tab\there",                     # refused — a control character
    "line\nbreak",                   # refused
    "ünïcode label",                 # ok
]


def gateway_rule():
    """`EMAIL_RE`, `check_subject`, `check_label` exactly as the gateway's source
    defines them — read out of the file's syntax tree and run, so neither the
    import branch nor a hand copy can vouch for itself."""
    if not os.path.isfile(GATEWAY_FILE):
        pytest.skip(f"no rig-gateway source at {GATEWAY_FILE}")
    with open(GATEWAY_FILE, encoding="utf-8") as fh:
        tree = ast.parse(fh.read(), filename=GATEWAY_FILE)
    keep = [node for node in tree.body
            if (isinstance(node, ast.Assign)
                and any(getattr(t, "id", "") == "EMAIL_RE" for t in node.targets))
            or (isinstance(node, ast.FunctionDef) and node.name in NAMES)]
    assert sorted(getattr(n, "name", "EMAIL_RE") for n in keep) == sorted(NAMES), \
        f"the gateway's rule is not where this test expects it in {GATEWAY_FILE}"
    namespace = {"re": re}
    exec(compile(ast.Module(body=keep, type_ignores=[]), GATEWAY_FILE, "exec"), namespace)
    return namespace


def outcome(fn, value):
    """(“ok”, what it normalised to) or (“refused”, the sentence it said)."""
    try:
        return "ok", fn(value)
    except ValueError as e:
        return "refused", str(e)


# --- the rule in force, against the gateway's source --------------------------

@pytest.mark.parametrize("value", SUBJECT_PROBES)
def test_the_subject_rule_is_the_gateways(value):
    gw, in_force = gateway_rule(), gateway_rules.check_subject
    assert outcome(in_force, value) == outcome(gw["check_subject"], value), value


@pytest.mark.parametrize("value", LABEL_PROBES)
def test_the_label_rule_is_the_gateways(value):
    gw, in_force = gateway_rule(), gateway_rules.check_label
    assert outcome(in_force, value) == outcome(gw["check_label"], value), value


# --- the verbatim copies, against the gateway's source ------------------------
# Whether or not this machine has the gateway (SOURCE == "import" binds to it),
# the copies are what a deployment without one falls back to — so they are
# compared too, and word for word.

@pytest.mark.parametrize("value", SUBJECT_PROBES)
def test_the_verbatim_copies_of_check_subject_agree(value):
    gw = gateway_rule()
    assert outcome(gateway_rules.copied_check_subject, value) == \
        outcome(gw["check_subject"], value), value


@pytest.mark.parametrize("value", LABEL_PROBES)
def test_the_verbatim_copies_of_check_label_agree(value):
    gw = gateway_rule()
    assert outcome(gateway_rules.copied_check_label, value) == \
        outcome(gw["check_label"], value), value


def test_the_copies_are_the_gateways_code_word_for_word():
    """Not merely equivalent behaviour: the same lines, docstring included, so
    a reader can see at a glance that nothing was re-worded here."""
    gw = gateway_rule()
    for name in ("check_subject", "check_label"):
        # Only the name differs: the copies carry a `copied_` prefix so that a
        # reader of gateway_rules can see they are not the rule in force here.
        copied = inspect.getsource(getattr(gateway_rules, "copied_" + name)).strip()
        copied = copied.replace(f"def copied_{name}(", f"def {name}(", 1)
        assert copied == inspect.getsource(gw[name]).strip(), name
    assert gateway_rules.EMAIL_RE.pattern == gw["EMAIL_RE"].pattern


def test_which_rule_is_in_force_and_why():
    """`SOURCE` says whether this machine's gateway was read or the copies used;
    either way the function in force is the one that was meant to be."""
    assert gateway_rules.SOURCE in ("import", "copy")
    if gateway_rules.SOURCE == "import":
        assert gateway_rules._gw is not None
        assert gateway_rules.check_subject is gateway_rules._gw.check_subject
        assert gateway_rules.check_label is gateway_rules._gw.check_label
    else:
        assert not os.path.isfile(gateway_rules.gateway_file()) or gateway_rules._gw is None
        assert gateway_rules.check_subject is gateway_rules.copied_check_subject
        assert gateway_rules.check_label is gateway_rules.copied_check_label


def test_a_broken_gateway_on_the_path_falls_back_to_the_copies(tmp_path, monkeypatch):
    """A `gateway.py` that is there but will not load (no such rule in it, or a
    syntax error) must not take dev mode's checks with it."""
    (tmp_path / "gateway.py").write_text("def not_a_rule():\n    return 1\n", encoding="utf-8")
    assert gateway_rules.load_gateway(str(tmp_path / "gateway.py")) is None
    monkeypatch.setenv(gateway_rules.ENV_GATEWAY_DIR, str(tmp_path))
    assert gateway_rules.gateway_dir() == str(tmp_path)
    # and the module still refuses what the real gateway refuses:
    assert gateway_rules.refuses("dev@localhost") == \
        outcome(gateway_rule()["check_subject"], "dev@localhost")[1]