"""The Home page's three cards, and that the API keys are a section of Account with all they had.

    .venv/bin/python -m pytest python/tests/test_home.py -q
"""
import re
from pathlib import Path

import pytest
from test_agents import db, make, stored  # noqa: F401
from test_encrypt import ACCOUNT, HUB, ME, bucket, fs, opened, ran, setup, tab  # noqa: F401
from test_keys_page import STORE, admin, run_page, store, today  # noqa: F401

import account_home
import gateway_admin
import goto_section

CSS = (Path(goto_section.__file__).parent / "static" / "theme.css").read_text(encoding="utf-8")


def cards(at):
    """[(title, its block)], in the order of the page."""
    row = next(b for b in at.main if b.type == "horizontal" or len(getattr(b, "children", {})) == 3
               and all(c.type == "column" for c in b.children.values()))
    return [(re.search("<h2>(.*?)</h2>", next(e for e in column if e.type == "html").proto.body)[1], column)
            for column in row.children.values()]


def links(card):
    return [(p.label, p.proto.page, p.proto.query_string) for p in card.get("page_link")]


@pytest.fixture
def gateway(admin, fs, monkeypatch):  # noqa: F811
    """`fs` is for an app without one: with it here."""
    monkeypatch.setenv("AIUI_GATEWAY_URL", "http://127.0.0.1:9/v1")


@pytest.fixture
def usage(monkeypatch):
    """What the gateway says that somebody used: `.row`, `.err`; `.asked` is of whom."""
    class Usage:
        row, err, asked = None, None, []
    said = Usage()
    said.asked = []
    monkeypatch.setattr(gateway_admin, "person_usage", lambda who, **k: said.asked.append(who) or (said.row, said.err))
    return said


def test_three_cards_in_one_row_of_one_size(gateway, db, tab, usage):  # noqa: F811
    at = opened(HUB)
    setup(at)
    row = cards(at)
    assert [name for name, _ in row] == ["Chat", "Agents", "Account"]
    assert len({column.weight for _, column in row}) == 1               # as wide as each other
    for name, column in row:                                            # and as high as the row
        (card,) = column.children.values()
        card = card if card.proto.id else next(iter(card.children.values()))
        assert card.proto.height_config.use_stretch, name


def test_the_cards_are_there_without_gateway_and_without_agents(db, tab):  # noqa: F811
    at = opened(HUB)
    setup(at)
    row = dict(cards(at))
    assert list(row) == ["Chat", "Agents", "Account"]
    assert [label for label, *_ in links(row["Account"])] == ["Account"]         # there are no API keys then
    assert [m.value for m in row["Agents"].markdown] == ["No agents yet."]
    assert "Create one" in [b.label for b in row["Agents"].button]


def test_the_account_card_says_who_and_how_much_and_leads_to_the_keys(gateway, db, tab, usage):  # noqa: F811
    usage.row = {"daily_token_budget": 200000, "days": [{"day": today(), "total": 12345}]}
    at = opened(HUB)
    setup(at)
    card = dict(cards(at))["Account"]
    assert [t.value for t in card.text] == [f"Signed in as {ME}"]
    assert [c.value for c in card.caption] == [gateway_admin.today_line(usage.row)] and "12,345" in card.caption[0].value
    assert [(label, query) for label, _, query in links(card)] == [("API keys", "section=api-keys"), ("Account", "")]
    assert set(usage.asked) == {ME}
    asked = len(usage.asked)
    ran(at)
    assert len(usage.asked) == asked                                    # not again with each click


def test_a_usage_that_is_not_known_is_said(gateway, db, tab, usage):  # noqa: F811
    usage.err = "the gateway is away"
    at = opened(HUB)
    setup(at)
    assert [c.value for c in dict(cards(at))["Account"].caption] == ["Today's usage could not be read."]
    at.session_state[account_home._KEPT_KEY] = None
    usage.err = None
    assert [c.value for c in dict(cards(ran(at)))["Account"].caption] == ["Nothing used yet."]


def test_three_agents_at_most_and_see_all(db, fs, tab, monkeypatch):  # noqa: F811
    ids = [make(db, name=f"N{n}") for n in range(3)]
    fs.docs["aiui_agents"]["f" * 32] = dict(stored(fs)[ids[0]])
    for n, agent in enumerate([*ids, "f" * 32]):
        stored(fs)[agent]["created_at"] = f"2026-12-0{n + 1}T00:00:00+00:00"
    at = opened(HUB)
    setup(at)
    card = dict(cards(at))["Agents"]
    assert [b.label for b in card.button] == ["N0", "N1", "N2"]
    assert [label for label, *_ in links(card)] == ["See all"]


def test_under_640_px_the_cards_are_one_below_the_other():
    phone = CSS[CSS.index("@media (max-width: 639.98px)"):]
    row = '.st-key-aiui_home > [data-testid="stLayoutWrapper"] > [data-testid="stHorizontalBlock"]'
    assert row + " { flex-direction: column; }" in phone
    assert row + " { flex-wrap: nowrap; }" in CSS[:CSS.index(phone)]


# --- the API keys, on Account ---------------------------------------------------------------------------------

def test_the_old_address_opens_that_section_and_the_account_page_alone_does_not(gateway, db, tab, monkeypatch):  # noqa: F811
    shown = []
    monkeypatch.setattr(goto_section, "show", shown.append)
    at = opened(ACCOUNT)
    setup(at)
    assert not shown
    at.query_params.update({k: v for k, v in account_home.API_KEYS.items()})
    ran(at)
    assert shown == ["account_api_keys"]
    at.query_params["section"] = "other"
    ran(at)
    assert shown == ["account_api_keys"]


def test_nothing_of_the_api_keys_is_lost(admin):  # noqa: F811
    at = run_page()
    assert "API keys" in [s.value for s in at.subheader]
    text = "\n".join(m.value for m in at.markdown)
    for kid, key in STORE["keys"].items():
        assert (kid in text) == (key["end_user"] == ME if "end_user" in key else kid in text)
    assert "| Key id |" in text and "| Day |" in text and "Your chat usage (last 7 days)" in text
    labels = " ".join(str(b.label) for b in at.button)
    assert "Create" in labels and "Revoke" in labels


def test_an_address_is_known_before_the_lock(gateway, db, tab, monkeypatch):  # noqa: F811
    """A tab that is new asks for the key first: Streamlit forgets a page that this run did not name."""
    import streamlit as st
    named, real = [], st.navigation
    monkeypatch.setattr(st, "navigation", lambda pages, **k: named.append([p.url_path for p in pages]) or real(pages, **k))
    at = opened(HUB)
    assert not [h for h in at.get("html") if "<h2>Chat</h2>" in h.proto.body]          # locked
    assert named == [["", "chat", "agents", "account", "keys"]] and not at.sidebar.get("page_link")
