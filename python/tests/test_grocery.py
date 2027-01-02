"""The grocery planner: what is entered, the arithmetic of a week, the run on the rig, its card and its line on Home.

The dataset's answers are made up in the fields that PHASE1.md of the grocery MCP lists (grocery_fixtures/); no port is reached.

    .venv/bin/python -m pytest python/tests/test_grocery.py -q
"""
import base64
import io
import itertools
import json
import random
import re
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest
import streamlit as st
from test_agents import KEYS, db, stored  # noqa: F401
from test_agents_home import home
from test_encrypt import HUB, ME, MINE, OTHER, bucket, click, fs, opened, ran, setup, tab  # noqa: F401
from test_runner import A, NOW, World
from test_runner import KEYS as RIG_KEYS

import agent_format
import agents_browser
import agents_store
import grocery
import grocery_model
import mcp_tools
import runner.grocery as weekly
from runner.model import Gateway, NoModel
from runner.search import Failed

PY = Path(__file__).resolve().parent.parent
AGENTS = str(PY / "agents" / "app_agents.py")
SAVED = Path(__file__).parent / "grocery_fixtures"
ANSWERS, MODEL = (json.loads((SAVED / f"{n}.json").read_text()) for n in ("answers", "model"))
TODAY = date(2026, 12, 31)
FAMILY = [{"age": 38, "allergies": "Peanuts", "dislikes": ""}, {"age": 40}, {"age": 6}, {"age": 10, "dislikes": "SECRETWORD olives"}]
STORES = {"superc": {"how": "in_store"}, "maxi": {"how": "in_store"}, "voila": {"how": "delivery", "fee": "5", "minimum": "30"}}
BRIEF = {"people": FAMILY, "budget": "220", "postal": "h2x", "stores": STORES}
ITEMS = [{"id": "0000000a", "name": "2% milk", "qty": 1, "size": "4 L"}, {"id": "0000000b", "name": "chicken breast", "qty": 1, "size": "1 kg"},
         {"id": "0000000c", "name": "coffee", "qty": 1, "size": "900 g"}]


def brief(**more):
    return grocery.checked({**BRIEF, "items": ITEMS, **more})


def names(b):
    return [i["name"] for i in b["items"]]


# --- 1. what is entered, and that it is encrypted ---------------------------------------------------

def make(db, user=ME, name="A FANCYNAME", **more):  # noqa: F811
    return agents_store.create(db, user, KEYS, {**BRIEF, **more}, name, agent_format.GROCERY,
                               {**grocery.SCHEDULE, "tz": "America/Toronto"})


def test_the_brief_as_it_is_stored(db, fs):  # noqa: F811
    agent = make(db)
    (got,) = agents_store.list_agents(db, ME, KEYS)
    b = got["brief"]
    assert b["postal"] == "H2X" and b["budget"] == 220.0 and b["stop_cost"] == 10.0 and b["max_stores"] is None
    assert b["stores"] == {"superc": {"how": "in_store", "fee": None, "minimum": None}, "maxi": {"how": "in_store", "fee": None, "minimum": None},
                           "voila": {"how": "delivery", "fee": 5.0, "minimum": 30.0}}
    assert [p["age"] for p in b["people"]] == [38, 40, 6, 10] and b["people"][0]["allergies"] == "Peanuts" and b["items"] == []
    assert got["kind"] == "grocery_planner" and got["schedule"] == {"every": "week", "day": 3, "at": "09:00", "tz": "America/Toronto"}
    in_clear = repr(stored(fs))
    for word in ("H2X", "Peanuts", "SECRETWORD", "FANCYNAME", "superc", "220.0", ME):       # "220" alone is now and then in a random id
        assert word not in in_clear, word
    assert KEYS.open_brief(MINE, agent, stored(fs)[agent]["brief"]) == b
    assert datetime.fromisoformat(stored(fs)[agent]["next_run_at"]).astimezone(grocery_zone()).strftime("%a %H:%M") == "Thu 09:00"


def grocery_zone():
    from zoneinfo import ZoneInfo
    return ZoneInfo("America/Toronto")


@pytest.mark.parametrize("wrong, why", [
    ({"people": []}, "1 to 12 people"), ({"people": [{"age": 121}]}, "An age"), ({"people": [{"age": None}]}, "An age"),
    ({"budget": ""}, "Give a weekly budget"), ({"budget": "1,200"}, "plain amount"), ({"budget": float("nan")}, "between"),
    ({"postal": "12345"}, "postal code"), ({"postal": "H2X1"}, "postal code"), ({"stores": {}}, "at least one store"),
    ({"stores": {"voila": {"how": "delivery", "minimum": "30"}}}, "delivery fee of Voilà"),
    ({"stores": {"voila": {"how": "delivery", "fee": "5", "minimum": ""}}}, "minimum order of Voilà"), ({"stores": {"maxi": {"how": "drone"}}}, "how you use"),
    ({"stop_cost": "-1"}, "plain amount"), ({"max_stores": 4}, "most stores"),
    ({"items": [{"name": "milk", "qty": 1, "size": "a jug"}]}, "size of milk"), ({"items": [{"name": "milk", "qty": 0}]}, "quantity of milk"),
    ({"items": [{"name": "x", "qty": 1}] * 61}, "60 items")])
def test_the_server_checks_what_is_entered(db, fs, wrong, why):  # noqa: F811
    with pytest.raises(agents_store.Refused, match=why):
        make(db, **wrong)
    assert not stored(fs)


def test_it_counts_among_the_three_agents_and_is_its_owners_only(db):  # noqa: F811
    ids = [make(db) for _ in range(3)]
    with pytest.raises(agents_store.Refused, match="already have 3"):
        make(db)
    with pytest.raises(agents_store.NotFound):
        agents_store.change_brief(db, OTHER, KEYS, ids[0], lambda b: b)


# --- 2. the staples list ---------------------------------------------------------------------------------

class Model:
    """A model server's client that gives saved answers, and remembers what it was asked."""

    def __init__(self, *answers):
        self.answers, self.asked = list(answers), []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

    def create(self, **asked):
        self.asked.append(asked)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=answer if isinstance(answer, str) else json.dumps(answer)))])


@pytest.fixture
def model(monkeypatch):
    m = Model(MODEL["list"])
    monkeypatch.setattr(grocery_model, "pick", lambda cfg, sees=False: (m, "a-model"))
    return m


def test_the_list_for_two_adults_and_two_children(model):
    b = brief(items=[])
    items, out = grocery_model.propose({}, b)
    assert [(i["name"], i["qty"], i["size"]) for i in items] == [
        ("2% milk", 2, "4 L"), ("large eggs", 2, "12 un"), ("bread", 3, "675 g"), ("chicken breast", 1, "1.5 kg"),
        ("bananas", 1, ""), ("carrots", 1, "2 lb")]          # no size that says nothing, no quantity of 0
    assert out == ["peanut butter"]                          # whatever the model says of the allergy
    said = json.loads(model.asked[0]["messages"][1]["content"])
    # a week of the guide: vegetables and fruit 8.5 + 8.5 + 5 + 6 = 28 a day
    assert said["servings_a_week"] == {"vegetables and fruit": 196, "grain products": 168, "milk and alternatives": 66, "meat and alternatives": 52}
    assert [p["age"] for p in said["people"]] == [38, 40, 6, 10] and said["budget"] == 220
    assert "H2X" not in str(model.asked)


def test_nobody_under_two_is_counted_by_the_guide():
    assert grocery.servings([{"age": 1}]) == dict.fromkeys(grocery.servings([]), 0)


@pytest.mark.parametrize("allergy, name, hit", [
    ("peanuts", "peanut butter", True), ("Milk", "cheddar", True), ("lait", "Yogourt nature", True), ("gluten", "bread", True),
    ("gluten", "gluten-free bread", False), ("milk", "lactose-free milk", True), ("œufs", "large eggs", True), ("eggs", "eggplant", False),
    ("fish", "salmon fillets", True), ("kiwi", "kiwis", True), ("", "peanut butter", False), ("nuts", "carrots", False)])
def test_allergies_are_looked_for_in_the_names(allergy, name, hit):
    assert bool(grocery.allergen([{"allergies": allergy}], name)) is hit


def test_what_the_owner_did_to_the_list_is_kept():
    b = grocery.proposed(brief(items=[]), [{"name": n, "qty": 1, "size": ""} for n in ("milk", "eggs", "bread", "rice")])
    assert {i["by"] for i in b["items"]} == {"model"}
    rows = [{**i} for i in b["items"] if i["name"] != "rice"]
    rows[0]["qty"] = 3                                                      # changed
    b = grocery.edited(b, [*rows, {"id": None, "name": "olives", "qty": 2, "size": "375 mL"}])      # added; rice removed
    assert [(i["name"], i["qty"], i["by"]) for i in b["items"]] == [
        ("milk", 3, "owner"), ("eggs", 1, "model"), ("bread", 1, "model"), ("olives", 2, "owner")]
    assert b["gone"] == ["rice"]
    b = grocery.proposed(b, [{"name": n, "qty": 9, "size": ""} for n in ("Milk", "Rice", "tofu", "OLIVES")])
    assert [(i["name"], i["qty"], i["by"]) for i in b["items"]] == [("milk", 3, "owner"), ("olives", 2, "owner"), ("tofu", 9, "model")]
    assert grocery.edited(b, [{"id": None, "name": "rice", "qty": 1, "size": ""}])["gone"] == ["milk", "olives", "tofu"]    # rice is back


def test_a_change_of_the_list_beside_another_loses_neither(db, fs):  # noqa: F811
    agent, turns = make(db, items=ITEMS), []

    def add(b):
        if not turns:
            turns.append(1)
            agents_store.change_brief(db, ME, KEYS, agent, lambda b: grocery.edited(b, [*b["items"], {"name": "first", "qty": 1}]))
        return grocery.edited(b, [*b["items"], {"name": "second", "qty": 1}])
    agents_store.change_brief(db, ME, KEYS, agent, add)
    assert names(agents_store.list_agents(db, ME, KEYS)[0]["brief"])[-2:] == ["first", "second"]


# --- the amounts and the prices -------------------------------------------------------------------------------

@pytest.mark.parametrize("size, much", [("4 L", (4, "L")), ("454 g", (.454, "kg")), ("12x100 g", (1.2, "kg")), ("825-875 g", (.825, "kg")),
                                        ("2 lb", (.90718474, "kg")), ("12 un", (12, "un")), ("1,5 L", (1.5, "L")), ("a bunch", None), ("0 g", None), ("", None)])
def test_an_amount(size, much):
    got = grocery.amount(size)
    assert got == (much and (pytest.approx(much[0]), much[1]))


def priced(rows, wanted, **more):
    return grocery.offer({"best": None, "matches": rows, **more}, {"name": "x", "qty": 1, "size": "", **wanted}, TODAY)


def row(price, size=None, unit=None, kind="regular", age=1, **more):
    return {"product": "x", "price": price, "size": size, "unit": unit, "kind": kind, "age_days": age, "source": "receipt", "seen_at": "2026-12-22", **more}


def test_what_an_item_costs():
    def cost(rows, **wanted):
        return priced(rows, wanted).get("cost")
    assert cost([row(7.99, "4", "L")], size="4 L", qty=2) == 1598
    assert cost([row(4.5, "2", "L")], size="4 L", qty=2) == 1800                # 8 L are four of 2 L
    assert cost([row(5, "450", "g")], size="454 g") == 500                      # near enough
    assert cost([row(4.4092, None, "lb")], size="1 kg") == 972                  # $4.4092 a lb is $9.72 a kg
    assert cost([row(3, "1", "L", min_qty=3)], size="1 L") == 900               # "3 for $9"
    assert cost([row(5, "4", "L", "flyer", 0), row(1, "4", "L")], size="4 L") == 500      # a flyer of today goes first
    assert cost([row(9, "2", "L", "flyer", 0), row(10, "4", "L", "flyer", 0)], size="4 L") == 1000        # the cheapest for all of it
    assert cost([row(2, "1", "L", age=1), row(6, "4", "L", age=30)], size="4 L") == 600   # the size that is asked, before a later one
    assert cost([row(6, "4", "L", age=30), row(7, "4", "L", age=2)], size="4 L") == 700   # of one size the latest
    assert cost([row(3, "6", "un")], qty=2) == 600                              # no size asked: any pack


def test_a_price_that_does_not_say_enough_is_none():
    for rows, wanted in (([row(1)], {"size": "4 L"}), ([row(1, "4", "un")], {"size": "4 L"}), ([row(1, None, "lb")], {}), ([row(None, "4", "L")], {"size": "4 L"})):
        assert priced(rows, wanted) == {"why": "its size is not one to compare"}
    assert priced([], {}) == {"why": "no price"}
    assert priced([], {}, similar=[{"product": "Lait 1%"}]) == {"why": "only something similar: Lait 1%"}
    assert "in the flyer" in priced([], {}, in_flyer_without_price=["Lait"])["why"]
    assert grocery.offer(None, ITEMS[0], TODAY) == {"why": "no price"}


@pytest.mark.parametrize("more, said", [
    ({"kind": "flyer"}, "flyer this week"), ({}, "regular, receipt Dec 22"), ({"source": "photo"}, "regular, photo Dec 22"),
    ({"source": "by_hand"}, "regular, typed in Dec 22"), ({"source": "browser"}, "regular, store's site Dec 22"),
    ({"seen_at": "2025-12-22"}, "regular, receipt Dec 22, 2025"), ({"seen_at": None}, "regular, of an unknown day")])
def test_the_source_and_age_of_a_price(more, said):
    assert grocery.aged({**row(1), **more}, TODAY) == said


# --- 4. the stores, against answers worked out by hand --------------------------------------------------------------

def costs(*rows, stores=("superc", "maxi", "voila")):
    """{item: {store: cents}} out of dollars; None: no price there."""
    return {f"i{n}": {s: int(p * 100) for s, p in zip(stores, r) if p is not None} for n, r in enumerate(rows)}


def said(ways):
    return [("+".join(w["stores"]), w["total"] / 100, len(w["missing"])) for w in ways]


BY_HAND = costs((8, 7, 9), (10, 24, 15), (20, 9, 18))


def test_the_list_at_each_store_alone_with_the_fee_and_the_minimum():
    b = brief()
    got = {s: grocery.alone(b, BY_HAND, s) for s in STORES}
    assert {s: (w["goods"], w["fees"], w["stops"], w["total"], w["short"]) for s, w in got.items()} == {
        "superc": (3800, 0, 0, 3800, 0), "maxi": (4000, 0, 0, 4000, 0), "voila": (4200, 500, 0, 4700, 0)}
    high = brief(stores={**STORES, "voila": {"how": "delivery", "fee": "5", "minimum": "50"}})
    assert grocery.alone(high, BY_HAND, "voila")["short"] == 800                # 42 of the 50 that an order must have
    assert all("voila" not in w["stores"] for w in grocery.mixes(high, BY_HAND))


def test_the_best_mix_of_one_and_two_stores_by_hand():
    """Super C + Maxi: 7 + 10 + 9 = 26, and 10 for the second stop: 36. Super C alone 38. With Voilà's minimum of 30 a second
    store costs more: Super C 8 + Voilà 15 + 18 + 5 = 46, Maxi 7 + Voilà 33 + 5 = 45. At all three nothing is left for Super C."""
    ways = grocery.mixes(brief(), BY_HAND)
    assert said(ways) == [("superc+maxi", 36, 0), ("superc", 38, 0)]
    assert ways[0]["buy"] == {"i0": "maxi", "i1": "superc", "i2": "maxi"} and ways[0]["stops"] == 1000
    assert said(grocery.mixes(brief(), BY_HAND, ["maxi", "voila"])) == [("maxi", 40, 0), ("maxi+voila", 45, 0)]
    assert said(grocery.mixes(brief(), BY_HAND, ["superc", "voila"])) == [("superc", 38, 0), ("superc+voila", 46, 0)]


THREE = costs((5, 9, 9), (9, 4, 9), (9, 9, 3))
CHEAP = {"stop_cost": "2", "stores": {**STORES, "voila": {"how": "delivery", "fee": "3", "minimum": "0"}}}


def test_the_best_mix_of_three_stores_by_hand():
    """5 + 4 + 3 = 12, one more stop 2, delivery 3: 17. Two: Maxi + Voilà 9 + 4 + 3 + 3 = 19. One: Maxi 22."""
    assert said(grocery.mixes(brief(**CHEAP), THREE)) == [("superc+maxi+voila", 17, 0), ("maxi+voila", 19, 0), ("maxi", 22, 0)]


@pytest.mark.parametrize("cap, best", [(1, ["maxi"]), (2, ["maxi+voila", "maxi"]), (3, ["superc+maxi+voila", "maxi+voila", "maxi"])])
def test_the_cap_of_stores(cap, best):
    assert [w[0] for w in said(grocery.mixes(brief(**CHEAP, max_stores=cap), THREE))] == best


def test_the_cost_of_a_stop_decides_and_a_delivery_is_no_stop():
    def total(stop, stores):
        return next(w["total"] for w in grocery.mixes(brief(**{**CHEAP, "stop_cost": stop}), THREE, stores) if len(w["stores"]) == len(stores))
    assert total("0", ["superc", "maxi"]) == 1800 and total("10", ["superc", "maxi"]) == 2800
    assert total("0", ["maxi", "voila"]) == total("10", ["maxi", "voila"]) == 1900
    assert total("10", ["superc", "maxi", "voila"]) == 2500                     # one more stop, not two
    assert said(grocery.mixes(brief(stop_cost="11"), BY_HAND))[0] == ("superc+maxi", 37, 0)
    assert said(grocery.mixes(brief(stop_cost="13"), BY_HAND))[0] == ("superc", 38, 0)


def test_what_has_no_price_is_incomplete_and_not_cheaper():
    some = costs((8, 7, None), (10, None, None), (20, 9, None))
    b = brief()
    assert (grocery.alone(b, some, "maxi")["total"], grocery.alone(b, some, "maxi")["missing"]) == (1600, ["i1"])
    ways = grocery.mixes(b, some)
    assert said(ways) == [("superc+maxi", 36, 0), ("superc", 38, 0)]            # and not Maxi at 16
    assert said(grocery.mixes(b, costs((1, 2, None), (None, None, None)))) == [("superc", 1, 1)]


def test_the_minimum_of_a_delivery_is_reached_at_the_least_cost():
    """Against every way there is to share out the items, with something at each store."""
    rng = random.Random(7)
    for _ in range(150):
        n = rng.randint(2, 6)
        some = {f"i{k}": {s: rng.randint(100, 2000) for s in ("superc", "maxi", "voila") if rng.random() < .9} for k in range(n)}
        least = rng.randint(0, 4000)
        b = brief(stores={**STORES, "voila": {"how": "delivery", "fee": "5", "minimum": f"{least / 100:.2f}"}})
        for size in (1, 2, 3):
            want = []
            for stores in itertools.combinations(("superc", "maxi", "voila"), size):
                have = [i for i in some if set(some[i]) & set(stores)]
                for way in itertools.product(*([s for s in stores if s in some[i]] for i in have)):
                    if set(way) == set(stores) and ("voila" not in stores or sum(some[i]["voila"] for i, s in zip(have, way) if s == "voila") >= least):
                        want.append((n - len(have), sum(some[i][s] for i, s in zip(have, way))
                                     + 500 * ("voila" in stores) + 1000 * max(0, len({"superc", "maxi"} & set(stores)) - 1)))
            got = [(len(w["missing"]), w["total"]) for w in grocery.mixes(b, some) if len(w["stores"]) == size]
            assert got == ([min(want)] if want else []), (some, least, size)


def test_two_deliveries_each_with_a_minimum():
    b = brief(stores={"superc": {"how": "no"}, "maxi": {"how": "delivery", "fee": "4", "minimum": "6"}, "voila": {"how": "delivery", "fee": "5", "minimum": "20"}})
    ways = grocery.mixes(b, costs((None, 6, 9), (None, 7, 8), (None, 5, 12)))
    # Maxi alone 18 + 4. At both: Voilà needs 9 + 12 with 7 at Maxi (28), or 8 + 12 with 6 there (26), and 9 of fees.
    assert said(ways) == [("maxi", 22, 0), ("maxi+voila", 35, 0)] and ways[1]["buy"] == {"i0": "maxi", "i1": "voila", "i2": "voila"}


def test_the_longest_list_is_worked_out_in_seconds():
    rng, start = random.Random(1), time.monotonic()
    many = {f"i{n}": {s: rng.randint(100, 900) for s in STORES} for n in range(60)}
    both = {s: {"how": "delivery", "fee": "5", "minimum": "150"} for s in STORES}
    assert len(grocery.mixes(brief(stores=both), many)) == 2            # 60 items do not reach 3 x 150
    assert time.monotonic() - start < 30


# --- 4 and 5. the run on the rig ----------------------------------------------------------------------------------------

class Rig(World):
    def __init__(self, folder):
        super().__init__(folder)
        self.now, self.down, self.calls = datetime(2026, 12, 31, 14, 0, tzinfo=timezone.utc), set(), []
        self.owner(unlocked=self.now)

    def planner(self, **more):
        self.fs.seed("aiui_agents", A, owner=MINE, status="active", kind="grocery_planner", created_at=NOW.isoformat(),
                     brief=RIG_KEYS.seal_brief(MINE, A, brief(**more)), account=RIG_KEYS.seal_account(MINE, A, ME),
                     schedule=RIG_KEYS.seal_schedule(MINE, A, {**grocery.SCHEDULE, "tz": "America/Toronto"}), next_run_at=self.now.isoformat())
        return self

    def ask(self, url, server, tool, args, timeout):
        assert server == "grocery" and tool in ("price", "deals")          # it reads and never writes
        self.calls.append((tool, args))
        if args.get("query") in self.down or "all" in self.down:
            raise Failed("timeout")
        if tool == "deals":
            its = ANSWERS["deals"].get(args["store"])
            return [{"day": "2026-12-31", "count": len(its or []), "stores": {args["store"]: its} if its else {}}]
        known = ANSWERS["price"].get(args["query"], {})
        return [{"query": args["query"], "today": "2026-12-31", "stores": {s: known.get(s, {"best": None, "matches": []}) for s in args["stores"]}}]

    def agent_doc(self):
        return self.fs.docs["aiui_agents"][A]

    def headline(self):
        from nacl.public import SealedBox
        got = json.loads(SealedBox(self.private[MINE]).decrypt(self.agent_doc()["headline"]["sealed"]))
        assert (got["kind"], got["owner"], got["agent"], got["id"]) == ("headline", MINE, A, A)
        return got["content"]


class Swapper:
    """The gateway, with a model that answers this."""
    stop_at = 0

    def __init__(self, answer):
        self.answer, self.asked = answer, []

    def choose(self):
        if isinstance(self.answer, NoModel):
            raise self.answer
        return "main/a-model"

    def may_ask(self, address):
        assert address == ME

    def ask(self, model, address, system, asked):
        self.asked.append(json.loads(asked))
        return "<think>[1]</think>" + json.dumps(self.answer)


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path / "cache")


def test_a_run_prices_the_list_and_seals_the_week(rig):
    rig.planner()
    assert rig.run() == {"agents": 1, "ran": 1, "skipped": 0, "failed": 0}
    assert rig.calls == [("price", {"query": q, "stores": ["superc", "maxi", "voila"]}) for q in ("2% milk", "chicken breast", "coffee")]
    (week,) = rig.opened("results")
    assert [(m["stores"], m["goods"], m["fees"], m["stops"], m["total"], m["over"], m["missing"]) for m in week["mixes"]] == [
        (["superc", "maxi"], 26.0, 0.0, 10.0, 36.0, -184.0, []), (["superc"], 38.0, 0.0, 0.0, 38.0, -182.0, [])]
    assert [(s["store"], s["total"], len(s["missing"]), s["short"]) for s in week["stores"]] == [
        ("superc", 38.0, 0, 0.0), ("maxi", 40.0, 0, 0.0), ("voila", 29.0, 1, 6.0)]
    cells = {i["name"]: {s: c.get("said") or c["why"] for s, c in i["cells"].items()} for i in week["items"]}
    assert cells["2% milk"] == {"superc": "flyer this week", "maxi": "regular, receipt Dec 22", "voila": "regular, typed in Dec 22"}
    assert cells["coffee"]["voila"] == "only something similar: Café en capsules"
    assert rig.headline() == {"stores": ["Super C", "Maxi"], "total": 36.0, "budget": 220.0, "missing": 0}
    assert week["swaps"] == [] and rig.report()["model_calls"] == 0             # within the budget nobody is asked
    doc = rig.agent_doc()
    assert doc["last_run_kept"] == 1 and doc["run_id"] is None
    assert datetime.fromisoformat(doc["next_run_at"]) == rig.now + timedelta(days=7)        # Thursday 9:00 again
    in_clear = repr(rig.fs.docs)
    assert "Super C" not in in_clear and "milk" not in in_clear and "H2X" not in in_clear and "36.0" not in in_clear


def test_nothing_of_the_list_is_in_the_log(rig, capfd):
    rig.planner(budget="30").gateway = Swapper([])
    rig.run()
    out = capfd.readouterr().out
    assert "source=grocery" in out and "[left out]" not in out
    for word in ("milk", "coffee", "Super", "superc", "Peanut", ME):
        assert word not in out


SWAP = [{"item": "0000000b", "deal": 0, "quantity": 1, "name": "chicken thighs", "why": "on sale"},
        {"item": "0000000c", "deal": 2, "quantity": 1, "name": "black tea", "why": "cheaper"},
        {"item": "0000000a", "deal": 1, "quantity": 1, "name": "peanut butter", "why": "somebody is allergic"},
        {"item": "nobody", "deal": 0, "name": "x"}, {"item": "0000000a", "deal": 99, "name": "x"}, "junk"]


def test_over_the_budget_swaps_are_proposed_and_change_nothing(rig):
    rig.planner(budget="25").gateway = Swapper(SWAP)
    before = rig.agent_doc()["brief"]
    rig.run()
    (week,) = rig.opened("results")
    assert week["mixes"][0]["over"] == 11.0
    # thighs 4 instead of 10 saves 6; tea 3 instead of 9 saves 6; with both 7 + 4 + 3 and the stop of 10: 24
    assert [(s["from"], s["name"], s["store"], s["cost"], s["saves"], s["said"]) for s in week["swaps"]] == [
        ("chicken breast", "chicken thighs", "superc", 4.0, 6.0, "flyer this week"), ("coffee", "black tea", "maxi", 3.0, 6.0, "flyer this week")]
    assert week["with_swaps"] == 24.0
    assert (week["swaps"][0]["qty"], week["swaps"][0]["size"], week["swaps"][1]["size"]) == (1, "1 kg", "72 un")
    after = RIG_KEYS.open_brief(MINE, A, rig.agent_doc()["brief"])
    assert after == RIG_KEYS.open_brief(MINE, A, before) and names(after) == ["2% milk", "chicken breast", "coffee"]
    asked, = rig.gateway.asked
    assert asked["over"] == 11.0 and len(asked["deals"]) == 3 and asked["deals"][0]["name"] == "Chicken thighs"         # the one without a price is not there
    assert "H2X" not in json.dumps(asked) and rig.report()["model"] == "main/a-model"


def test_at_most_five_swaps_the_best_first_and_none_that_costs_more():
    b = brief(items=[{"id": f"{n:08x}", "name": f"item {n}", "qty": 1, "size": ""} for n in range(8)], stores={"superc": {"how": "in_store"}})
    its = {i["id"]: {"superc": 1000} for i in b["items"]}
    deals = {n: ("superc", row(n + 5, "1", "un", "flyer")) for n in range(8)}
    asked = [{"item": f"{n:08x}", "deal": n, "qty": 1, "name": f"other {n}"} for n in range(8)]
    some, after = grocery.swaps(b, its, grocery.mixes(b, its)[0], asked, deals, TODAY)
    assert [s["saves"] for s in some] == [500, 400, 300, 200, 100] and after == 8000 - 1500


@pytest.mark.parametrize("answer, note", [(NoModel("none running"), "No swaps were proposed: none running."),
                                          ("nonsense", "could not be used"), ([], "that save anything")])
def test_without_a_usable_answer_the_week_is_there_all_the_same(rig, answer, note):
    rig.planner(budget="25").gateway = Swapper(answer)
    rig.run()
    assert rig.opened("results")[0]["swaps"] == [] and note in " ".join(rig.report()["notes"])


def test_the_gateway_is_asked_as_for_the_other_kind(monkeypatch):
    seen = []
    monkeypatch.setattr(Gateway, "_say", lambda self, *a: seen.append(a) or "x")
    assert Gateway(SimpleNamespace()).ask("m", ME, "s", "q") == "x" and seen == [("m", ME, "s", "q")]


def test_an_empty_list_and_a_dataset_that_is_down(rig):
    rig.planner(items=[])
    assert rig.run()["skipped"] == 1 and not rig.calls and "the list is empty" in rig.report()["notes"][0]
    assert not rig.docs("results") and "headline" not in rig.agent_doc()
    rig.now += timedelta(hours=1)
    rig.planner().down = {"all"}
    rig.run()
    assert not rig.docs("results") and rig.opened("runs")[0]["sources"][0]["error"] == "timeout"


def test_one_item_that_is_not_answered_is_incomplete(rig):
    rig.planner().down = {"coffee"}
    rig.run()
    (week,) = rig.opened("results")
    assert week["mixes"][0]["missing"] == ["0000000c"] and week["items"][2]["cells"]["maxi"] == {"why": "not looked up"}
    assert "Not looked up, as the dataset did not answer: coffee." in rig.report()["notes"] and rig.headline()["missing"] == 1


def test_the_deal_finder_runs_beside_it(rig):
    rig.planner()
    rig.agent("b" * 32)
    rig.answers = {}
    ask = rig.ask
    rig.ask = lambda url, server, *a: ask(url, server, *a) if server == "grocery" else []
    assert rig.run()["ran"] == 2


# --- 3. prices from photos and receipts ---------------------------------------------------------------------------------------

def test_a_receipt_is_read_from_its_picture(model):
    model.answers = [MODEL["receipt"]]
    got = grocery_model.read({}, "receipt.png", (SAVED / "receipt.png").read_bytes(), TODAY)
    assert (got["store"], got["kind"], got["date"], got["valid_from"]) == ("maxi", "receipt", "2026-12-22", None)
    assert [(x["product"], x["size"], x["unit"], x["price"]) for x in got["lines"]] == [
        ("LAIT QUEBON 2%", "4", "L", 7.99), ("OEUFS GROS", "12", "un", 4.29), ("BANANES", "", "kg", 1.74), ("CAFE", "930", "g", None)]
    text, picture = model.asked[0]["messages"][1]["content"]
    from PIL import Image
    sent = Image.open(io.BytesIO(base64.b64decode(picture["image_url"]["url"].split(",")[1])))
    assert sent.size == Image.open(SAVED / "receipt.png").size


def test_a_photo_is_turned_the_right_way_up(model):
    from PIL import Image
    model.answers = [MODEL["receipt"]]
    photo, exif = io.BytesIO(), Image.Exif()
    exif[0x0112] = 6                                    # a phone held upright
    Image.new("RGB", (40, 20), "white").save(photo, "JPEG", exif=exif)
    grocery_model.read({}, "p.jpg", photo.getvalue(), TODAY)
    url = model.asked[0]["messages"][1]["content"][1]["image_url"]["url"]
    assert Image.open(io.BytesIO(base64.b64decode(url.split(",")[1]))).size == (20, 40)


def test_a_scanned_pdf_is_read_by_its_pictures(model):
    from PIL import Image
    model.answers = [{**MODEL["receipt"], "kind": "flyer", "store": "superc", "valid_from": "2026-12-31", "valid_to": "2027-01-06"}]
    pdf = io.BytesIO()
    Image.open(SAVED / "receipt.png").convert("RGB").save(pdf, "PDF")
    got = grocery_model.read({}, "Flyer.PDF", pdf.getvalue(), TODAY)
    assert (got["kind"], got["valid_from"], got["valid_to"]) == ("flyer", "2026-12-31", "2027-01-06")
    assert len(model.asked[0]["messages"][1]["content"]) == 2


@pytest.mark.parametrize("name, data, answer, why", [
    ("x.png", b"not a picture", None, "not a picture"), ("x.pdf", b"not a pdf", None, "PDF cannot be read"),
    ("receipt.png", None, "I see a cat.", "No prices were read"), ("receipt.png", None, RuntimeError("SECRETWORD"), "did not answer")])
def test_what_cannot_be_read_says_so(model, name, data, answer, why):
    model.answers = [answer]
    with pytest.raises(grocery_model.Failed, match=why) as e:
        grocery_model.read({}, name, data or (SAVED / name).read_bytes(), TODAY)
    assert "SECRETWORD" not in str(e.value)


LINE = {"product": "Lait", "brand": "Québon", "size": "4", "unit": "L", "price": 7.99, "min_qty": 1}


def test_what_is_sent_is_what_add_prices_takes():
    """The fields of PHASE1.md: a flyer with its dates and "photo", a receipt with its day."""
    flyer = {"valid_from": TODAY, "valid_to": TODAY + timedelta(days=6)}
    assert grocery_model.to_send("maxi", "flyer", flyer, [LINE], TODAY) == [{
        "store": "maxi", "kind": "flyer", "source": "photo", "valid_from": "2026-12-31", "valid_to": "2027-01-06", "product": "Lait",
        "brand": "Québon", "size": "4", "unit": "L", "price": 7.99}]
    weighed = {**LINE, "brand": None, "size": None, "unit": "kg", "min_qty": 3}
    assert grocery_model.to_send("iga", "receipt", {"date": TODAY}, [weighed], TODAY) == [{
        "store": "iga", "kind": "regular", "source": "receipt", "seen_at": "2026-12-31", "product": "Lait", "unit": "kg", "price": 7.99, "min_qty": 3}]
    assert grocery_model.to_send("iga", "photo", {"date": TODAY}, [LINE], TODAY)[0]["source"] == "photo"


@pytest.mark.parametrize("store, kind, days, more, why", [
    (None, "receipt", {"date": TODAY}, {}, "Choose the store"), ("maxi", "receipt", {"date": None}, {}, "the day"),
    ("maxi", "receipt", {"date": TODAY + timedelta(days=1)}, {}, "future"), ("maxi", "flyer", {"valid_from": TODAY, "valid_to": None}, {}, "dates"),
    ("maxi", "flyer", {"valid_from": TODAY, "valid_to": TODAY - timedelta(days=1)}, {}, "dates"), ("maxi", "receipt", {"date": TODAY}, {"price": None}, "give its price"),
    ("maxi", "receipt", {"date": TODAY}, {"unit": ""}, "a size goes with its unit"), ("maxi", "receipt", {"date": TODAY}, {"size": ""}, "a size goes with its unit")])
def test_what_is_wrong_is_said_before_anything_is_sent(store, kind, days, more, why):
    with pytest.raises(grocery_model.Failed, match=why):
        grocery_model.to_send(store, kind, days, [{**LINE, **more}], TODAY)


def test_only_a_running_model_that_sees_is_asked(monkeypatch):
    def entry(name, state="active", **more):
        return {"id": name, "state": state, "entry": {"id": name, "restricted": False, **more}}
    its = [entry("m/off", "inactive", vision=True), entry("m/wild", restricted=True, vision=True), entry("m/text"), entry("m/eyes", vision=True)]
    monkeypatch.setattr(grocery_model.rig_gateway, "enabled", lambda cfg: True)
    monkeypatch.setattr(grocery_model.rig_gateway, "catalog", lambda: ({}, None))
    monkeypatch.setattr(grocery_model.rig_gateway, "model_entries", lambda cat: its)
    monkeypatch.setattr(grocery_model.rig_gateway, "client", lambda cfg, timeout: ("client", None))
    assert grocery_model.pick({}) == ("client", "m/text") and grocery_model.pick({}, True) == ("client", "m/eyes")
    del its[2:]
    with pytest.raises(grocery_model.Failed, match="No model that reads pictures is running"):
        grocery_model.pick({}, True)


# --- the page ------------------------------------------------------------------------------------------------------------------------

@pytest.fixture
def page(db, tab, monkeypatch):  # noqa: F811
    """`page.edit(name part, fn)`: what the owner does to a table, as AppTest cannot; `page.sent`: the calls to the MCP proxy."""
    p = SimpleNamespace(tables=[], edits={}, sent=[], reply={"saved": 1, "duplicates": 0, "errors": [], "rows": []}, drawn=[])
    real = st.data_editor

    def editor(data, key=None, **more):
        p.tables.append((key, data))
        real(data, key=key, **more)
        return next((pd.DataFrame(fn(data.to_dict("records"))) for part, fn in p.edits.items() if part in key), data)
    monkeypatch.setattr(st, "data_editor", editor)

    def call(url, server, tool, args, timeout):
        p.sent.append((server, tool, args))
        if isinstance(p.reply, Exception):
            raise p.reply
        return SimpleNamespace(isError=False, content=[SimpleNamespace(text=json.dumps(p.reply))])
    monkeypatch.setattr(mcp_tools, "call_tool", call)
    monkeypatch.setattr(agents_browser, "_component", lambda: lambda **k: p.drawn.append(k))
    return p


def agents(**state):
    at = opened(AGENTS, **state)
    setup(at)
    return ran(at)


def put(at, kind, key, value):
    next(w for w in getattr(at, kind) if w.key == key).set_value(value)
    return at


def test_a_planner_is_made_on_the_page_with_its_proposed_list(db, fs, tab, page, model):  # noqa: F811
    at = click(agents(), "agents_new")
    at.radio[0].set_value("grocery_planner")
    click(ran(at), "agents_kind_go")
    ran(put(at, "number_input", "agents_g_people_new", 4))
    for n, p in enumerate(FAMILY):
        put(at, "number_input", f"agents_g_age{n}_new", p["age"])
    put(at, "text_input", "agents_g_allergies0_new", "peanuts")
    put(at, "text_input", "agents_g_postal_new", "H2X")
    put(at, "selectbox", "agents_g_how_superc_new", "in_store")
    ran(put(at, "selectbox", "agents_g_how_voila_new", "delivery"))
    click(at, "agents_save_new")
    assert at.error[0].value == "Give the delivery fee of Voilà, 0 if there is none: the store's site does not show it here." and not stored(fs)
    put(at, "text_input", "agents_g_fee_voila_new", "4.99")
    put(at, "text_input", "agents_g_minimum_voila_new", "50")
    click(at, "agents_save_new")
    assert at.error[0].value == "Give a weekly budget."
    click(put(at, "text_input", "agents_g_budget_new", "220"), "agents_save_new")
    (got,) = agents_store.list_agents(db, ME, KEYS)
    assert got["name"] == "Weekly groceries" and got["schedule"]["day"] == 3 and got["schedule"]["at"] == "09:00"
    assert got["brief"]["stop_cost"] == 10.0 and got["brief"]["stores"]["voila"] == {"how": "delivery", "fee": 4.99, "minimum": 50.0}
    assert [p["age"] for p in got["brief"]["people"]] == [38, 40, 6, 10]
    assert names(got["brief"]) == ["2% milk", "large eggs", "bread", "chicken breast", "bananas", "carrots"]
    assert "Left out for an allergy: peanut butter" in at.success[0].value
    caption = next(c.value for c in at.caption if "a week" in c.value)
    assert caption == ("4 people · \\$220.00 a week · Super C, Voilà (delivery \\$4.99, minimum \\$50.00) · one more stop counts as \\$10.00 · "
                       "every Thursday at 9:00") and "H2X" not in str(at.main)


def test_the_owner_edits_the_list_and_the_settings_keep_it(db, tab, page):  # noqa: F811
    agent = make(db, items=ITEMS)
    page.edits["agents_list_"] = lambda rows: [*rows[1:], {"id": None, "name": "olives", "qty": 2.0, "size": None}, {"id": None, "name": None, "qty": 1, "size": None}]
    at = agents()
    click(at, f"agents_list_save_{agent}")
    page.edits.clear()
    b = agents_store.list_agents(db, ME, KEYS)[0]["brief"]
    assert names(b) == ["chicken breast", "coffee", "olives"] and b["items"][2]["qty"] == 2 and b["gone"] == ["2% milk"]
    click(click(at, f"agents_edit_{agent}"), f"agents_save_{agent}")
    assert agents_store.list_agents(db, ME, KEYS)[0]["brief"] == b


def test_without_a_model_the_owner_writes_the_list(db, tab, page, monkeypatch):  # noqa: F811
    def none(cfg, sees=False):
        raise grocery_model.Failed("No model is running now. Try again later.")
    monkeypatch.setattr(grocery_model, "pick", none)
    agent = make(db)
    at = click(agents(), f"agents_list_ask_{agent}")
    assert at.error[0].value == "No list was proposed. No model is running now. Try again later."


def reviewed(agent, model, **state):
    """The page with what was read from the fixture's receipt, not confirmed."""
    model.answers = [MODEL["receipt"]]
    draft = {**grocery_model.read({}, "receipt.png", (SAVED / "receipt.png").read_bytes(), TODAY), "n": "n"}
    return agents(**{f"agents_prices_{agent}": draft})


def test_nothing_is_written_before_the_owner_confirms(db, tab, page, model):  # noqa: F811
    agent = make(db, items=ITEMS)
    at = reviewed(agent, model)
    key, table = page.tables[-1]
    assert "lines" in key and list(table["product"]) == ["LAIT QUEBON 2%", "OEUFS GROS", "BANANES", "CAFE"]
    assert not page.sent
    save = f"agents_prices_save_{agent}_n"
    click(at, save)                                     # the coffee's price could not be read
    assert at.error[0].value.replace("\\", "") == "Line 4, CAFE: give its price, or remove the line." and not page.sent
    page.edits["lines"] = lambda rows: [{**rows[0], "price": 7.49}, rows[2]]            # corrected, and two lines removed
    page.reply = {"saved": 2, "duplicates": 0, "errors": [], "rows": []}
    click(at, save)
    (server, tool, args), = page.sent
    assert (server, tool) == ("grocery", "add_prices")
    assert args["items"] == [
        {"store": "maxi", "kind": "regular", "source": "receipt", "seen_at": "2026-12-22", "product": "LAIT QUEBON 2%", "price": 7.49, "brand": "Québon", "unit": "L", "size": "4"},
        {"store": "maxi", "kind": "regular", "source": "receipt", "seen_at": "2026-12-22", "product": "BANANES", "price": 1.74, "unit": "kg"}]
    assert at.success[0].value == "2 prices saved. The next run counts with them." and f"agents_prices_{agent}" not in at.session_state


def test_what_is_discarded_or_refused_is_not_saved(db, tab, page, model):  # noqa: F811
    agent = make(db, items=ITEMS)
    at = reviewed(agent, model)
    page.edits["lines"] = lambda rows: rows[:2]
    page.reply = {"saved": 0, "duplicates": 0, "errors": [{"index": 1, "error": "price is wrong"}]}
    click(at, f"agents_prices_save_{agent}_n")
    assert "Nothing was saved. line 2: price is wrong." in at.error[0].value.replace("\\", "") and f"agents_prices_{agent}" in at.session_state
    page.reply = TimeoutError()
    click(at, f"agents_prices_save_{agent}_n")
    assert "not known whether they were saved" in at.error[0].value
    page.sent.clear()
    click(at, f"agents_prices_drop_{agent}_n")
    assert not page.sent and f"agents_prices_{agent}" not in at.session_state


def test_a_file_is_read_on_the_page(db, tab, page, model):  # noqa: F811
    agent = make(db, items=ITEMS)
    model.answers = [MODEL["receipt"]]
    at = agents()
    at.file_uploader[0].upload("receipt.png", (SAVED / "receipt.png").read_bytes(), "image/png")
    click(ran(at), f"agents_prices_read_{agent}")
    assert at.session_state[f"agents_prices_{agent}"]["store"] == "maxi" and not page.sent


def test_a_swap_is_put_on_the_list_when_the_owner_chooses_it(db, tab, page):  # noqa: F811
    agent = make(db, items=ITEMS)
    agents()
    week = next(k for k in page.drawn if k["key"] == f"aiui_agents_results_{agent}")
    assert week["data"]["kind"] == "grocery_planner" and week["data"]["current"]["0000000b"] == "chicken breast" and callable(week["on_swap_change"])
    b = agents_store.list_agents(db, ME, KEYS)[0]["brief"]
    swap = {"item": "0000000b", "name": "chicken thighs", "qty": 1, "size": "1 kg", "n": 5}
    new = grocery.swapped(b, swap)
    assert [(i["name"], i["by"]) for i in new["items"]][1] == ("chicken thighs", "owner") and "0000000b" not in {i["id"] for i in new["items"]}
    with pytest.raises(grocery.Wrong, match="not on the list any more"):
        grocery.swapped(new, swap)
    for bad in (None, {}, {**swap, "name": ""}, {**swap, "qty": "x"}):
        with pytest.raises(grocery.Wrong):
            grocery.swapped(b, bad)


def test_the_chosen_swap_reaches_the_store(db, tab, monkeypatch):  # noqa: F811
    from agents import grocery_page
    agent, said = make(db, items=ITEMS), []
    monkeypatch.setattr(agents_browser, "show_week", lambda client, user, agent, choose, say: choose(
        {"item": "0000000b", "name": "chicken thighs", "qty": 1, "size": "1 kg"}))
    ui = SimpleNamespace(user=ME, say=lambda *a: said.append(a))
    grocery_page.week(ui, db, KEYS, agents_store.list_agents(db, ME, KEYS)[0])
    assert names(agents_store.list_agents(db, ME, KEYS)[0]["brief"]) == ["2% milk", "chicken thighs", "coffee"]
    grocery_page.week(ui, db, KEYS, {"id": agent})
    assert [ok for ok, _ in said] == [True, False]


# --- 6. chats read the dataset, and never write to it ------------------------------------------------------------------------------------------

def listed(*tools):
    return [{"name": t, "description": "Use add_prices to save.", "inputSchema": {}} for t in tools]


@pytest.mark.parametrize("spec", [None, "grocery:add_prices", "grocery:price,Grocery:add_prices,GROCERY:Add_Prices,other:add_prices,grocery:later_tool"])
def test_a_chat_is_never_offered_nor_runs_add_prices(monkeypatch, spec):
    ran_ = []
    monkeypatch.setattr(mcp_tools, "list_tools", lambda url, server, timeout: listed("deals", "price", "history", "status", "add_prices", "later_tool"))
    monkeypatch.setattr(mcp_tools, "call_tool", lambda *a: ran_.append(a) or SimpleNamespace(content=[SimpleNamespace(text="{}")]))
    monkeypatch.delenv("AIUI_MCP_TOOLS", raising=False)
    if spec:
        monkeypatch.setenv("AIUI_MCP_TOOLS", spec)
    chat = mcp_tools.Toolset(url="http://proxy.invalid")
    its = {n.split("__")[1] for n in chat.names() if n.startswith("grocery__")}
    assert its == ({"deals", "price", "history", "status"} if spec is None else {"price"} if "price," in spec else set())
    assert not any("add_prices" in n for n in chat.names())
    for name in ("grocery__add_prices", "Grocery__add_prices", "grocery__ADD_PRICES", "other__add_prices", "grocery__later_tool"):
        text, step = chat.run(name, '{"items": []}')
        assert text == mcp_tools.REFUSED and step["ok"] is False
    assert not ran_
    if spec is None:
        text, step = chat.run("grocery__price", '{"query": "2% milk"}')
        assert step == {"kind": "tool", "label": "Grocery price: 2% milk", "ok": True} and ran_[0][1:3] == ("grocery", "price")


def test_a_list_given_in_code_does_not_widen_it_either(monkeypatch):
    chat = mcp_tools.Toolset(url="http://proxy.invalid", spec=[("grocery", "add_prices")])
    monkeypatch.setattr(mcp_tools, "list_tools", lambda *a: listed("add_prices"))
    monkeypatch.setattr(mcp_tools, "call_tool", lambda *a: pytest.fail("it ran"))
    assert chat.run("grocery__add_prices", "{}")[0] == mcp_tools.REFUSED
    assert not any("add_prices" in n for n in chat.names())


# --- 7. what the browser draws, and the line on Home -----------------------------------------------------------------------------------------------

def node(tmp_path, code):
    (tmp_path / "t.mjs").write_text(agents_browser._JS + code)
    done = subprocess.run(["node", str(tmp_path / "t.mjs")], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


DOM = """
class E { constructor(t) { this.tagName = t; this.kids = []; this.on = {}; this.title = ""; }
  append(...x) { this.kids.push(...x); } addEventListener(n, f) { this.on[n] = f; } setAttribute() {}
  get text() { return this.kids.map((k) => (k instanceof E ? k.text : String(k))).join(" ").replace(/\\s+/g, " ").trim(); }
  all(t) { return this.kids.filter((k) => k instanceof E).flatMap((k) => [...(k.tagName === t ? [k] : []), ...k.all(t)]); } }
globalThis.document = { createElement: (t) => new E(t) };
"""


def test_the_card_has_the_best_mixes_first_then_the_table(rig, tmp_path):
    rig.planner(budget="25").gateway = Swapper(SWAP)
    rig.run()
    items = [{"content": rig.opened("results")[0], "when": ["Thu 9:00", "EST"], "fresh": True}]
    runs = [{"at": "x", "when": ["Thu 9:00", "EST"], "content": rig.report()}]
    current = {i["id"]: i["name"] for i in ITEMS[:2]}
    got = node(tmp_path, DOM + f"""
const chosen = [], box = weekView({json.dumps(items)}, {json.dumps(runs)}, {{current: {json.dumps(current)}, sources: {{grocery: "Grocery prices"}}}}, 0, (s) => chosen.push(s), {{move() {{}}, state: {{}}}});
const buttons = box.all("button").filter((b) => b.text !== "Hide");
buttons[0].on.click();
console.log(JSON.stringify({{text: box.text, heads: box.all("h4").map((h) => h.text), buttons: buttons.map((b) => [b.text, b.disabled]), chosen,
  rows: box.all("tr").map((r) => r.text)}}));""")
    assert got["heads"] == ["Best mixes", "To fit the budget", "Each store alone", "Last run"]
    text = got["text"]
    assert text.index("Super C + Maxi $36.00 $11.00 over the budget groceries $26.00 + 1 more stop $10.00") < text.index("Super C $38.00") < text.index("Each store alone")
    assert "chicken thighs instead of chicken breast saves $6.00" in text and "With all of these the best mix is $24.00 of $25.00" in text
    assert got["buttons"] == [["Put it on the list", True], ["No longer on the list", True]]       # the first one just used, the other's item is gone
    assert {k: got["chosen"][0][k] for k in ("item", "name", "qty", "size")} == {"item": "0000000b", "name": "chicken thighs", "qty": 1, "size": "1 kg"}
    assert got["rows"][0] == "Item Super C Maxi Voilà"
    assert "incomplete: no price for 1 item" in got["rows"][1] and "cannot be ordered: $6.00 below the minimum of $30.00" in got["rows"][1]
    assert "flyer this week" in got["rows"][2] and "regular, receipt Dec 22" in got["rows"][2] and "only something similar" in got["rows"][4]
    assert "Grocery prices: 8 found" in text


def test_a_card_without_a_week_yet(tmp_path):
    assert "comes with the next run" in node(tmp_path, DOM + "console.log(JSON.stringify(weekView([], [], {}, 0, null).text));")


def test_the_line_on_home_in_words(tmp_path):
    head = {"stores": ["Super C", "Maxi"], "total": 184.2, "budget": 220.0, "missing": 0}
    got = node(tmp_path, f"""console.log(JSON.stringify([
      homeLine("Grocery planner", {json.dumps(head)}, "next run Thu 9:00"), bestLine({json.dumps({**head, "missing": 2, "total": 220.3})}),
      homeLine("Grocery planner", null, "next run Thu 9:00"), bestLine({{stores: "x"}})]));""")
    assert got == ["Grocery planner · best: Super C + Maxi $184 of $220 · next run Thu 9:00",
                   "best: Super C + Maxi $220 of $220 (incomplete: 2 without a price, over)", "Grocery planner · next run Thu 9:00", None]


def test_the_line_on_home_from_the_store_to_the_page(db, fs, tab, monkeypatch, tmp_path):  # noqa: F811
    """The server hands on the sealed best mix and the rest of the line; the browser's code opens it and draws all of it."""
    drawn = []
    monkeypatch.setattr(agents_browser, "_component", lambda: lambda **k: drawn.append(k))
    agent = make(db, name="GROCERIES")
    at = home()
    said_ = [c.value for c in at.main.caption if "Grocery planner" in c.value]
    assert "Grocery planner · active · no new results · not run yet · next run " in re.sub(r"<[^>]*>", "", said_[0])
    head = {"stores": ["Super C", "Maxi"], "total": 184.2, "budget": 220.0, "missing": 0}
    public = db.private[ME].public_key
    stored(fs)[agent]["headline"] = {"kid": "k", "sealed": agent_format.seal(
        bytes(public), agent_format.payload("headline", MINE, agent, agent, head))}
    monkeypatch.setattr(agents_store, "_newest", lambda *a: pytest.fail("a result was read"))
    monkeypatch.setattr(agent_format.Keys, "open_brief", lambda *a: pytest.fail("the brief was opened"))
    home(at)
    line = next(k["data"] for k in drawn if "headline" in k["data"])
    assert line["before"] == "Grocery planner" and line["agent"] == agent and "184" not in json.dumps(line)
    from nacl.public import SealedBox
    opened_ = json.loads(SealedBox(db.private[ME]).decrypt(base64.b64decode(line["headline"])))
    got = node(tmp_path, f"""console.log(JSON.stringify(homeLine({json.dumps(line["before"])}, {json.dumps(opened_["content"])}, "next run " + {json.dumps(line["next"][0])})));""")
    assert re.fullmatch(r"Grocery planner · best: Super C \+ Maxi \$184 of \$220 · next run (?:Thu 9:00|\w{3} \d+, 9:00)", got)
    agents_store.pause(db, ME, agent)
    drawn.clear()
    home(at)
    line = next(k["data"] for k in drawn if "headline" in k["data"])
    assert line["before"] == "Grocery planner · paused" and line["next"] is None


def test_the_browser_opens_a_headline_at_its_own_agent_only():
    from test_agents_crypto import AGENT, OWNER, Person, sealed_for, place
    me = Person()
    box = sealed_for(me, {"total": 1}, kind="headline", id=AGENT)
    assert me.open((place("headline", id=AGENT), box), (place("headline", agent="c" * 32, id=AGENT), box), (place("result", id=AGENT), box)) == [{"total": 1}, None, None]
    assert OWNER


def test_the_installer_brings_all_that_the_run_needs():
    files = (PY.parent / "runner" / "install.sh").read_text()
    assert "runner/grocery.py" in files and "python/grocery.py" in files
    code = "import sys; sys.path[:0] = [%r]; import runner.grocery; assert not {'streamlit', 'pandas'} & set(sys.modules)" % str(PY.parent)
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60).returncode == 0
    assert weekly.grocery is grocery
