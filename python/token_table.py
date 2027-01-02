"""How much text a token is, for each model and kind of file: one table for everybody.

A ratio belongs to a model's tokenizer, not to a person, so nothing here names a user or
says how much anybody sent. Firestore, one document a model:

    token_ratios/<the model's id, quoted>   {model, ratios: {kind: bytes a token}}

A kind is one of the extensions that the chat accepts, or "typed". Digits are not in the
ratio: budget.Rates counts them apart. SEED is what Strata's /tokenize said on synthetic
text (results.md, 2026-12-29); what the engines count later moves the table's own value.
Without Firestore the table lasts as long as the process.
"""
from __future__ import annotations

from urllib.parse import quote

import streamlit as st

import attachments
import rig_gateway
import session_cache

COLLECTION = "token_ratios"
TYPED = "typed"                 # budget's "": Firestore has no empty field name
CACHE_S = 300                   # how long another process's change may take to be seen
WEIGHT = 0.25                   # of one new count against what is known

PROSE, PYTHON, NUMBERED_LINES, NUMBERS = 6.05, 3.93, 3.92, 1.0
SEED = {**dict.fromkeys(("", "txt", "md", "docx", "pdf"), PROSE), "py": PYTHON,
        "log": NUMBERED_LINES, **dict.fromkeys(("csv", "tsv"), NUMBERS)}
SEEDED = "qwen4"                # the tokenizer that was measured; no other model has a seed


def _seed(model) -> dict:
    entry = rig_gateway._catalog_entry(model) or {}
    said = " ".join(str(v or "") for v in (model, *map(entry.get, ("live_id", "family", "label"))))
    return SEED if SEEDED in said.lower() else {}


@st.cache_resource(show_spinner=False)
def _in_process() -> dict:
    return {}


@st.cache_data(ttl=CACHE_S, show_spinner=False)
def _stored(cfg, model) -> dict:
    return (_document(cfg, model).get().to_dict() or {}).get("ratios") or {}


def _document(cfg, model):
    client, err = session_cache.fs_client(cfg)
    if client is None:
        raise RuntimeError(err or "Firestore is unavailable")
    return client.collection(COLLECTION).document(quote(str(model), safe=""))


def ratios(cfg, model) -> dict:
    """{kind: bytes a token}, for budget.Rates. Never raises."""
    try:
        found = _stored(cfg, model)
    except Exception:
        found = _in_process().get(model, {})
    return {**_seed(model), **{"" if k == TYPED else k: v for k, v in found.items()}}


def learn(cfg, model, sample) -> None:
    """Move the table towards one engine's count, `sample` as budget.Rates.sample() gives
    it. Never raises: the answer matters more."""
    kind, seen = sample or (None, None)
    if kind != "" and kind not in attachments.DOC_EXTS:
        return
    old = ratios(cfg, model).get(kind)
    new = round(old + WEIGHT * (seen - old) if old else seen, 3)
    if old and abs(new / old - 1) < 0.01:
        return
    changed = {kind or TYPED: new}
    try:
        _document(cfg, model).set({"model": str(model), "ratios": changed}, merge=True)
        _stored.clear()
    except Exception:
        _in_process().setdefault(model, {}).update(changed)
