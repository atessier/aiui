"""The deal finder runner (runner/), over the in-memory Firestore, saved answers and a gateway
of its own. Nothing here reaches a live port, a site or the real Firestore."""
import fcntl
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from conftest import owned
from nacl.public import PrivateKey, SealedBox
from test_session_cache import FakeFirestoreModule

import agent_format

AIUI = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(AIUI))

import runner.__main__ as command       # noqa: E402
import runner.config as config          # noqa: E402
import runner.hunt as hunt              # noqa: E402
import runner.listings as listings      # noqa: E402
import runner.lock as lock              # noqa: E402
import runner.log as log                # noqa: E402
import places                           # noqa: E402
import runner.plan as plans             # noqa: E402
import runner.progress as progress      # noqa: E402
import runner.rate as rates             # noqa: E402
from runner.model import Gateway, checked       # noqa: E402
from runner.run import Runner           # noqa: E402
from runner.search import Cache, Failed, Paused, Searcher, call, paid       # noqa: E402

SAVED = Path(__file__).parent / "runner_fixtures"
SECRET = "a secret of the runner's tests only"
KEYS = agent_format.Keys(SECRET)
ME, MINE = "dev@example.invalid", owned("dev@example.invalid")
THEM, THEIRS = "other@example.invalid", owned("other@example.invalid")
NOW = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
A, B = "a" * 32, "b" * 32
BRIEF = {"what": "Used RTX 4060 Ti 16 GB\nZanzibar quietude, no riser", "target": 400.0, "multiple": 2.0,
         "city": "Montréal", "km": 40, "sources": ["kijiji", "facebook", "shopping", "web"], "v": 2}
WEB = [{"title": "RTX 4060 Ti 16GB on sale", "url": "https://shop.example/p/1", "snippet": "Only $389.99 today"},
       {"title": "RTX 4060 Ti 16GB review", "url": "https://news.example/review", "snippet": "We test it."},
       {"title": "RTX 4060 Ti 16GB deals", "url": "https://deals.example/x", "snippet": "$379.00, was $450.00"}]


def saved(name):
    return json.loads((SAVED / f"{name}.json").read_text())


class World:
    """One Firestore, one proxy, one clock."""

    def __init__(self, folder):
        self.fs = FakeFirestoreModule()
        self.client = self.fs.Client()
        self.now, self.asked, self.folder = NOW, [], folder
        self.answers = {"kijiji": [saved("kijiji")], "canadacomputers": [saved("shopping")], "web": [],
                        "shopping": Failed("rate limited"),
                        "facebook_marketplace": [{"ok": False, "reason": "login needed", "url": "u"}]}
        self.cfg = config.Config(project="p", service_account_file="f", serper_key_file="k")
        self.private = {}
        self.gateway = self.rate = None
        self.on_search = lambda: None

    def ask(self, url, server, tool, args, timeout):
        site = "web" if tool == "web_search" else args["site"]
        self.asked.append((site, args))
        self.on_search()
        answer = self.answers[site]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def paid(self, cfg, query):
        return self.ask("", "aiui", "shopping_search", {"site": "shopping", "query": query}, 0)

    def owner(self, address=ME, unlocked=NOW, key=True):
        self.private[owned(address)] = PrivateKey.generate()
        self.fs.seed("users", owned(address), agents_unlocked_at=unlocked.isoformat(), **({
            "agent_results_key": agent_format.public_key(
                bytes(self.private[owned(address)].public_key))} if key else {}))
        return self

    def agent(self, agent_id=A, address=ME, status="active", account=True, last=None, **brief):
        me = owned(address)
        self.fs.seed("aiui_agents", agent_id, owner=me, status=status, created_at=NOW.isoformat(),
                     brief=KEYS.seal_brief(me, agent_id, {**BRIEF, **brief}),
                     **({"account": KEYS.seal_account(me, agent_id, address)} if account else {}),
                     **({"last_run_at": last.isoformat()} if last else {}))
        return self

    def runner(self):
        return Runner(self.cfg, self.client, self.fs.FieldFilter, KEYS,
                      Searcher(self.cfg, Cache(self.folder, SECRET, lambda: self.now.timestamp()), self.ask, self.paid),
                      self.gateway or Gateway(self.cfg), lambda: self.now, self.rate)

    def run(self, hours=0):
        self.now += timedelta(hours=hours)
        return self.runner().run_all()

    def docs(self, part, agent=A):
        return self.fs.docs.get(f"aiui_agents/{agent}/{part}", {})

    def opened(self, part, agent=A):
        out = []
        for doc_id, d in self.docs(part, agent).items():
            said = json.loads(SealedBox(self.private[d["owner"]]).decrypt(d["sealed"]))
            assert (said["kind"], said["owner"], said["agent"], said["id"]) == (part[:-1], d["owner"], agent, doc_id)
            out.append((d["created_at"], doc_id, said["content"]))
        return [c for _, _, c in sorted(out, key=lambda x: x[:2], reverse=True)]

    def report(self, agent=A):
        return self.opened("runs", agent)[0]


@pytest.fixture
def w(tmp_path):
    return World(tmp_path / "cache").owner().agent()


def stored(w) -> str:
    """All that Firestore has, without the random hex ids and the microseconds: "4070" may well be somewhere in those."""
    return re.sub(r"[0-9a-f]{16,}|\.\d{6}(?=\+00:00)", "", repr(w.fs.docs))


@pytest.fixture
def in_order(monkeypatch):
    """One search after the other, so that the order in which they were asked is the order they were begun."""
    monkeypatch.setattr(hunt, "AT_ONCE", 1)


def record(title, price, location="Montréal", local=True, origin=None):
    return {"title": title, "price": price, "location": location, "local": local, "origin": origin}


# --- what a listing is to a brief -----------------------------------------------------------------

@pytest.mark.parametrize("title, price, group, why", [
    ("RTX 4060 Ti 16GB", 380, "match", "At or under the target of $400"),
    ("Carte RTX 4060Ti 16 Go", 400, "match", "Has 4060ti, 16 GB"),
    ("RTX 4060 Ti 16GB for gaming PC", 380, "match", "In Montréal"),
    ("RTX 4060 Ti", 340, "partial", "The title does not say 16 GB"),
    ("RTX 4060 Ti 8GB", 300, "partial", "Says 8 GB, not 16 GB"),
    ("RTX 4060 Ti 16GB", 450, "partial", "$50 above the target of $400"),
    ("RTX 4060 Ti 16GB", None, "unpriced", "No price was found"),
    ("Gaming PC Ryzen 5 RTX 4060 Ti 16GB", 720, "bundle", "Under the ceiling of $800 for a bundle"),    # 1.8 x
    ("Gaming PC Ryzen 5 RTX 4060 Ti 16GB", 800, "bundle", "Sold as part of more: pc"),
    ("Gaming PC with RTX 4060 Ti", 700, "partial", "The title does not say 16 GB")])
def test_match_partial_and_bundle(title, price, group, why):
    said = listings.score(listings.Wanted(BRIEF["what"]), BRIEF, record(title, price))
    assert said["group"] == group and why in said["reasons"], said


@pytest.mark.parametrize("title, price, place", [
    ("Gaming PC Ryzen 5 RTX 4060 Ti 16GB", 1000, "Montréal"),       # 2.5 x the target
    ("RTX 4060 Ti 16GB", 480.01, "Montréal"), ("Gaming PC RTX 4060 Ti 16GB", 800.01, "Montréal"),
    ("RTX 4060 Ti 16GB", 300, "Toronto"), ("RTX 4060 Ti 16GB", 300, "Ville de Québec")])
def test_above_the_ceiling_or_outside_the_area_is_dropped(title, price, place):
    assert listings.score(listings.Wanted(BRIEF["what"]), BRIEF, record(title, price, place)) is None


def test_a_place_that_is_not_known_is_said_and_not_guessed():
    said = listings.score(listings.Wanted(BRIEF["what"]), BRIEF, record("RTX 4060 Ti 16GB", 300, "Atlantis"))
    assert said["group"] == "partial" and "Its distance is not known" in said["reasons"]


@pytest.mark.parametrize("title", ["2021 Exemplar Petite GS", "RTX 4060 8GB", "Wanted: RTX 4060 Ti 16GB",
                                   "RTX 4060 Ti 16GB box only", "RTX 4060 Ti 16GB with riser"])
def test_what_is_not_asked_for_is_no_result(title):
    assert not listings.about(listings.Wanted(BRIEF["what"]), record(title, 100))


def test_what_it_must_not_be_is_read_from_the_whole_brief():
    wanted = listings.Wanted("RTX 4060 Ti\nNot a laptop, no more than 400, not working is fine")
    assert wanted.not_these == {"laptop"} and wanted.query == "RTX 4060 Ti"


def test_other_things_than_computers():
    for what, yes, no in (("Honda Civic 2018", "2018 Honda Civic LX", "2018 Mazda 3"),
                          ("vélo électrique Giant", "Velo electrique Giant Explore", "Vélo de route")):
        wanted = listings.Wanted(what)
        assert listings.about(wanted, record(yes, 1)) and not listings.about(wanted, record(no, 1))
        assert listings.score(wanted, BRIEF, record(yes, 300))["group"] == "match"


@pytest.mark.parametrize("text, price", [
    ("$1,299.99 at X", 1299.99), ("1 299,99 $", 1299.99), ("449$", 449.0), ("CA$ 80 each", 80.0),
    ("$20/month", None), ("$5 and $9", None), ("none", None), ("US$40, that is $55", None)])
def test_a_price_is_read_only_when_it_is_the_only_one(text, price):
    assert listings.price_in(text) == (price, price is None, "CAD")


@pytest.mark.parametrize("text", ["US$ 40", "40 $ USD", "$40 USD", "USD $40.00", "$40.00 US"])
def test_a_price_in_us_dollars_is_read_as_that(text):
    assert listings.price_in(text) == (40.0, False, "USD")


def test_one_listing_is_known_by_its_number_wherever_it_is_found():
    link = "https://www.kijiji.ca/v-a/ville-de-montreal/{}/1900000001{}"
    assert listings.key_of("kijiji", link.format("old-title", "")) == \
        listings.key_of("web", link.format("new-title", "?imageNumber=1")) == ("kijiji", "1900000001")
    assert listings.key_of("web", "https://a.example/p?id=3&utm_source=z") == ("a.example", "a.example/p?id=3")
    assert listings.key_of("web", "javascript:alert(1)") is None


def test_the_saved_kijiji_answer_gives_records():
    got = listings.from_ads("kijiji", saved("kijiji")["ads"])
    assert len(got) == saved("kijiji")["count"] == 14
    assert got[0] == {"site": "Kijiji", "key": ("kijiji", "1900000001"), "title": "RTX 4060 Ti 16GB comme neuve",
                      "price": 380.0, "text": "RTX 4060 Ti 16GB comme neuve", "unsure": False, "local": True,
                      "origin": None, "usd": None, "link": saved("kijiji")["ads"][0]["url"], "location": "ville de montreal"}
    assert all(places.find(r["location"]) for r in got)


# --- what the smoke test of 2026-12-29 got wrong -------------------------------------------------

PARTS = {**BRIEF, "what": "Motherboard mid-range CPU 4 RAM slots", "target": 250.0}


def scored(title, price, brief=PARTS, **more):
    r, wanted = {**record(title, price), **more}, listings.Wanted(brief["what"])
    return listings.score(wanted, brief, r) if listings.about(wanted, r) else None


def test_a_whole_pc_in_parts_and_a_shop_with_everything(w):
    w.agent(**{**PARTS, "sources": ["kijiji"]})
    w.run()
    (got,) = w.opened("results")            # the bundle; the shop's ad is dropped
    assert (got["title"], got["group"], got["price"]) == (
        "Motherboard + CPU +SSD +RAM + tour + ventilateur", "bundle", 90.0)


@pytest.mark.parametrize("title", [
    "PC complet i5 16GB", "Ordinateur complet Dell", "Ordinateur de bureau HP i7", "Gaming PC Ryzen 5", "PC gamer i5",
    "Desktop computer Lenovo", "Dell Optiplex desktop i5", "Motherboard CPU RAM dans un boîtier",
    "Motherboard + CPU + tour", "Tour complète i5 avec motherboard et CPU", "Complete PC, i7, 32 GB"])
def test_a_whole_pc_is_a_bundle_in_both_languages(title):
    assert scored(title, 200)["group"] == scored(title, 499)["group"] == "bundle"
    assert scored(title, 501) is None                       # above target x ceiling


@pytest.mark.parametrize("title", [
    "Boitier PC ATX Corsair", "Computer desk", "Gaming PC case", "Tour de rangement", "Clavier pour PC gamer",
    "Chaise de bureau", "Desktop speakers", "Écran d'ordinateur 24 pouces",
    "Laptop HP i5", "Ordinateur portable Lenovo i5"])
def test_what_goes_with_a_pc_is_not_a_pc(title):
    assert scored(title, 50) is None


def test_a_case_is_only_a_pc_beside_its_parts():
    brief = {**BRIEF, "what": "Canon R6"}
    assert scored("Boîtier Canon R6", 300, brief)["group"] == "match"


def test_a_model_or_size_that_is_not_said_is_not_a_bundle():
    assert scored("Gaming PC Ryzen 5", 300, BRIEF) is None
    assert scored("Gaming PC with RTX 4060 Ti", 300, BRIEF)["group"] == "partial"


@pytest.mark.parametrize("title", [
    "Desktop Computers & computer parts. Motherboards, CPUs, Monitors, Keyboards, Memory (RAM) fans.",
    "Motherboards, CPUs, RAM and power supplies", "We sell motherboard and CPU combos",
    "Pièces d'ordinateurs: cartes mères, processeurs, motherboard CPU", "Computer store: motherboard, CPU",
    "Nous vendons motherboard CPU", "Motherboard CPU, large selection"])
def test_a_shop_or_a_category_is_no_listing(title):
    assert scored(title, 20) is None


@pytest.mark.parametrize("title", ["Motherboard and CPU with 2 fans and 4 cables", "Lot: 2 motherboards, 3 CPUs, 4 GPUs",
                                   "Motherboard + CPU, 4 RAM slots, mid-range"])
def test_a_lot_with_its_numbers_is_a_listing(title):
    assert scored(title, 100)


def test_a_category_page_of_a_web_shop_is_no_listing():
    for title, link, kept in (("Motherboard CPU combos", "https://shop.example/category/motherboards", False),
                              ("Motherboard CPU", "https://shop.example/collections/combos", False),
                              ("Motherboard CPU", "https://shop.example/collections/combos/products/x", True),
                              ("Motherboard CPU B550", "https://shop.example/p/1", True)):
        assert bool(scored(title, 100, link=link)) == kept, link


def test_reasons_keep_words_that_belong_together():
    def unsaid(what, title):
        said = scored(title, 100, {**PARTS, "what": what})["reasons"]
        return next((r for r in said if r.startswith("The title does not say")), None)
    assert unsaid(PARTS["what"], "Motherboard CPU B550") == "The title does not say: mid-range, 4 RAM slots"
    assert unsaid(PARTS["what"], "Mid range motherboard CPU 4 slots RAM") is None
    assert unsaid("Bureau 3 tiroirs, haut-de-gamme", "Bureau 3 tiroirs") == "The title does not say: haut-de-gamme"
    assert unsaid("Desk 16 GB cards", "Desk cards 16GB") is None      # a size is a size


def test_a_listing_below_the_minimum_price_is_dropped(w):
    brief = {**BRIEF, "minimum": 100.0}
    assert scored("RTX 4060 Ti 16GB", 99.99, brief) is None
    assert scored("RTX 4060 Ti 16GB", 100, brief)["group"] == "match"
    assert scored("RTX 4060 Ti 16GB", None, brief)["group"] == "unpriced"
    for none in ({**BRIEF, "minimum": None}, BRIEF):        # a brief of v1.0.6 has no such field
        assert scored("RTX 4060 Ti 16GB", 5, none)["group"] == "match"


@pytest.mark.parametrize("target", [0, -5, None, "250,100", "250", True, float("nan"), float("inf")])
def test_a_target_that_is_no_positive_number_is_not_run(w, target):
    w.agent(target=target)
    assert w.run() == {"agents": 1, "ran": 0, "skipped": 1, "failed": 0}
    assert not w.asked and not w.docs("results")
    assert w.report()["notes"] == ["Not searched: the target price of the brief is not a positive number. "
                                   "Edit the agent to correct it."]
    assert w.runner().due() == []               # said once in 4 hours, not every 15 minutes


# --- delivery ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("delivery, searched", [
    ("both", ["kijiji", "facebook_marketplace", "shopping", "canadacomputers", "web"]),
    ("pickup", ["kijiji", "facebook_marketplace"]), ("shipped", ["shopping", "canadacomputers", "web"])])
def test_what_each_way_of_delivery_searches(w, in_order, delivery, searched):
    w.answers["web"] = [WEB]
    w.agent(delivery=delivery)
    w.run()
    assert [site for site, _ in w.asked] == searched
    assert len(w.report()["sources"]) == len(searched)          # what is not searched has not failed


def test_what_the_delivery_hides_is_not_used(w):
    """The city, the distance and the sources of a pickup stay in the brief of what is shipped only."""
    w.answers["web"] = [WEB]
    w.agent(delivery="shipped", city="Atlantis", sources=["kijiji", "facebook", "web"])
    w.run()
    assert [site for site, _ in w.asked] == ["web"] and not any("Pickup" in n for n in w.report()["notes"])
    known = agent_format.asked("pickup", BRIEF["sources"]), agent_format.asked("shipped", BRIEF["sources"])
    assert known == (["kijiji", "facebook"], ["shopping", "web"])
    marks = {KEYS.brief_mark(MINE, A, {**BRIEF, "delivery": "shipped", "sources": s}) for s in (["web"], ["kijiji", "web"])}
    assert len(marks) == 1                          # nor is another plan made for it


def test_facebook_is_searched_for_itself_only(w, in_order):
    w.cfg.shopping_sites = ["canadacomputers", "facebook_marketplace"]      # a config from before
    for sources, searched in ((["shopping"], ["shopping", "canadacomputers"]), (["facebook"], ["facebook_marketplace"])):
        w.asked.clear()
        w.agent(sources=sources)
        w.run(4)
        assert [site for site, _ in w.asked] == searched


def test_a_marketplace_listing_has_its_price_and_its_place():
    got = listings.from_ads("facebook_marketplace", saved("facebook")["ads"])
    assert [(r["price"], r["location"]) for r in got] == [
        (1900.0, "Montréal, QC"), (660.0, "Laval, QC"), (630.0, "Longueuil, QC")]
    assert all(places.find(r["location"]) for r in got)
    for snippet in ("CA$1,900 · In stock. Listed in Montréal, QC", "CA$1,900 · Listed 2 weeks ago in Montréal, QC · Used"):
        (web,) = listings.from_web([{"title": "I7 3090 64gb ram Tour Exemple", "snippet": snippet,
                                     "url": "https://www.facebook.com/marketplace/item/1234567890123/"}])
        assert (web["price"], web["location"], web["local"]) == (1900.0, "Montréal, QC", True) and web["key"] == got[0]["key"]
    assert listings._listed_in("Listed for a friend") is listings._listed_in("RTX 3090, Laval") is None


def test_a_system_above_the_ceiling_is_dropped_whatever_the_model_says(think):
    """A system at $1,900, for a target of $600 and bundles up to $1,200."""
    w = think("card")
    w.answers["facebook_marketplace"] = [saved("facebook")]
    w.rig.reply.judge = lambda titles: json.dumps([
        {"n": n, "group": "bundle" if t.startswith("I7") else "match", "price": None, "city": None,
         "reasons": [{"why": "Has a 3090", "words": "3090"}]} for n, t in enumerate(titles)])
    w.agent(what=GPU, target=600.0, minimum=100.0, km=50, sources=["facebook"])
    w.run()
    assert {c["title"]: (c["group"], c["price"]) for c in w.opened("results")} == {
        "RTX 3090 24GB Model A": ("partial", 660.0), "RTX 3090 24GB Model B": ("partial", 630.0)}
    assert not any("distance is not known" in r for c in w.opened("results") for r in c["reasons"])
    assert not any("I7" in t for b in w.judgings() for t in titles_in(b))       # the program drops it before it asks


CARD = listings.Wanted(BRIEF["what"])


@pytest.mark.parametrize("delivery, local, kept", [
    ("both", True, False), ("both", False, True), ("pickup", True, False), ("pickup", False, False),
    ("shipped", True, False), ("shipped", False, True)])
def test_the_distance_is_for_pickup_only(delivery, local, kept):
    far = record("RTX 4060 Ti 16GB", 300, "Vancouver", local, "ca")
    said = listings.score(CARD, {**BRIEF, "delivery": delivery}, far)
    assert bool(said) == kept and (not kept or "Priced in CAD; origin not stated" in said["reasons"])
    near = listings.score(CARD, {**BRIEF, "delivery": delivery}, {**far, "location": "Laval"})
    assert bool(near) == (delivery != ("shipped" if local else "pickup"))


@pytest.mark.parametrize("url, snippet, origin", [
    ("https://shop.example.ca/p/1", "$300.00", "ca"), ("https://shop.example.ca/p/1", "US$300.00", "ca"),
    ("https://shop.example/p/1", "CA$300.00", "ca"), ("https://shop.example/p/1", "$300.00 CAD", "ca"),
    ("https://shop.example/p/1", "US$300.00", "us"), ("https://shop.example/p/1", "$300.00 USD", "us"),
    ("https://shop.example/p/1", "$300.00", None), ("https://shop.example/p/1", "no price", None),
    ("https://shop.example/p/1", "US$300.00 or CA$410.00", None)])
def test_the_origin_is_read_from_the_site_and_the_currency(url, snippet, origin):
    assert listings.from_web([{"title": "x", "url": url, "snippet": snippet}])[0]["origin"] == origin


def test_the_origin_of_an_offer():
    def of(**more):
        return listings.from_offers([{"title": "x", "seller": "eBay", "price": 1.0, "currency": "",
                                      "link": "https://www.google.com/p/1", **more}])[0]["origin"]
    assert (of(currency="CAD"), of(currency="USD"), of(), of(currency="EUR")) == ("ca", "us", None, None)
    assert of(currency="USD", link="https://www.ebay.ca/itm/123456789") == "ca"
    assert of(currency="USD", seller="ebay.ca") == "ca"


CAD, USD = "Priced in CAD; origin not stated", "Priced in USD; origin not stated"


@pytest.mark.parametrize("url, snippet, said", [
    ("https://shop.example/p/1", "CA$300.00", CAD), ("https://shop.example.ca/p/1", "$300.00", CAD), ("https://shop.example/p/1", "US$200.00", USD),
    ("https://shop.example/p/1", "CA$300.00. Ships from Canada", "Ships from Canada"),
    ("https://shop.example/p/1", "CA$300.00, shipped fast from Laval, Canada", "Ships from Canada"),
    ("https://shop.example/p/1", "300 $, expédié du Canada", "Ships from Canada"), ("https://shop.example.ca/p/1", "CA$300.00, ships from the United States", "Ships from the US"),
    ("https://shop.example/p/1", "CA$300.00, ships to Canada", CAD), ("https://shop.example/p/1", "CA$300.00, does not ship from Canada", CAD),
    ("https://shop.example/p/1", "CA$300.00, shipped from us to you", CAD), ("https://shop.example/p/1", "$300.00", None)])
def test_ships_from_is_said_only_if_the_listing_states_it(url, snippet, said):
    (r,) = listings.from_web([{"title": "RTX 4060 Ti 16GB", "url": url, "snippet": snippet}])
    listings.in_cad(r, 1.37)
    reasons, doubts = listings.placed({**BRIEF, "ships_from": "us"}, r)
    assert (reasons, doubts) == (([said], []) if said else ([], ["Doesn't say where it ships from"]))


def test_the_origin_wording_of_an_offer_and_of_a_shop():
    def of(**more):
        (r,) = listings.from_offers([{"title": "RTX 4060 Ti 16GB", "seller": "eBay", "price": 300.0, "currency": "CAD", "link": "https://www.google.com/p/1", **more}])
        return listings.placed(BRIEF, r)[0]
    assert of() == of(currency="", seller="ebay.ca") == of(currency="", link="https://a.ca/1") == of(delivery="Free delivery") == [CAD]
    assert of(delivery="Free delivery, ships from Canada") == of(title="RTX 4060 Ti 16GB, ships from Canada") == ["Ships from Canada"]
    for title, said in (("RTX 4060 Ti", CAD), ("RTX 4060 Ti, ships from Canada", "Ships from Canada")):
        (r,) = listings.from_ads("canadacomputers", [{"title": title, "url": "https://www.canadacomputers.com/en/p/501/x.html", "price": 300}])
        assert listings.placed(BRIEF, r)[0] == [said]


@pytest.mark.parametrize("ships_from, groups_", [
    ("ca", {"ca": "match", "us": None, None: "partial"}), ("us", {"ca": "match", "us": "match", None: "partial"}),
    ("any", {"ca": "match", "us": "match", None: "partial"})])
def test_each_origin_under_each_choice(ships_from, groups_):
    for origin, group in groups_.items():
        said = listings.score(CARD, {**BRIEF, "ships_from": ships_from}, record("RTX 4060 Ti 16GB", 300, None, False, origin))
        assert (said and said["group"]) == group, origin
        assert (said and "Doesn't say where it ships from" in said["reasons"] or False) == (origin is None)


# --- the city ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("city, metro", [("Longueuil", "city-of-montreal"), ("Laval", "city-of-montreal"),
                                         ("Brossard", "city-of-montreal"), ("Mississauga", "city-of-toronto"),
                                         ("Gatineau", "ottawa")])
def test_a_suburb_is_searched_through_its_metro(w, city, metro):
    w.agent(city=city, sources=["kijiji", "facebook"])
    w.run()
    where = {site: args.get("location") for site, args in w.asked}
    assert where["kijiji"] == metro and where["facebook_marketplace"] == metro.removeprefix("city-of-")


def test_the_distance_is_from_the_suburb():
    def away(city, place):
        said = listings.score(CARD, {**BRIEF, "city": city, "km": 500}, record("RTX 4060 Ti 16GB", 300, place))
        return next((r for r in said["reasons"] if r.startswith(("About", "In "))), None)
    assert away("Longueuil", "longueuil south shore") == "In Longueuil"
    assert away("Brossard", "Longueuil") == "About 8 km away" and away("Brossard", "ville de montreal") == "About 12 km away"
    near = {**BRIEF, "city": "Brossard", "km": 15}
    assert listings.score(CARD, near, record("RTX 4060 Ti 16GB", 300, "Laval")) is None         # 27 km
    assert listings.score(CARD, {**near, "city": "Montréal", "km": 15}, record("RTX 4060 Ti 16GB", 300, "Laval"))


@pytest.mark.parametrize("city, why, note", [
    ("Atlantis", "city not known", "the city of the brief is not known. Edit the agent to choose one."),
    ("Vancouver", "no search for this city", "no search is available near the city of the brief.")])
def test_a_stored_city_that_cannot_be_used_skips_pickup_and_says_why(w, city, why, note):
    w.agent(city=city)
    w.run()
    assert not {"kijiji", "facebook_marketplace"} & {site for site, _ in w.asked}
    errors = {s["source"]: s["error"] for s in w.report()["sources"]}
    assert errors["kijiji"] == errors["Facebook Marketplace"] == why and errors["Canada Computers"] is None
    assert f"Pickup was not searched: {note}" in w.report()["notes"]
    assert w.docs("results")                    # what is shipped is found all the same


# --- the price rules ------------------------------------------------------------------------------------

ROWS = [("item", 99.99, None), ("item", 100.0, "match"), ("item", 400.0, "match"), ("item", 400.01, "partial"),
        ("item", 480.0, "partial"), ("item", 480.01, None), ("pc", 99.99, None), ("pc", 100.0, "bundle"),
        ("pc", 480.01, "bundle"), ("pc", 800.0, "bundle"), ("pc", 800.01, None)]


@pytest.mark.parametrize("what, price, group", ROWS)
def test_every_row_of_the_price_rules(what, price, group):
    brief = {**BRIEF, "minimum": 100.0, "stretch": 20.0}
    r = record("RTX 4060 Ti 16GB" if what == "item" else "Gaming PC RTX 4060 Ti 16GB", price)
    by_words = listings.score(CARD, brief, r)
    by_model = listings.judged(brief, r, "match" if what == "item" else "bundle", ["Fits"])
    assert [x and x["group"] for x in (by_words, by_model)] == [group, group]
    if group == "partial":
        assert by_words["reasons"][0] == by_model["reasons"][0] == f"{listings._money(price - 400)} above the target of $400"


@pytest.mark.parametrize("stretch, price, group", [(0, 400.0, "match"), (0, 400.01, None), (100, 800.0, "partial"),
                                                   (100, 800.01, None), (7.5, 430.0, "partial"), (7.5, 430.01, None)])
def test_the_stretch_is_the_owners(stretch, price, group):
    said = listings.score(CARD, {**BRIEF, "stretch": stretch}, record("RTX 4060 Ti 16GB", price))
    assert (said and said["group"]) == group


def test_the_stretch_may_be_wider_than_the_ceiling():
    brief = {**BRIEF, "multiple": 1.0}
    assert listings.score(CARD, brief, record("RTX 4060 Ti 16GB", 470))["group"] == "partial"
    assert listings.score(CARD, brief, record("Gaming PC RTX 4060 Ti 16GB", 470)) is None


# --- US dollars -----------------------------------------------------------------------------------------

def usd(w, amount, rate=1.37, **brief):
    w.cfg.usd_to_cad = rate
    w.answers["web"] = [[{"title": "RTX 4060 Ti 16GB", "url": "https://shop.example/p/1", "snippet": f"US${amount}"}]]
    if brief:
        w.agent(sources=["web"], ships_from="us", **brief)
    w.run(4)
    return w.opened("results")


def test_a_price_in_us_dollars_is_converted_and_marked(w):
    (got,) = usd(w, "250.00", target=400.0)
    assert (got["price"], got["approx"], got["group"]) == (342.5, True, "match")
    assert "US$250: may add shipping and duties" in got["reasons"]
    assert "At or under the target of $400" in got["reasons"]


@pytest.mark.parametrize("amount, minimum, group", [
    ("200.00", None, "match"), ("200.01", None, "partial"), ("100.00", 200.0, "match"), ("99.99", 200.0, None)])
def test_every_limit_is_on_the_converted_price(w, amount, minimum, group):
    got = usd(w, amount, 2.0, target=400.0, minimum=minimum)
    assert [c["group"] for c in got] == ([group] if group else [])


def test_another_rate_is_no_other_price(w):
    usd(w, "250.00", target=400.0)
    assert len(usd(w, "250.00", 1.30)) == 1
    got = usd(w, "240.00", 1.30)
    assert len(got) == 2 and (got[0]["price"], got[0]["dropped_from"]) == (312.0, 325.0)


def test_a_price_that_a_model_read_is_converted_too():
    r = {"text": "Was US$300.00, now US$250.00, or CA$90.00 a part"}
    listings.set_price(r, 250.0)
    listings.in_cad(r, 1.4)
    assert (r["price"], r["usd"]) == (350.0, 250.0)
    listings.set_price(r, 90.0)
    assert (r["price"], r["usd"]) == (90.0, None)


class Bank:
    """In place of runner/rate.py's read(): the saved answer of 2026-12-30, or what is put in its place."""

    def __init__(self, w, tmp_path):
        w.cfg.cache_dir = str(tmp_path / "rate")
        self.reads, self.answer, w.rate = 0, saved("bankofcanada"), rates.Rate(w.cfg, self)

    def __call__(self):
        self.reads += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


THE_BANKS, THE_CONFIGS = {"rate": 1.4394, "date": "2026-12-29"}, {"rate": 1.37, "date": None}


def test_us_dollars_are_converted_with_the_banks_rate_read_once_a_day(w, tmp_path):
    bank = Bank(w, tmp_path)
    usd(w, 250.0, rate=1.37, target=400.0)
    for _ in range(3):
        w.run(4)
    (got,) = w.opened("results")
    assert (got["price"], got["approx"], got["usd_rate"]) == (359.85, True, THE_BANKS)
    assert all(r["usd"] == THE_BANKS for r in w.opened("runs")) and bank.reads == 1
    bank.answer = {"observations": [{"d": "2026-12-30", "FXUSDCAD": {"v": "1.45"}}]}
    w.run(24)
    assert bank.reads == 2 and w.report()["usd"] == {"rate": 1.45, "date": "2026-12-30"}
    assert len(w.docs("results")) == 1                      # another rate is no other price


@pytest.mark.parametrize("answer", [OSError("no network"), {}, {"observations": []}, [], None,
                                    {"observations": [{"d": "2026-12-29", "FXUSDCAD": {"v": "0"}}]},
                                    {"observations": [{"d": "2027-02-01", "FXUSDCAD": {"v": "1.4"}}]}])
def test_without_the_banks_rate_the_last_one_holds_for_7_days_and_then_the_configs(w, tmp_path, answer, capsys):
    bank = Bank(w, tmp_path)
    at = lambda **later: w.rate.at(NOW + timedelta(**later))
    good, bank.answer = bank.answer, answer
    assert at() == THE_CONFIGS and at(minutes=59) == THE_CONFIGS and bank.reads == 1     # none was ever read
    bank.answer = good
    assert at(minutes=61) == THE_BANKS
    bank.answer = answer
    assert at(days=2) == at(days=7) == THE_BANKS and at(days=8) == THE_CONFIGS          # of the 29th: until January 5
    assert "source=bankofcanada reason=unavailable" in capsys.readouterr().out
    bank.answer = {"observations": [{"d": "2027-01-06", "FXUSDCAD": {"v": "1.41"}}]}
    assert at(days=9) == {"rate": 1.41, "date": "2027-01-06"}


def test_a_rate_that_the_bank_itself_has_not_renewed_is_not_used(w, tmp_path):
    Bank(w, tmp_path)
    assert w.rate.at(NOW + timedelta(days=30)) == THE_CONFIGS


def test_the_rate_is_in_the_config(tmp_path):
    assert config.load(AIUI / "runner" / "config.example.toml").usd_to_cad == config.Config().usd_to_cad == 1.37
    (tmp_path / "c").write_text('project = "p"\nservice_account_file = "f"\nusd_to_cad = 0')
    with pytest.raises(config.Bad, match="above zero"):
        config.load(tmp_path / "c")


# --- shopping_search, whoever sells ---------------------------------------------------

GOOGLE = "https://www.google.com/shopping/product/{}?gl=ca&x=1"
ITEMS = [{"title": "RTX 4060 Ti 16GB", "source": "eBay - someone", "price": "$389.00", "link": GOOGLE.format(1)},
         {"title": "Gigabyte RTX 4060 Ti 16GB", "source": "eBay", "price": "US$250.00",
          "link": "https://www.ebay.ca/itm/123456789012?hash=x"},
         {"title": "RTX 4060 Ti 16GB Ventus", "source": "Best Buy Canada", "price": "$399.00",
          "link": "https://www.bestbuy.ca/p/1"},
         {"title": "RTX 4060 Ti 16GB Eagle", "source": "A Shop Nobody Knows", "price": "$395.00", "link": GOOGLE.format(2)}]


def offers(*rows):
    return [{"title": t, "seller": s, "price": p, "currency": "CAD", "link": GOOGLE.format(n)}
            for n, (t, s, p) in enumerate(rows)]


@pytest.fixture
def serper(monkeypatch, w, tmp_path):
    """serper.dev's two addresses, of which only one is ever asked."""
    import shopping
    import web_search
    fake = type("Reply", (), {"status_code": 200})()
    fake.asked, fake.items, fake.said = [], ITEMS, None

    def post(name, key, body):
        fake.asked.append((name, key, body))
        return type("Reply", (), {"status_code": fake.status_code, "json": lambda self: fake.said or {name: fake.items}})()
    for name, module in (("shopping", shopping), ("organic", web_search)):
        monkeypatch.setattr(module, "_post", lambda key, body, name=name: post(name, key, body))
    (tmp_path / "serper").write_text("a-serper-key\n")
    (tmp_path / "serper").chmod(0o400)
    w.cfg.serper_key_file = str(tmp_path / "serper")
    w.cfg.shopping_sites = []
    w.paid = paid
    w.agent(sources=["shopping"])
    return fake


def test_offers_of_any_seller_are_kept_under_their_name(w, serper, in_order):
    w.run()
    assert serper.asked == [
        ("shopping", "a-serper-key", {"q": "RTX 4060 Ti 16 GB", "gl": "ca"})]
    assert not w.asked                                          # neither through fetch_search
    assert {(c["price"], c["source"], c["group"]) for c in w.opened("results")} == {
        (389.0, "eBay - someone", "match"), (342.5, "eBay", "match"),       # US$250 at 1.37, from ebay.ca
        (399.0, "Best Buy Canada", "match"), (395.0, "A Shop Nobody Knows", "match")}
    assert w.report()["sources"] == [{"source": "shopping", "ok": True, "error": None, "found": 4}]


def test_every_way_a_price_is_written_is_read(w, serper):
    serper.items = saved("prices")["shopping"]
    w.agent(what="RX 7600 XT, RX 7800 XT, RX 9060 XT or RX 7900 GRE", target=1200.0, ships_from="us", sources=["shopping"])
    w.run()
    assert {c["title"].split()[0]: (c["price"], c.get("approx")) for c in w.opened("results")} == {
        "Sapphire": (649.99, None), "XFX": (649.99, None), "Carte": (649.99, None), "Gigabyte": (683.63, True),
        "PowerColor": (1129.98, None)}
    assert all("Priced in CAD; origin not stated" in c["reasons"] for c in w.opened("results") if c["source"] != "eBay")


def test_a_price_with_more_beside_it_is_read_too(w, serper):
    import shopping
    serper.items = saved("prices")["others"]
    got = listings.from_offers(shopping.search("k", "x"))
    assert [r["price"] for r in got] == [649.99, 649.99, 649.99, None, None]     # no monthly price, and no euros
    assert not any(r["usd"] for r in got) and [r["origin"] for r in got] == [None, "ca", "ca", None, None]


@pytest.mark.parametrize("link, snippet, price, usd, origin", [
    ("https://www.bestbuy.ca/p/1", "$649.99", 649.99, None, "ca"), ("https://a.example/p/1", "CA$649.99", 649.99, None, "ca"),
    ("https://a.example/p/1", "649,99 $", 649.99, None, None), ("https://a.example/p/1", "US$499", None, 499.0, "us"),
    ("https://a.example/p/1", "$1,129.98", 1129.98, None, None)])
def test_the_same_prices_in_a_web_result(link, snippet, price, usd, origin):
    (r,) = listings.from_web([{"title": "RX 7600 XT", "url": link, "snippet": snippet}])
    assert (r["price"], r["usd"], r["origin"]) == (price, usd, origin)


def test_an_offer_is_known_when_its_google_link_changes(w, serper):
    w.run()
    serper.items = [{**ITEMS[0], "link": GOOGLE.format(1) + "2"}, *ITEMS[1:]]
    w.run(4)
    assert len(serper.asked) == 2 and len(w.docs("results")) == 4


def test_the_paid_searches_without_a_key_or_refused_are_said(w, serper):
    for status, why in ((401, "refused"), (400, "unavailable"), (429, "rate limited"), (500, "unavailable")):
        serper.status_code = status
        w.run(4)
        assert [s["error"] for s in w.report()["sources"]] == [why]
    for path in ("", "/nowhere/key"):
        w.cfg.serper_key_file = path
        w.run(4)
        assert [s["error"] for s in w.report()["sources"]] == ["no key"]
    assert len(serper.asked) == 4


PAUSED = "Paid searches paused: Serper credits"


@pytest.mark.parametrize("status, said", [
    (400, {"message": "Not enough credits", "statusCode": 400}), (402, None), (403, {"message": "Unauthorized."}), (429, {"error": "Out of credits"})])
def test_out_of_credits_stops_the_paid_searches_for_the_day_and_not_the_free_ones(w, serper, status, said, capsys):
    w.owner(THEM).agent(B, THEM, sources=["shopping"])
    w.agent(sources=["kijiji", "shopping"])
    serper.status_code, serper.said = status, said
    w.run()
    for agent in (A, B):
        assert w.report(agent)["notes"].count(PAUSED) == 1
        assert {s["source"]: s["error"] for s in w.report(agent)["sources"]}["shopping"] == "paused: Serper credits"
    assert len(serper.asked) == 1                               # the other agent did not ask at all
    assert "kijiji" in [site for site, _ in w.asked] and w.docs("results")
    serper.status_code, serper.said, w.asked = 200, None, []
    w.run(4)                                                    # another start of the runner, on the same day
    assert len(serper.asked) == 1 and PAUSED in w.report()["notes"] and "kijiji" in [site for site, _ in w.asked]
    w.run(20)                                                   # the next day
    assert len(serper.asked) == 2 and PAUSED not in w.report()["notes"]
    assert {s["source"]: s["found"] for s in w.report()["sources"]}["shopping"] == 4
    out = capsys.readouterr().out
    assert "source=shopping reason=paused:_Serper_credits" in out and "credits\"" not in out and "Unauthorized" not in out


def test_credits_that_end_in_the_middle_of_a_run_keep_what_was_found(think, in_order):
    w = everywhere(think, sources=["kijiji", "shopping"])
    real, w.cfg.max_paid_searches = w.paid, 4

    def ends(cfg, query):
        found = real(cfg, query)
        if query not in BROAD:
            raise Paused()
        return offers(("A lamp of a shop", "Newegg", 5.0))
    w.paid = ends
    w.run()
    said = w.report()
    assert len(queries(w, "shopping")) == 2 and PAUSED in said["notes"] and not any("further search" in n for n in said["notes"])
    assert next(s for s in said["sources"] if s["source"] == "shopping") == {"source": "shopping", "ok": True, "error": None, "found": 1}
    assert plan_of(w)["at"]["shopping"] == [] and len(queries(w, "kijiji")) > 2      # the item is asked for another time


def test_a_result_of_shopping_that_is_in_the_cache_is_used_while_paused(w, serper):
    w.run()
    w.runner().searcher._cache.pause()
    w.runner().run(A)
    assert len(serper.asked) == 1 and w.report()["sources"][0]["found"] == 4 and PAUSED not in w.report()["notes"]


def test_what_has_no_price_is_set_aside_and_never_counted_as_new(w, serper):
    """Of Amazon as of any other seller."""
    serper.items = [{"title": "RTX 4060 Ti 16GB at Amazon", "source": "Amazon CA", "price": "$389.00", "link": GOOGLE.format(1)},
                    {"title": "RTX 4060 Ti 16GB by the month", "source": "Amazon CA", "price": "$34.99/mo", "link": GOOGLE.format(2)},
                    {"title": "RTX 4060 Ti 16GB no price", "source": "Newegg.ca", "link": "https://www.newegg.ca/p/1"}]
    w.run()
    assert [(c["source"], c["price"], c["group"]) for c in w.opened("results")] == [
        ("Amazon CA", 389.0, "match"), ("Amazon CA", None, "unpriced"), ("Newegg.ca", None, "unpriced")]
    assert sorted(d["unread"] for d in w.docs("results").values()) == [False, False, True]
    assert "Set aside, as the price could not be checked: 2." in w.report()["notes"]
    w.run(4)
    assert len(w.docs("results")) == 3                              # said once
    serper.items[2]["price"] = "$379.00"                            # and now it can be read: a new find
    w.run(4)
    new = w.opened("results")[0]
    assert (new["price"], new["group"], new["dropped_from"], len(w.docs("results"))) == (379.0, "match", None, 4)


def test_a_result_of_amazon_in_the_web_search_needs_a_price_too(w):
    w.answers["web"] = [[{"title": "RTX 4060 Ti 16GB", "url": f"https://www.amazon.ca/dp/{ASIN}", "snippet": "Free delivery."}]]
    w.agent(sources=["web"])
    w.run()
    assert not w.docs("results") and "Left out, as Amazon's result has no price: 1." in w.report()["notes"]


@pytest.mark.parametrize("group", ["match", "partial", "bundle"])
def test_whatever_the_model_says_no_price_is_in_no_group(think, group):
    w = think("card", listings=[{"title": "RTX 4070", "price": None, "group": group, "reasons": [["A 4070", "RTX 4070"]]}])
    w.run()
    assert groups(w) == {"RTX 4070": "unpriced"}


def test_the_same_product_is_one_result_with_the_cheapest_first(w):
    w.cfg.shopping_sites = []
    w.agent(sources=["shopping"])
    w.answers["shopping"] = offers(("RTX 4060 Ti 16GB Eagle", "Newegg", 399.0), ("Eagle RTX 4060Ti 16 GB", "Walmart", 380.0),
                                   ("RTX 4060 Ti 16GB Eagle", "Staples", 399.01), ("RTX 4060 Ti 16GB Ventus", "Newegg", 381.0))
    w.run()
    got = {(c["source"], c["price"]): [r for r in c["reasons"] if r.startswith("also at")] for c in w.opened("results")}
    assert got == {("Walmart", 380.0): ["also at: Newegg ($399)"],      # 380 x 1.05 = 399
                   ("Staples", 399.01): [], ("Newegg", 381.0): []}      # over 5%; another model
    w.run(4)
    assert len(w.docs("results")) == 3
    w.answers["shopping"].pop(1)                    # the cheapest is gone: the others are no news
    w.run(4)
    assert len(w.docs("results")) == 3
    w.answers["shopping"] += offers(("RTX 4060 Ti 16GB Eagle", "Costco", 381.0))
    w.run(4)                                        # a new seller of it, cheaper: the same thing, cheaper
    assert (w.opened("results")[0]["source"], w.opened("results")[0]["dropped_from"]) == ("Costco", 399.0)


def test_ads_for_pickup_are_never_put_together():
    ads = [record("RTX 4060 Ti 16GB", 300), record("RTX 4060 Ti 16GB", 301)]
    assert len(listings.together(ads)) == 2


def test_sellers_nobody_wants_are_left_out(w):
    w.cfg.shopping_sites, w.cfg.excluded_sellers = [], ["Best Buy"]
    w.answers["shopping"] = offers(("RTX 4060 Ti 16GB a1", "Best Buy Canada", 300.0), ("RTX 4060 Ti 16GB b2", "bestbuy.ca", 301.0),
                                   ("RTX 4060 Ti 16GB c3", "Walmart", 302.0), ("RTX 4060 Ti 16GB d4", "eBay - x", 303.0),
                                   ("RTX 4060 Ti 16GB e5", "Newegg", 304.0))
    w.agent(what="RTX 4060 Ti 16 GB\nnot from Walmart or eBay", sources=["shopping"])
    w.run()
    assert [c["source"] for c in w.opened("results")] == ["Newegg"]


@pytest.mark.parametrize("what, names", [
    ("a card\nnot from Best Buy, Walmart or bestbuy.ca. New only", ["best buy", "walmart", "bestbuy ca"]),
    ("a card, not from eBay, no riser", ["ebay"]), ("une carte\npas de chez Walmart", ["walmart"]), ("not a laptop", [])])
def test_not_from_is_read_in_the_brief(what, names):
    assert listings.not_from(what) == names
    assert not {"walmart", "ebay"} & set(listings.Wanted(what).words)


ASIN = "B0C7GQXYZ1"


def test_plain_shopping_has_the_offers_of_amazon_as_of_any_seller(w, serper):
    serper.items = saved("shopping_3090")["shopping"]
    w.cfg.shopping_sites = ["amazon_ca", "ebay_ca"]             # nor are its pages searched if the config names it
    w.agent(sources=["shopping"], what="RTX 3090", target=4000.0)
    w.run()
    assert not w.asked and [body for *_, body in serper.asked] == [{"q": "RTX 3090", "gl": "ca"}]      # no word of Amazon
    assert w.report()["sources"] == [{"source": "shopping", "ok": True, "error": None, "found": 40}]    # all, not the first ten
    its = [c for c in w.opened("results") if c["source"] == "Amazon CA"]
    assert len(its) == 14 and all(c["group"] == "match" and "Priced in CAD; origin not stated" in c["reasons"] for c in its)
    assert 3129.99 in {c["price"] for c in its}


def test_every_offer_of_a_real_answer_is_found_before_any_filter(w, serper, capsys):
    """40 offers of 13 sellers. Three have the seller and title of another, at other prices, and took its place: 37."""
    import shopping
    serper.items = saved("shopping_gpu16")["shopping"]
    assert len(serper.items) == 40
    w.agent(sources=["shopping"], what="GPU 16GB", target=600.0)
    w.run()
    assert w.report()["sources"] == [{"source": "shopping", "ok": True, "error": None, "found": 40}]
    funnel = w.report()["funnel"]
    assert funnel["found"] == sum(funnel["counts"].values()) == 40
    assert re.search(r"searched .*source=shopping .*found=40 ", capsys.readouterr().out)
    assert len(shopping.search("key", "x")) == shopping.MAX_RESULTS == 10       # a chat has its own number


def test_of_two_offers_of_one_name_the_cheaper_is_kept_and_the_other_counted(w, serper):
    offer = {"title": "RTX 4060 Ti 16GB", "source": "Amazon CA", "link": "https://www.google.com/search?ibp=oshop&prds=1"}
    serper.items = [{**offer, "price": p} for p in ("$410.00", "$350.00", "$380.00")]
    w.agent(sources=["shopping"])
    w.run()
    assert [c["price"] for c in w.opened("results")] == [350.0]
    assert w.report()["funnel"]["counts"] == {"duplicate": 2, "match": 1}
    w.run(5)                                    # and is known the next time
    assert len(w.docs("results")) == 1


def test_an_offer_without_a_link_is_an_offer(w, serper):
    serper.items = [{"title": "RTX 4060 Ti 16GB", "source": "Memory Express", "price": "$350.00"},
                    {"title": "RTX 4060 Ti 16GB OC", "price": "$360.00", "link": "javascript:x"}]
    w.agent(sources=["shopping"])
    w.run()
    assert w.report()["sources"][0]["found"] == 2
    assert {(c["source"], c["link"]) for c in w.opened("results")} == {("Memory Express", ""), ("Shopping search", "")}


def test_amazon_can_be_left_out_like_any_seller(w, serper):
    serper.items = saved("shopping_3090")["shopping"]
    w.agent(sources=["shopping"], what="RTX 3090\nnot from Amazon", target=4000.0)
    w.run()
    assert len(w.docs("results")) == 26 and w.report()["funnel"]["counts"]["seller"] == 14


def test_no_web_search_is_ever_paid_for(w, serper, in_order):
    """One restricted to amazon.ca, a real one, had a price on none of its 10 results."""
    w.cfg.max_paid_searches = 9
    w.agent(sources=["shopping"], ships_from="us")
    w.run()
    assert serper.asked and {name for name, *_ in serper.asked} == {"shopping"} and not any("site:" in b["q"] for *_, b in serper.asked)
    code = "".join((AIUI / "runner" / f).read_text() for f in ("search.py", "deal_finder.py", "hunt.py", "listings.py", "install.sh"))
    assert "web_search_serper" not in code and "web_search.py" not in code


def test_the_config_names_only_the_shops_whose_pages_are_searched():
    example = config.load(AIUI / "runner" / "config.example.toml")
    assert config.Config().shopping_sites == example.shopping_sites == ["canadacomputers"]
    assert config.Config().excluded_sellers == example.excluded_sellers == []


def test_a_config_from_before_goes_on_working(w):
    w.cfg.shopping_sites, w.answers["web"] = ["canadacomputers", "ebay_ca", "facebook_marketplace"], [WEB]
    w.run()
    assert "ebay_ca" not in [site for site, _ in w.asked] and len(w.asked) == 5


# --- a run -----------------------------------------------------------------------------------------

def test_a_run_from_the_saved_answers(w):
    assert w.run() == {"agents": 1, "ran": 1, "skipped": 0, "failed": 0}
    got = {(c["group"], c["price"], c["source"]) for c in w.opened("results")}
    assert got == {("match", 380.0, "Kijiji"), ("bundle", 720.0, "Kijiji"), ("partial", 340.0, "Kijiji"),
                   ("unpriced", None, "Kijiji"), ("match", 399.99, "Canada Computers"),
                   ("partial", 369.0, "Canada Computers")}
    assert sorted(d["unread"] for d in w.docs("results").values()) == [False, *[True] * 5]
    assert all(d["owner"] == MINE for d in w.docs("results").values())      # rule 7
    assert all(set(c) == {"group", "title", "price", "source", "reasons", "link", "first_seen", "dropped_from", "prints", "item"}
               and c["first_seen"] == "2026-12-29" and c["reasons"] for c in w.opened("results"))
    assert w.opened("results")[0]["group"] == "match"
    assert "4060" not in stored(w) and ME not in repr(w.fs.docs)


def test_new_seen_and_a_lower_price(w):
    w.run()
    first = len(w.docs("results"))
    w.run(4)
    assert len(w.docs("results")) == first and len(w.docs("runs")) == 2         # seen: nothing
    ad = w.answers["kijiji"][0]["ads"][0]
    ad["price"] = 390.0
    w.run(4)
    assert len(w.docs("results")) == first                                      # dearer: nothing
    ad["price"] = 350.0
    w.run(4)
    fresh = w.opened("results")[0]
    assert len(w.docs("results")) == first + 1
    assert (fresh["price"], fresh["dropped_from"], fresh["first_seen"]) == (350.0, 390.0, None)


def test_the_memory_is_a_keyed_fingerprint(w):
    w.run()
    assert KEYS.fingerprint(MINE, A, "kijiji", "1900000001") in w.docs("memory")
    assert w.docs("memory")[KEYS.fingerprint(MINE, A, "kijiji", "1900000001")] == {"owner": MINE, "price": 380.0}
    assert all(re.fullmatch("[0-9a-f]{64}", m) for m in w.docs("memory"))


def test_only_agents_whose_last_run_is_four_hours_ago(w):
    w.agent(B, last=NOW - timedelta(hours=3, minutes=59))
    assert w.runner().due() == [A]
    w.agent(B, last=NOW - timedelta(hours=4))
    assert w.runner().due() == [A, B]           # the one that never ran goes first
    w.run()
    assert w.runner().due() == [] and w.runner().due(only=B, now=True) == [B]


# --- the rules of section 8 ---------------------------------------------------------------------

@pytest.mark.parametrize("status", ["paused", "away", "deleting"])
def test_rule_1_only_active_agents_run(w, status):
    w.agent(status=status)
    assert w.run()["agents"] == 0 and not w.asked
    assert w.runner().run(A) == "not active"


def test_rule_1_the_status_is_read_again_before_writing(w):
    for change in ({"status": "paused"}, {"status": "deleting"}, {"brief": KEYS.seal_brief(MINE, A, BRIEF)}):
        w.agent()
        w.on_search = lambda change=change: w.fs.docs["aiui_agents"][A].update(change)
        assert w.run(4)["skipped"] == 1
        assert not w.docs("results") and not w.docs("runs") and not w.docs("memory")
    w.on_search = lambda: w.fs.docs["aiui_agents"].pop(A, None)
    w.agent()
    assert w.run(4)["skipped"] == 1 and A not in w.fs.docs["aiui_agents"]


def test_rule_1_a_change_at_the_last_moment_stops_the_commit(w):
    going = w.runner()
    real = going._state

    def then_paused(agent_id):
        got = real(agent_id)
        if w.asked:
            w.client.collection("aiui_agents").document(A).update({"status": "paused"})
        return got
    going._state = then_paused
    assert going.run(A) == "changed meanwhile"
    assert not w.docs("results") and not w.docs("runs") and not w.docs("memory")


def test_rule_2_no_public_key_no_run(w):
    w.owner(key=False)
    assert w.run()["skipped"] == 1
    assert not w.asked and not w.docs("results") and not w.docs("runs")


def test_rule_3_the_public_key_is_the_one_there_now(w, in_order):
    w.on_search = lambda: w.owner() and setattr(w, "on_search", lambda: None)      # "start over" mid-run
    w.run()
    assert w.opened("results")                  # opened with the new private key
    assert {d["kid"] for d in w.docs("results").values()} == {
        w.fs.docs["users"][MINE]["agent_results_key"]["kid"]}


def test_rule_4_an_agent_whose_owner_is_away_stops(w):
    w.owner(unlocked=NOW - timedelta(days=30, minutes=1))
    assert w.run()["skipped"] == 1 and not w.asked
    assert w.fs.docs["aiui_agents"][A]["status"] == "away" and not w.docs("runs")
    w.owner(unlocked=NOW - timedelta(days=29)).agent()
    assert w.run()["ran"] == 1


def test_rule_5_the_newest_200_results_are_kept(w):
    for n in range(205):
        w.fs.seed(f"aiui_agents/{A}/results", f"{n:032x}", owner=MINE, unread=False, kid="k", sealed=b"x",
                  created_at=(NOW - timedelta(days=1, minutes=n)).isoformat())
    w.run()
    left = w.docs("results")
    assert len(left) == 200 and sum(d["unread"] for d in left.values()) == 5     # and one without a price
    assert f"{193:032x}" in left and f"{194:032x}" not in left


def test_rule_6_a_failed_source_is_named_with_its_reason(w):
    w.answers["web"] = Failed("unavailable")
    w.run()
    said = {s["source"]: (s["ok"], s["error"], s["found"]) for s in w.report()["sources"]}
    assert said == {"kijiji": (True, None, 14), "Canada Computers": (True, None, 4),
                    "shopping": (False, "rate limited", 0),
                    "Facebook Marketplace": (False, "login needed", 0), "web": (False, "unavailable", 0)}
    assert w.docs("results")


def test_rule_6_also_when_every_source_failed(w):
    w.answers = dict.fromkeys(w.answers, Failed("timeout"))
    assert w.run()["ran"] == 1
    assert not w.docs("results") and not any(s["ok"] for s in w.report()["sources"])


def test_a_run_that_breaks_is_not_tried_again_at_once_and_the_others_go_on(w, capsys):
    w.agent(B, last=NOW - timedelta(hours=9))
    w.answers["kijiji"] = ValueError("Zanzibar")
    w.fs.docs["aiui_agents"][B]["brief"] = KEYS.seal_brief(MINE, B, {**BRIEF, "sources": ["web"]})
    assert w.run() == {"agents": 2, "ran": 1, "skipped": 0, "failed": 1}
    assert w.runner().due() == [] and w.docs("runs", B)
    assert "kind=ValueError" in (said := capsys.readouterr().out) and "Zanzibar" not in said


# --- limits, cache, lock -----------------------------------------------------------------------------

def test_the_free_and_the_paid_limit_are_kept_apart_and_said(w):
    w.cfg.max_free_searches, w.cfg.max_paid_searches = 2, 0
    w.run()
    assert sorted(site for site, _ in w.asked) == ["facebook_marketplace", "kijiji"]
    said = w.report()
    assert {"The limit of 2 free searches a run was reached.", "The limit of 0 paid searches a run was reached."} <= set(said["notes"])
    assert sum(s["error"] == "not searched: the search limit of the run was reached"
               for s in said["sources"]) == 3


def test_the_defaults_are_20_free_and_2_paid_searches_and_12_model_calls():
    for cfg in (config.Config(), config.load(AIUI / "runner" / "config.example.toml")):
        assert (cfg.max_free_searches, cfg.max_paid_searches, cfg.max_model_calls) == (20, 2, 12)


@pytest.mark.parametrize("text, free, paid_", [
    ("max_searches = 6", 20, 6), ("max_searches = 6\nmax_paid_searches = 1", 20, 1),
    ("max_searches = 6\nmax_free_searches = 9", 9, 6), ("max_searches = 0", 20, 0), ("", 20, 2)])
def test_a_config_with_the_old_limit_has_it_as_the_paid_one(tmp_path, text, free, paid_):
    (tmp_path / "c.toml").write_text('project = "p"\nservice_account_file = "f"\n' + text)
    cfg = config.load(tmp_path / "c.toml")
    assert (cfg.max_free_searches, cfg.max_paid_searches) == (free, paid_)


def test_the_same_search_is_asked_once_an_hour_for_everybody(w, tmp_path):
    w.owner(THEM).agent(B, THEM, sources=["kijiji"], target=500.0)
    w.fs.docs["aiui_agents"][A]["brief"] = KEYS.seal_brief(MINE, A, {**BRIEF, "sources": ["kijiji"]})
    w.run()
    assert len(w.asked) == 1 and w.docs("results") and w.docs("results", B)
    kept = list((tmp_path / "cache").iterdir())
    assert len(kept) == 1 and b"4060" not in kept[0].read_bytes() and "4060" not in kept[0].name
    assert kept[0].stat().st_mode & 0o077 == 0
    os.utime(kept[0], (NOW.timestamp(),) * 2)
    for minutes, asked in ((59, 1), (61, 2)):
        w.now = NOW + timedelta(minutes=minutes)
        w.runner().run(A)
        assert len(w.asked) == asked


def test_old_searches_are_removed(tmp_path):
    cache = Cache(tmp_path, SECRET)
    cache.put(b"q", [1])
    cache.clean()
    assert cache.get(b"q") == [1]
    cache._clock = lambda: time.time() + 3700
    assert cache.get(b"q") is None
    cache.clean()
    assert not list(tmp_path.iterdir())


def test_a_run_out_of_time_leaves_the_rest_for_the_next(w):
    w.cfg.max_minutes = 0.0
    assert w.run()["agents"] == 0 and w.runner().due() == [A]


def locked_config(tmp_path, monkeypatch, on_connect):
    cfg = tmp_path / "c.toml"
    cfg.write_text(f'project = "p"\nservice_account_file = "none"\ncache_dir = "{tmp_path}/c"\n')
    monkeypatch.setattr(log, "quiet", lambda: None)
    monkeypatch.setattr(command, "connect", on_connect)
    return ["--config", str(cfg)]


def test_two_runs_never_overlap_and_the_second_says_who_has_the_lock(tmp_path, monkeypatch, capsys):
    args = locked_config(tmp_path, monkeypatch, lambda cfg: pytest.fail("it went on without the lock"))
    with lock.hold(tmp_path / "c", 720, lambda: time.time() - 400):
        assert command.main(args) == 0
        said = capsys.readouterr().out
        assert re.fullmatch(rf"\[aiui-agents\] waiting for lock pid={os.getpid()} held_s=40[0-3]\n", said), said
        assert command.main([*args, "--agent", A, "--now"]) == 0
        said = capsys.readouterr().out
        assert re.search(rf"Not run: the runner with pid {os.getpid()} has the lock since \d\d:\d\d:\d\d, for 40[0-3] s\.", said), said
    with lock.hold(tmp_path / "c", 720):
        pass
    assert "cleared" not in capsys.readouterr().out             # one that was given back is nothing to clear


def test_the_lock_of_a_version_before_says_only_that_it_is_held(tmp_path, monkeypatch, capsys):
    args = locked_config(tmp_path, monkeypatch, lambda cfg: pytest.fail("it went on without the lock"))
    (tmp_path / "c").mkdir()
    with open(tmp_path / "c" / "lock", "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        assert command.main([*args, "--agent", A, "--now"]) == 0
    assert capsys.readouterr().out == "[aiui-agents] waiting for lock\nNot run: another runner has the lock.\n"


def test_the_lock_of_a_process_that_is_gone_is_cleared(tmp_path, capsys):
    code = f"import sys; sys.path.insert(0, {str(AIUI)!r}); import os, pathlib, runner.lock as l; " \
           f"h = l.hold(pathlib.Path({str(tmp_path)!r}), 720); h.__enter__(); print(os.getpid(), flush=True); os._exit(1)"
    pid = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30).stdout.strip()
    with lock.hold(tmp_path, 720):
        assert json.loads((tmp_path / "lock").read_text())["pid"] == os.getpid()
    assert re.fullmatch(rf"\[aiui-agents\] lock cleared pid={pid} held_s=\d+ reason=its_process_is_gone\n", capsys.readouterr().out)
    # and though something that it had started still has the file open
    f = open(tmp_path / "lock", "w")
    f.write(json.dumps({"pid": int(pid), "at": time.time()}))
    f.flush()
    fcntl.flock(f, fcntl.LOCK_EX)
    with lock.hold(tmp_path, 720):
        assert json.loads((tmp_path / "lock").read_text())["pid"] == os.getpid()
    assert "reason=its_process_is_gone" in capsys.readouterr().out
    f.close()


def test_a_lock_older_than_any_run_is_cleared(tmp_path, capsys):
    limit = 12 * 60
    with lock.hold(tmp_path, limit, lambda: time.time() - limit - 5 * 60 + 5):
        with pytest.raises(lock.Held):
            lock.hold(tmp_path, limit).__enter__()
    with lock.hold(tmp_path, limit, lambda: time.time() - limit - 5 * 60 - 5):
        with lock.hold(tmp_path, limit):
            said = capsys.readouterr().out
            assert f"lock cleared pid={os.getpid()} held_s=1025 reason=older_than_the_time_limit" in said
            with pytest.raises(lock.Held):                      # and is one that holds
                lock.hold(tmp_path, limit).__enter__()


def test_a_start_that_hangs_ends_itself_before_its_lock_is_cleared(monkeypatch, capsys):
    ended = threading.Event()
    monkeypatch.setattr(command.os, "_exit", lambda code: ended.set())
    monkeypatch.setattr(command, "END_S", 0.05)
    command.watch(0.05)
    assert ended.wait(2) and "stopped reason=over_the_time_limit" in capsys.readouterr().out
    monkeypatch.undo()
    assert command.END_S < lock.AFTER_S


# --- the model ------------------------------------------------------------------------------------------

class Rig(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.server.seen.append(("GET", self.path, dict(self.headers), None))
        self._send(200, {"machines": [{"name": "R", "models": self.server.models}], "families": []})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.seen.append(("POST", self.path, dict(self.headers), body))
        reply = self.server.reply
        status, said = reply(body) if callable(reply) else reply
        if status == 200:
            said = {"choices": [{"message": {"content": said}}]}
        self._send(status, said)


@pytest.fixture
def rig(w, tmp_path):
    server = HTTPServer(("127.0.0.1", 0), Rig)
    server.seen, server.models = [], [model("one"), model("two")]
    server.reply = (200, '[{"n": 0, "listing": false, "price": null, "city": null}, '
                         '{"n": 1, "listing": true, "price": 379.0, "city": null}]')
    server.posts = lambda: [s for s in server.seen if s[0] == "POST"]
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    key = tmp_path / "gateway-key"
    key.write_text("a-gateway-key-of-the-tests\n")
    key.chmod(0o400)
    w.cfg.gateway_url = f"http://127.0.0.1:{server.server_port}"
    w.cfg.gateway_key_file, w.cfg.models = str(key), ["R/one", "R/two"]
    w.answers["web"] = [WEB]
    w.agent(sources=["web"])
    yield server
    server.shutdown()
    server.server_close()


def model(name, state="active", restricted=False):
    return {"id": f"R/{name}", "state": state, "restricted": restricted}


def prices(w):
    return {c["price"] for c in w.opened("results")}


def test_a_model_reads_only_what_plain_code_could_not(w, rig):
    w.run()
    assert prices(w) == {389.99, 379.0}
    _, (_, path, head, body) = rig.posts()      # the first is for a plan: this answer is not one
    assert path == "/v1/chat/completions" and body["model"] == "R/one"
    assert head["X-Rig-End-User"] == ME and head["Authorization"] == "Bearer a-gateway-key-of-the-tests"
    assert "389.99" not in body["messages"][1]["content"] and "Zanzibar" not in repr(body)
    assert (w.report()["model"], w.report()["model_calls"], w.report()["notes"]) == ("R/one", 2, [
        "The model's plan could not be used: basic matching this time."])
    w.run(4)
    assert len(rig.posts()) == 3                # what it read is not read again; a plan is asked for
    assert w.report()["model"] == "R/one"       # said also when it was not needed


def test_second_choice_used(w, rig):
    for first in (model("one", "inactive"), model("one", "starting"), model("one", restricted=True),
                  {"id": "R/one", "state": "active"}):          # does not say whether it is
        rig.models[0] = first
        w.agent(sources=["web"])
        w.run(4)
        assert w.report()["model"] == "R/two"
    assert {p[3]["model"] for p in rig.posts()} == {"R/two"}
    assert {(s[0], s[1]) for s in rig.seen} == {("GET", "/catalog"), ("POST", "/v1/chat/completions")}


def test_none_running(w, rig):
    rig.models = [model("one", "inactive"), model("two", restricted=True), model("three")]
    w.run()
    assert not rig.posts() and prices(w) == {389.99}            # plain parsing only
    said = w.report()
    assert said["model"] is None and said["model_calls"] == 0
    assert said["notes"] == ["Read without a model: none running.",
                             "Left out, as no price could be read: 2 web pages."]
    rig.models = [model("one")]
    w.run(4)
    assert prices(w) == {389.99, 379.0}                         # left out, not forgotten


def test_no_models_named(w, rig):
    w.cfg.models = []
    w.run()
    assert not rig.seen and w.report()["model"] is None and prices(w) == {389.99}


def test_without_the_owners_address_no_call_is_made(w, rig):
    w.agent(sources=["web"], account=False)
    w.run()
    assert not rig.posts() and "Read without a model: no address." in w.report()["notes"]


def test_the_model_call_limit_is_kept_and_said(w, rig):
    w.cfg.max_model_calls = 2
    w.answers["web"] = [[{"title": f"RTX 4060 Ti 16GB n{n}", "url": f"https://a.example/{n}", "snippet": ""}
                         for n in range(20)]]
    w.run()
    assert len(rig.posts()) == 2 == w.report()["model_calls"]
    assert "The limit of 2 model calls a run was reached." in w.report()["notes"]


@pytest.mark.parametrize("code, others_too", [("person_daily_tokens", False), ("person_rate_limited", False),
                                              ("app_daily_tokens", True), ("app_rate_limited", True)])
def test_a_daily_limit_stops_the_calls_and_is_said(w, rig, code, others_too):
    w.owner(THEM).agent(B, THEM, sources=["web"], last=NOW - timedelta(hours=5))
    w.agent("c" * 32, sources=["web"], last=NOW - timedelta(hours=6))      # mine too: runs before B
    rig.reply = (429, {"error": {"code": code, "message": "m"}})
    assert w.run()["ran"] == 3
    assert [p[2]["X-Rig-End-User"] for p in rig.posts()] == ([ME] if others_too else [ME, THEM])
    why = "limit of the runner" if others_too else "daily limit of the owner"
    assert any(why in n for n in w.report()["notes"]) and prices(w) == {389.99}


def test_what_a_model_makes_up_is_not_taken():
    texts = ["Card $379.00, was $450.00, Laval", "Nothing"]
    assert checked('<think>[1]</think>[{"n":0,"listing":true,"price":12,"city":"Paris"},'
                   '{"n":1,"listing":"yes","price":5},{"n":7}, 3]', texts) == [
        {"listing": True, "price": None, "city": None}, {"listing": None, "price": None, "city": None}]
    assert checked('[{"n":0,"listing":true,"price":379,"city":"laval"}]', texts)[0] == {
        "listing": True, "price": 379.0, "city": "laval"}
    assert checked("no", texts) == checked(None, texts) == checked("[{]", texts)


# --- a plan of the brief, and what a model says of a listing ------------------------------------------

BRIEFS = saved("briefs")


def kijiji(listings_, first=1):
    return [{"ok": True, "ads": [{"title": x["title"], "price": x["price"], "id": f"19000001{n:02}",
                                  "url": f"https://www.kijiji.ca/v-a/ville-de-montreal/x/19000001{n:02}"}
                                 for n, x in enumerate(listings_, first)]}]


def titles_in(body):
    """The first line of each listing that the model was given."""
    return re.findall(r"^\[\d+\]\n(.*)$", body["messages"][1]["content"], re.M)


def is_plan(body):
    return body["messages"][0]["content"].startswith("You turn what a person wants to buy into a plan")


class Model:
    """Answers as the fixture says; `plan` and `judge` can be put in its place."""

    def __init__(self, case):
        self.case, self.plan, self.judge = case, None, None

    def answer(self, titles):
        its = {x["title"]: x for x in self.case["listings"]}
        return [{"n": n, "group": its[t]["group"], "price": None, "city": None,
                 "reasons": [{"why": a, "words": b} for a, b in its[t]["reasons"]]} for n, t in enumerate(titles)]

    def __call__(self, body):
        if is_plan(body):
            return 200, self.plan if self.plan is not None else json.dumps(self.case["plan"])
        titles = titles_in(body)
        return 200, self.judge(titles) if self.judge else "<think>[hm]</think>" + json.dumps(self.answer(titles))


@pytest.fixture
def think(w, rig):
    """w, with this brief of the fixture, its listings on Kijiji and a model that answers for it."""
    def start(name, **more):
        case = {**BRIEFS[name], **more}
        rig.reply = Model(case)
        w.answers["kijiji"] = kijiji(case["listings"])
        w.agent(what=case["what"], target=case["target"], sources=["kijiji"])
        w.case, w.rig = case, rig
        w.judgings = lambda: [p[3] for p in rig.posts() if not is_plan(p[3])]
        w.plans = lambda: [p[3] for p in rig.posts() if is_plan(p[3])]
        return w
    return start


def groups(w):
    return {c["title"]: c["group"] for c in w.opened("results")}


def plan_of(w, agent=A):
    return KEYS.open_plan(MINE, agent, w.fs.docs["aiui_agents"][agent]["plan"])


@pytest.mark.parametrize("name", list(BRIEFS))
def test_a_brief_about_anything(think, name):
    w = think(name)
    assert w.run()["ran"] == 1
    assert groups(w) == {x["title"]: x["group"] for x in w.case["listings"] if x["group"] != "drop"}
    for c in w.opened("results"):
        why = next(x["reasons"] for x in w.case["listings"] if x["title"] == c["title"])
        assert all(any(r.startswith(a) for r in c["reasons"]) for a, _ in why), c
    said = w.report()
    assert (said["model"], said["model_calls"]) == ("R/one", 2)
    assert len(w.asked) == len(w.case["plan"]["queries"]["kijiji"])
    assert plan_of(w) == {"of": KEYS.brief_mark(MINE, A, {**BRIEF, "what": w.case["what"], "target": w.case["target"], "sources": ["kijiji"]}),
                          "plan": {**w.case["plan"], "broad": [], "prices": {}, "caveats": {}, "queries": {"kijiji": w.case["plan"]["queries"]["kijiji"]}},
                          "basic": None, "at": {"kijiji": w.case["plan"]["queries"]["kijiji"][1:]}}


def test_or_better_is_searched_and_counts(think):
    w = think("card")
    w.run()
    assert "or better" in w.plans()[0]["messages"][0]["content"]
    assert [a["query"] for _, a in w.asked] == ["RTX 4060 Ti", "RTX 4070", "RTX 4080", "RX 7800 XT"]
    got = groups(w)
    assert got["MSI GeForce RTX 4070 Ventus 12GB"] == "match" and got["PC gamer Ryzen 7 RTX 4070 32 Go"] == "bundle"
    assert "Carte graphique RTX 4060 8 Go" not in got           # not the Ti


def test_without_a_model_the_same_brief_finds_less(think):
    w = think("card")
    w.rig.models = []
    w.run()
    assert not w.rig.posts() and [a["query"] for _, a in w.asked] == ["graphic card 4060 ti"]
    assert groups(w) == {"Gigabyte RTX 4060 Ti Eagle": "partial"}
    assert w.report()["notes"] == ["Read without a model: none running."]
    assert plan_of(w)["plan"] is None and plan_of(w)["basic"] == "none running"
    w.rig.models = [model("one")]
    w.run(4)                            # what the words of the brief did not find was not marked as seen
    assert groups(w)["MSI GeForce RTX 4070 Ventus 12GB"] == "match" and plan_of(w)["basic"] is None


def test_a_plan_is_made_once_for_each_brief(think):
    w = think("card")
    for _ in range(3):
        w.run(4)
    assert len(w.plans()) == 1 and w.plans()[0]["messages"][1]["content"].endswith("\n" + w.case["what"])
    again = {**BRIEF, "what": w.case["what"], "sources": ["kijiji"], "km": 45}
    w.fs.docs["aiui_agents"][A]["brief"] = KEYS.seal_brief(MINE, A, again)          # another distance: the plan holds
    w.run(4)
    assert len(w.plans()) == 1
    for n, more in enumerate(({"what": "a 4070, not a 4060 ti"}, {"target": 300.0}, {"stretch": 10.0},
                              {"delivery": "pickup"}, {"minimum": 50.0}), 2):       # what the model is told
        again.update(more)
        w.fs.docs["aiui_agents"][A]["brief"] = KEYS.seal_brief(MINE, A, again)
        w.run(4)
        assert len(w.plans()) == n, more


def test_the_model_is_told_the_delivery_and_the_limits_and_not_the_city(think):
    w = think("card")
    w.agent(what=w.case["what"], target=400.0, minimum=50.0, stretch=10.0, ships_from="us", sources=["kijiji"])
    w.run()
    told = {"delivery": "Pickup or shipped", "ships_from": "Canada or US", "minimum": 50.0, "target": 400.0,
            "single_item_up_to": 440.0, "bundle_up_to": 800.0}
    plan, judging = (p["messages"][1]["content"] for p in (w.plans()[0], w.judgings()[0]))
    assert json.loads(plan.split("\n")[0]) == json.loads(judging.split("\n")[1]) == told
    assert "[1]\nMSI GeForce RTX 4070 Ventus 12GB\nPrice: 390.00 CAD" in judging
    assert "Montr" not in plan + judging


def test_after_an_edit_what_was_dropped_is_looked_at_again(think):
    w = think("card")
    w.run()
    assert "Carte graphique RTX 4060 8 Go" not in groups(w)
    before = len(w.docs("results"))
    case = json.loads(json.dumps(w.case))
    case["listings"][2].update(group="match", reasons=[["A 4060, as asked", "RTX 4060"]])
    w.rig.reply = Model({**case, "plan": {**case["plan"], "items": ["RTX 4060"]}})
    w.fs.docs["aiui_agents"][A]["brief"] = KEYS.seal_brief(
        MINE, A, {**BRIEF, "what": "a 4060", "sources": ["kijiji"]})
    w.run(4)
    assert groups(w)["Carte graphique RTX 4060 8 Go"] == "match"
    assert len(w.docs("results")) == before + 1                 # what was shown is not shown twice
    assert titles_in(w.judgings()[-1]) == ["Carte graphique RTX 4060 8 Go", "Support pour carte graphique RTX 4070"]


def test_a_seen_listing_is_never_judged_again(think):
    w = think("bike")
    for _ in range(3):
        w.run(4)
    assert len(w.judgings()) == 1 and len(w.docs("results")) == 4
    w.answers["kijiji"][0]["ads"][0]["price"] = 1300.0          # cheaper: said again, from what was said of it
    w.answers["kijiji"][0]["ads"][4]["price"] = 10.0            # and what was dropped stays so
    w.run(4)
    assert len(w.judgings()) == 1 and len(w.docs("results")) == 5
    new = w.opened("results")[0]
    assert (new["price"], new["dropped_from"], new["group"]) == (1300.0, 1450, "match")
    assert "Found to be a match before" in new["reasons"]
    w.answers["kijiji"] = kijiji(w.case["listings"][:1], first=50)      # a new number: a new listing
    w.run(4)
    assert len(w.judgings()) == 2 and len(titles_in(w.judgings()[1])) == 1


def test_code_rules_come_first_and_hold_whatever_the_model_says(think):
    ok = [["A road bike", "road bike"]]
    w = think("bike", listings=[
        {"title": "road bike dear", "price": 3001.0, "group": "match", "reasons": ok},
        {"title": "road bike cheap", "price": 99.0, "group": "match", "reasons": ok},
        {"title": "Wanted: road bike", "price": 500.0, "group": "match", "reasons": ok},
        {"title": "We sell road bikes, large selection", "price": 500.0, "group": "match", "reasons": ok},
        {"title": "road bike over the target", "price": 1600.0, "group": "match", "reasons": ok},
        {"title": "road bike, no price", "price": None, "group": "match", "reasons": ok}])
    w.agent(what=w.case["what"], target=1500.0, minimum=100.0, sources=["kijiji"])
    ads = w.answers["kijiji"][0]["ads"]
    ads.append({"title": "road bike far away", "price": 500.0, "id": "1900000199",
                "url": "https://www.kijiji.ca/v-a/city-of-toronto/x/1900000199"})
    w.run()
    assert [titles_in(b) for b in w.judgings()] == [["road bike over the target", "road bike, no price"]]
    said = {c["title"]: (c["group"], c["reasons"][0]) for c in w.opened("results")}
    assert said == {"road bike over the target": ("partial", "$100 above the target of $1,500"),
                    "road bike, no price": ("unpriced", "No price was found")}


def test_the_model_reads_a_price_in_the_same_call(think):
    w = think("bike")
    w.answers["web"] = [[{"title": "Carbon road bike 56cm", "url": "https://bikes.example/p/1",
                          "snippet": "Was $1,800.00, now $1,399.00"},
                         {"title": "Carbon road bike 56cm, model B", "url": "https://bikes.example/p/2",
                          "snippet": "Was $1,800.00, now $1,499.00"}]]
    w.agent(what=w.case["what"], target=1500.0, sources=["web"])
    w.rig.reply.judge = lambda titles: json.dumps([
        {"n": n, "group": "match", "reasons": [{"why": "Carbon", "words": "carbon road bike"}],
         "price": p, "city": None} for n, p in enumerate((1399.0, 12.0))])      # 12 is made up
    w.run()
    assert [(c["title"], c["price"]) for c in w.opened("results")] == [
        ("Carbon road bike 56cm", 1399.0), ("Carbon road bike 56cm, model B", None)]
    assert [c["group"] for c in w.opened("results")] == ["partial", "unpriced"]       # it does not say where it ships from
    assert len(w.judgings()) == 1


@pytest.mark.parametrize("says", ["match", "partial"])
def test_the_model_cannot_keep_what_the_price_rules_drop(think, says):
    case = [{"title": f"RTX 4070 at {p}", "price": p, "group": says, "reasons": [["A 4070", "RTX 4070"]]}
            for p in (99.0, 480.0, 480.01, 700.0, 801.0)]
    w = think("card", listings=case)
    w.agent(what=w.case["what"], target=400.0, minimum=100.0, sources=["kijiji"])
    w.run()
    assert groups(w) == {"RTX 4070 at 480.0": "partial"}
    w.run(4)
    assert len(w.judgings()) == 1 and len(w.docs("results")) == 1


BROKEN = {
    "not JSON": lambda m, t: "I think they are all fine",
    "cut off": lambda m, t: json.dumps(m.answer(t))[:-40],
    "still thinking": lambda m, t: "<think> let me see",
    "an unknown group": lambda m, t: json.dumps([{**x, "group": "great"} for x in m.answer(t)]),
    "a listing it was not given": lambda m, t: json.dumps([*m.answer(t), {**m.answer(t)[0], "n": len(t)}]),
    "the same one twice": lambda m, t: json.dumps([*m.answer(t), m.answer(t)[0]]),
    "no reason": lambda m, t: json.dumps([{**x, "reasons": []} for x in m.answer(t)]),
    "four reasons": lambda m, t: json.dumps([{**x, "reasons": x["reasons"][:1] * 4} for x in m.answer(t)]),
    "reasons as text": lambda m, t: json.dumps([{**x, "reasons": ["good"]} for x in m.answer(t)])}


@pytest.mark.parametrize("name", list(BROKEN))
def test_a_broken_answer_leaves_its_batch_to_plain_code(think, name):
    w = think("card")
    w.rig.reply.judge = lambda titles: BROKEN[name](w.rig.reply, titles)
    w.run()
    assert groups(w) == {"Gigabyte RTX 4060 Ti Eagle": "partial"}       # as without a model
    assert ("Scored by basic matching, as the model's answer for them could not be used: 5 listings."
            in w.report()["notes"])
    w.rig.reply.judge = None
    w.run(4)                                    # what code did not keep gets its turn again
    assert groups(w)["MSI GeForce RTX 4070 Ventus 12GB"] == "match"


def test_only_the_broken_batch_is_left_to_code(think):
    case = [{"title": f"RTX 4070 number {n}", "price": 300.0, "group": "match", "reasons": [["A 4070", "RTX 4070"]]}
            for n in range(15)]
    w = think("card", listings=case)
    w.rig.reply.judge = lambda titles: "no" if len(titles) == 10 else json.dumps(w.rig.reply.answer(titles))
    w.run()
    assert [len(titles_in(b)) for b in w.judgings()] == [10, 5]
    assert set(groups(w)) == {f"RTX 4070 number {n}" for n in range(10, 15)}


def test_a_reason_that_the_listing_does_not_bear_out_is_rejected(think):
    w = think("card")
    texts, plan = ["MSI RTX 4070 12GB"], w.case["plan"]

    def said(*reasons, group="match"):
        return plans.read_judged(json.dumps([{"n": 0, "group": group, "reasons": [
            {"why": a, "words": b} for a, b in reasons]}]), texts, plan)[0]
    good = ("An RTX 4070", "RTX 4070")
    for bad in (("Like new", "like new"), ("It has 16 GB", "RTX 4070"), ("Good", ""), ("Good", "407"),
                ("It has 4080 power", "RTX 4070"), ("It is not 999", "RTX 4070")):
        assert said(good, bad) == {"group": "match", "reasons": ["An RTX 4070"], "price": None, "city": None}
        assert said(bad) is None                                # none is left: plain code scores it
    assert said(("Better than the 4060 Ti asked for", "RTX 4070"))["reasons"] == [
        "Better than the 4060 Ti asked for (“RTX 4070”)"]
    w.rig.reply.judge = lambda titles: json.dumps([
        {**x, "reasons": [{"why": "Sealed box", "words": "sealed box"}]} for x in w.rig.reply.answer(titles)])
    w.run()
    assert groups(w) == {"Gigabyte RTX 4060 Ti Eagle": "partial"}
    assert not any("ealed box" in r for c in w.opened("results") for r in c["reasons"])


@pytest.mark.parametrize("wrong", [
    {"queries": {}}, {"queries": {"kijiji": []}}, {"queries": {"kijiji": "RTX"}}, {"queries": {"kijiji": ["x" * 101]}},
    {"items": []}, {"items": "RTX"}, {"items": [1]}, {"items": [{"price": 5}]}, {"items": [{"name": 5}]}, {"must": None}, {"exclude": [{}]}, {"bundle": None},
    {"bundle": "x" * 201}])
def test_a_plan_that_is_not_of_its_shape_is_not_used(think, wrong):
    w = think("card")
    assert plans.read_plan(json.dumps(w.case["plan"]), ["kijiji"])
    assert plans.read_plan(json.dumps({**w.case["plan"], **wrong}), ["kijiji"]) is None
    w.rig.reply.plan = json.dumps({**w.case["plan"], **wrong})
    w.run()
    assert plan_of(w)["plan"] is None and plan_of(w)["basic"] == "unusable answer" and not w.judgings()
    assert groups(w) == {"Gigabyte RTX 4060 Ti Eagle": "partial"}


def test_at_most_four_queries_and_only_for_the_sources_asked(think):
    many = {**BRIEFS["card"]["plan"], "queries": {"kijiji": [f"q {n}" for n in range(6)], "web": ["x"]}}
    assert plans.read_plan("Here: ```json\n" + json.dumps(many) + "\n```", ["kijiji"])["queries"] == {
        "kijiji": ["q 0", "q 1", "q 2", "q 3"]}
    assert plans.read_plan(json.dumps(many), ["kijiji", "shopping"]) is None


def test_more_queries_than_searches_take_turns(think):
    w = think("card")
    w.cfg.max_free_searches = 2
    for _ in range(4):
        w.run(4)
    # the first query of the plan is the broad one, as this model gave no other
    assert [a["query"] for _, a in w.asked] == ["RTX 4060 Ti", "RTX 4070", "RTX 4060 Ti", "RTX 4080", "RTX 4060 Ti", "RX 7800 XT",
                                                "RTX 4060 Ti", "RTX 4070"]
    assert w.report()["notes"] == ["Items of the plan that no source was asked for by name yet: 2. They come first in the next run. "
                                   "A run makes at most 2 free and 2 paid searches."]
    assert w.report()["sources"] == [{"source": "kijiji", "ok": True, "error": None, "found": 5}]


def test_every_site_is_searched_once_before_any_is_searched_twice(think, in_order):
    w = think("card")
    w.answers["web"] = [[]]
    w.cfg.max_free_searches = 5
    w.agent(what=w.case["what"], target=400.0)
    w.run()
    assert [site for site, _ in w.asked] == ["kijiji", "facebook_marketplace", "shopping", "canadacomputers", "web", "kijiji"]     # Shopping failed


GPU = "im looking for a gpu, it need to be at least 16 gig of VRAM"         # the first real brief
BIKE = "road bike, carbon, 56 cm"


@pytest.mark.parametrize("what, said, kept", [
    (GPU, ["16 GB VRAM", "working and tested", "at least 16GB of memory", "good condition", "8 GB", "NVIDIA", "DDR6"],
     ["16 GB VRAM", "at least 16GB of memory"]),
    (BIKE, ["carbon frame", "size 56 cm", "Shimano 105", "working and tested", "58 cm", "disc brakes", "fully functional"],
     ["carbon frame", "size 56 cm"]),
    (GPU + "\nmust be tested", ["16 GB VRAM", "tested", "working"], ["16 GB VRAM", "tested"]),
    ("vélo de route, cadre en carbone, 56 cm, testé", ["carbon frame", "testé", "56cm", "neuf"], ["carbon frame", "testé", "56cm"])])
def test_a_must_have_is_one_that_the_brief_says(what, said, kept):
    plan = {**BRIEFS["card"]["plan"], "must": said}
    assert plans.read_plan(json.dumps(plan), ["kijiji"], what)["must"] == kept


def test_a_must_have_that_nobody_asked_for_is_neither_shown_nor_judged_by(think):
    w = think("bike")
    w.rig.reply.plan = json.dumps({**w.case["plan"], "must": ["carbon frame", "working and tested"]})
    w.run()
    assert plan_of(w)["plan"]["must"] == ["carbon frame"]
    assert "tested" not in w.judgings()[0]["messages"][1]["content"]
    assert "Never add one that the text does not say" in w.plans()[0]["messages"][0]["content"]


CONDITIONS = ["for parts", "not working", "broken", "as is", "as-is", "pour pièces", "ne fonctionne pas", "brisé", "tel quel",
              "FOR PARTS OR REPAIR", "Pour les pièces", "brisée", "telle quelle", "ne fonctionne plus", "doesn't work"]


@pytest.mark.parametrize("said", CONDITIONS)
def test_what_is_broken_is_left_out_unless_it_is_asked_for(think, said):
    ok = [["What was asked", "road bike"]]
    w = think("bike", listings=[{"title": f"road bike carbon 56 cm, {said}", "price": 500.0, "group": "match", "reasons": ok},
                                {"title": "road bike carbon 56 cm, not broken", "price": 501.0, "group": "match", "reasons": ok}])
    w.run()
    assert [c["price"] for c in w.opened("results")] == [501.0]
    assert len(titles_in(w.judgings()[0])) == 1                     # the model is not asked either
    w.agent(what=f"{BIKE}\n{said} is fine", target=1500.0, sources=["kijiji"])
    w.run(4)
    assert sorted(c["price"] for c in w.opened("results")) == [500.0, 501.0]
    wanted, r = listings.Wanted(BRIEF["what"]), record(f"RTX 4060 Ti 16GB - {said}", 300)      # and without a model
    assert not listings.about(wanted, r) and listings.about(listings.Wanted(f"RTX 4060 Ti 16 GB\n{said} ok"), r)


@pytest.mark.parametrize("text, is_", [
    ("not for parts", False), ("jamais brisé", False), ("rien de brisé, comme neuf", False), ("no broken ones please", False),
    ("Works great. Broken box", True), ("Shop for parts and accessories", False), ("a card, nothing for parts", False),
    ("Basis card", False), ("not a laptop, broken ok", True)])
def test_what_counts_as_broken(text, is_):
    assert listings.broken(text) == is_


GPUS = [{"name": "RTX 5090", "price": 3500}, {"name": "RTX 3090 24GB", "price": 900}, {"name": "RX 7900 GRE 16GB", "price": 620},
        {"name": "RTX 4060 Ti 16GB", "price": 480}, {"name": "RX 7600 XT 16GB", "price": 350}, {"name": "RX 9060 XT 16GB", "price": 460},
        {"name": "Arc A770 16GB", "price": None}]
BIKES = [{"name": "Giant TCR carbon 56", "price": 1400}, {"name": "Cervelo R5 carbon 56", "price": 5200},
         {"name": "Trek Emonda SL carbon 56", "price": 1700}, {"name": "older carbon road bike 56", "price": 700}]
ORDERED = {"gpu": ["RX 7600 XT 16GB", "RX 9060 XT 16GB", "RTX 4060 Ti 16GB", "RX 7900 GRE 16GB", "Arc A770 16GB"],
           "bike": ["older carbon road bike 56", "Giant TCR carbon 56", "Trek Emonda SL carbon 56"]}


def planned(items, *queries, **more):
    return json.dumps({"items": items, "must": [], "exclude": [], "bundle": "", **more,
                       "queries": {t: list(queries) for t in ("kijiji", "shopping", "web")}})


@pytest.mark.parametrize("name, what, target, items, queries, left", [
    ("gpu", GPU, 600.0, GPUS, ["RTX 3090", "RTX 5090 founders", "RX 7600 XT", "16GB graphics card"], ["RX 7600 XT", "16GB graphics card"]),
    ("bike", BIKE, 1500.0, BIKES, ["Cervelo R5 carbon 56", "Trek Emonda SL carbon 56 bike"], ["Trek Emonda SL carbon 56 bike"])])
def test_the_plan_goes_from_the_cheapest_item_to_the_limit_and_no_further(name, what, target, items, queries, left):
    limit = listings.limits({"target": target, "stretch": 20.0, "multiple": 2.0})[0]
    plan = plans.read_plan(planned(items, *queries), ["kijiji"], what, limit)
    assert plans.order(plan) == ORDERED[name]
    assert all(p <= limit for p in plan["prices"].values()) and plan["queries"]["kijiji"] == left
    system, user = plans.ask_plan({**BRIEF, "what": what, "target": target, "stretch": 20.0, "delivery": "both", "ships_from": "ca"})
    for words in ("Start with the cheapest", 'to the last that sells for "single_item_up_to"', "the cheap ones least of all",
                  "Name nothing that usually sells for more", 'up to "bundle_up_to", and nothing above'):
        assert words in system, words
    assert json.loads(user.split("\n")[0])["single_item_up_to"] == limit


def test_an_item_has_what_a_buyer_may_not_expect_beside_it(think):
    p40, long = "Nvidia Tesla P40 24GB", "x" * 101
    items = [{"name": p40, "price": 300, "caveat": " (no display output,\npassive cooling) "}, {"name": "RTX A4000 16GB", "price": 600, "caveat": "workstation card"},
             {"name": "RTX 3090", "price": 700, "caveat": ""}, {"name": "RTX 4080", "price": 710, "caveat": long}, {"name": "RX 6800", "price": 400, "caveat": 5},
             {"name": "Tesla V100", "price": 2000, "caveat": "no display output"}]       # above the limit: not in the plan
    w = everywhere(think, items=items)
    w.run()
    plan = plan_of(w)["plan"]
    assert plan["caveats"] == {p40: "no display output, passive cooling", "RTX A4000 16GB": "workstation card"}
    assert p40 in plan["items"] and p40 in {s["item"] for s in w.report()["searched"]}      # searched for by its name alone
    assert '"caveat"' in w.plans()[0]["messages"][0]["content"] and "passive cooling" not in stored(w)


def test_what_the_owner_names_stays_whatever_it_sells_for():
    items = [{"name": "RTX 4060 Ti", "price": 700}, {"name": "RTX 4070", "price": 800}]
    read = lambda what: plans.read_plan(planned(items, "RTX 4060 Ti"), ["kijiji"], what, 480.0)["items"]
    assert read("a 4060 ti or better") == ["RTX 4060 Ti"]
    assert read("an RTX 4060 Ti or better\nalso RTX 4070") == ["RTX 4060 Ti", "RTX 4070"]
    assert read("a graphics card") == ["RTX 4060 Ti"]           # all are above it: the cheapest


BROAD = ["GPU 16GB", "carte graphique 16 Go"]


def everywhere(think, items=GPUS, **more):
    """A plan with broad queries, and four free sources that answer with one thing that nobody wants."""
    w = think("card")
    w.rig.reply.plan = planned(items, "RTX 4060 Ti 16GB", "RX 7600 XT", "16GB graphics card", broad=BROAD)
    ads = [{"ok": True, "ads": [{"title": "A lamp", "price": 5.0, "id": "7", "url": "https://shop.example/lamp"}]}]
    w.answers.update({"kijiji": ads, "facebook_marketplace": ads, "canadacomputers": ads, "shopping": [],
                      "web": [[{"title": "A lamp", "url": "https://shop.example/lamp", "snippet": "$5.00"}]]})
    w.agent(what=GPU, target=600.0, **more)
    return w


def queries(w, site):
    return [a["query"].split(" for sale")[0] for s, a in w.asked if s == site]


FREE = ("kijiji", "facebook_marketplace", "canadacomputers", "web")


def test_the_broad_queries_come_first_at_every_free_source_in_every_run(think, in_order):
    w = everywhere(think)
    w.cfg.max_free_searches = 10
    for _ in range(3):
        w.asked.clear()
        w.run(4)
        assert {site: queries(w, site)[:2] for site in FREE} == dict.fromkeys(FREE, BROAD)
        assert [q for site, a in w.asked if site in FREE for q in [a["query"].split(" for sale")[0]]][:8] == [
            BROAD[0]] * 4 + [BROAD[1]] * 4                                      # before any item
        assert queries(w, "shopping")[0] == BROAD[0] and BROAD[1] not in queries(w, "shopping")     # what is paid: one of them


def test_the_model_is_asked_for_broad_queries_in_both_languages(think):
    w = everywhere(think)
    w.run()
    assert "one in English and one in French" in w.plans()[0]["messages"][0]["content"]
    assert plan_of(w)["plan"]["broad"] == BROAD
    read = lambda broad: plans.read_plan(planned(GPUS, "RX 7600 XT", broad=broad), ["kijiji"], GPU, 720.0)
    assert read(["a", "b", "c"])["broad"] == ["a", "b"]
    for none in (None, [], "GPU", ["x" * 101], ["RTX 5090 founders"]):          # or what is above the limit
        assert plans.broad(read(none), "kijiji") == ["RX 7600 XT"]


def test_items_are_asked_for_from_the_cheapest_up_and_the_next_run_goes_on(think, in_order):
    w = everywhere(think)
    w.cfg.max_free_searches = 10                # two are left after the broad ones
    a, b, c, d, e, f = ["RX 7600 XT", "RX 9060 XT 16GB", "RTX 4060 Ti 16GB", "RX 7900 GRE 16GB", "Arc A770 16GB", "16GB graphics card"]
    said, left = [], []
    for _ in range(4):
        w.asked.clear()
        w.run(4)
        said.append([(site, a["query"].split(" for sale")[0]) for site, a in w.asked if site in FREE][8:])
        left += [int(re.search(r"by name yet: (\d+)", n)[1]) for n in w.report()["notes"] if "by name yet" in n]
    assert said == [[("kijiji", a), ("facebook_marketplace", b)], [("kijiji", c), ("facebook_marketplace", d)],
                    [("kijiji", e), ("facebook_marketplace", f)], [("facebook_marketplace", a), ("kijiji", b)]]
    assert left == [3, 1]                       # the last query is for no single item


def test_each_source_is_asked_for_each_item_in_time_and_then_from_the_start(think, in_order):
    w = everywhere(think)
    for _ in range(2):                          # 6 at each of 4 sources, 12 a run
        w.run(4)
    of_items = {site: [q for q in queries(w, site) if q not in BROAD] for site in FREE}
    assert all(len(its) == len(set(its)) == 6 for its in of_items.values()), of_items
    w.run(4)
    assert sum(len([q for q in queries(w, site) if q not in BROAD]) for site in FREE) == 36


def test_what_is_paid_goes_on_to_items_with_what_the_broad_query_leaves(think, in_order):
    w = everywhere(think, sources=["shopping"])
    said = []
    for _ in range(2):
        w.asked.clear()
        w.run(4)
        said.append(queries(w, "shopping"))
    assert said == [[BROAD[0], "RX 7600 XT"], [BROAD[0], "RX 9060 XT 16GB"]]
    w.asked.clear()
    w.runner().run(A)                           # at once again: the broad one is in the cache, and costs nothing
    assert queries(w, "shopping") == ["RTX 4060 Ti 16GB", "RX 7900 GRE 16GB"]
    w.cfg.max_paid_searches = 1
    w.asked.clear()
    w.run(4)
    assert queries(w, "shopping") == BROAD[:1]


REAL = [{"name": n, "price": p, "caveat": c} for n, p, c in (       # as the plan of the first real GPU agent has them
    ("Nvidia Tesla P40 24GB", 280, "no display output, passive cooling"), ("Intel Arc A770 16GB", 300, ""), ("Nvidia Tesla P100 16GB", 200, "no display output, passive cooling"),
    ("RX 7600 XT 16GB", 380, ""), ("RTX 4060 Ti 16GB", 480, ""), ("RTX 3090 24GB", 700, "needs a large power supply"), ("RX 6800 16GB", 400, ""))]


@pytest.mark.parametrize("answer, limit", [("offers", 2), ("nothing", 2), ("fails", 2), ("offers", 1), ("offers", 0), ("nothing", 3)])
def test_a_run_never_makes_more_paid_calls_than_its_limit(think, serper, w, answer, limit):
    """Counted where serper.dev is asked, over runs that begin within the hour, with broad queries and what finds nothing."""
    w = everywhere(think, items=REAL)
    w.paid, w.cfg.max_paid_searches = paid, limit
    serper.items = [] if answer == "nothing" else ITEMS
    serper.status_code = 500 if answer == "fails" else 200
    for _ in range(5):
        serper.asked.clear()
        w.now += timedelta(minutes=24)
        w.runner().run(A)
        shown = [s for s in w.report()["searched"] if s["source"] == "shopping"]
        assert len(serper.asked) <= limit
        assert len(serper.asked) == (1 if answer == "fails" else limit)     # one that failed is not asked again
        assert answer == "fails" or len(shown) >= len(serper.asked)


def test_three_shopping_searches_on_the_card_may_be_two_paid_ones_and_one_from_the_cache(think, serper, w, in_order, capsys):
    """The run of 2026-12-30, 8:50: "searches=22 cached=2", and GPU 16GB, A770 and P40 on the card."""
    w = everywhere(think, items=REAL)
    w.paid = paid
    w.run()
    first = [b["q"] for *_, b in serper.asked]
    serper.asked.clear()
    capsys.readouterr()
    w.now += timedelta(minutes=48)
    w.runner().run(A)
    assert first[0] == BROAD[0] and len(serper.asked) == 2 and BROAD[0] not in [b["q"] for *_, b in serper.asked]
    assert [s["query"] for s in w.report()["searched"] if s["source"] == "shopping"] == [BROAD[0], *[b["q"] for *_, b in serper.asked]]
    assert len([1 for _, its in steps(capsys.readouterr().out, "search") if its["source"] == "shopping"]) == 2


@pytest.mark.parametrize("title, item", [
    ("Tesla P40 24GB GPU for AI", REAL[0]["name"]), ("NVIDIA P40 server card", REAL[0]["name"]), ("Tesla P100 16GB", REAL[2]["name"]),
    ("PC gamer RTX 3090, Ryzen 7", REAL[5]["name"]), ("Tesla P4 8GB", None), ("RTX 4060 Ti 8GB", None), ("RTX 4060 16GB", None),
    ("Arc A770 16 Go", REAL[1]["name"]), ("Carte graphique 16 Go", None), ("RX 6800 XT 16GB", None)])
def test_which_item_of_the_plan_a_listing_is(title, item):
    assert plans.named(title, [i["name"] for i in REAL]) == item


def test_an_item_without_a_model_is_told_by_its_words():
    assert plans.named("Vélo Giant TCR carbon 56", ["older carbon road bike 56", "Giant TCR carbon 56"]) == "Giant TCR carbon 56"
    assert plans.named("Vélo", ["older carbon road bike 56"]) is None


def test_each_result_has_the_caveat_of_the_item_that_it_is(think):
    w = everywhere(think, items=REAL, sources=["kijiji"])
    w.rig.reply.judge = everything
    w.answers["kijiji"] = kijiji([{"title": "Tesla P40 24GB", "price": 300}, {"title": "RX 7600 XT 16GB", "price": 350},
                                  {"title": "PC with RTX 3090 24GB", "price": 700}])
    w.run()
    assert {c["title"]: c.get("caveat") for c in w.opened("results")} == {
        "Tesla P40 24GB": "no display output, passive cooling", "RX 7600 XT 16GB": None, "PC with RTX 3090 24GB": "needs a large power supply"}
    assert "passive" not in stored(w)


FIFTEEN = [{"name": f"RTX {n}000 16GB", "price": 100.0 + 40 * n} for n in range(1, 16)]


def test_the_plan_of_the_first_real_agent_is_covered_in_two_runs(think):
    """15 items and 6 sources, of which Amazon is now in Shopping search, with the limits as they are."""
    w = everywhere(think, items=FIFTEEN)
    w.run()
    assert len(plan_of(w)["plan"]["items"]) == 15 and len(w.report()["sources"]) == 5
    assert any("by name yet: 3." in n for n in w.report()["notes"])
    w.run(4)
    assert not any("by name yet" in n for n in w.report()["notes"])
    asked = {q for site in FREE for q in queries(w, site)}
    assert {i["name"] for i in FIFTEEN} <= asked
    assert sum(site in FREE for site, _ in w.asked) == 40 and sum(site not in FREE for site, _ in w.asked) == 4


def test_a_search_that_failed_is_not_counted_as_made(think, in_order):
    w = everywhere(think, sources=["kijiji", "facebook"])
    w.cfg.max_free_searches = 6
    real = w.ask

    def ask(url, server, tool, args, timeout):
        found = real(url, server, tool, args, timeout)
        if args["site"] == "facebook_marketplace" and args["query"] not in BROAD:
            raise Failed("timeout")
        return found
    w.ask = ask
    for _ in range(2):
        w.run(4)
        assert "Facebook Marketplace: a further search failed, timeout." in w.report()["notes"]
    # the item that failed there goes to the other source first, and is not done at this one
    assert [[q for q in queries(w, site) if q not in BROAD] for site in FREE[:2]] == [
        ["RX 7600 XT", "RX 9060 XT 16GB"], ["RX 9060 XT 16GB", "RTX 4060 Ti 16GB"]]
    assert plan_of(w)["at"]["facebook_marketplace"] == []
    w.answers["facebook_marketplace"] = Failed("login needed")      # and at the first search: not again in that run
    w.asked.clear()
    w.run(4)
    assert len(queries(w, "facebook_marketplace")) == 1 and "Facebook Marketplace" not in {s["source"] for s in w.report()["searched"]}


def test_what_was_searched_is_sealed_for_the_owner_and_never_logged(think, capsys, in_order):
    w = everywhere(think)
    w.run()
    said = w.report()
    assert said["searched"][:2] == [{"source": "kijiji", "query": "GPU 16GB", "item": None},
                                    {"source": "Facebook Marketplace", "query": "GPU 16GB", "item": None}]
    assert {"source": "kijiji", "query": "RX 7600 XT", "item": "RX 7600 XT 16GB"} in said["searched"]
    assert {s["source"] for s in said["searched"]} == {"kijiji", "Facebook Marketplace", "shopping", "Canada Computers", "web"}
    assert said["order"][0] == {"item": "RX 7600 XT 16GB", "price": 350.0} and said["order"][-1] == {"item": "Arc A770 16GB", "price": None}
    (run,) = w.docs("runs").values()
    assert set(run) == {"owner", "created_at", "kid", "sealed"}
    with pytest.raises(Exception):
        SealedBox(PrivateKey.generate()).decrypt(run["sealed"])         # nobody else's key
    out = capsys.readouterr()
    for word in ("7600", "9060", "350.0", "graphi"):
        assert word not in out.out + out.err + stored(w), word


class Slow:
    """In place of w.ask: each search takes its time, and how many there were at once is counted."""

    def __init__(self, w, takes):
        self.real, self.takes, self.lock = w.ask, takes, threading.Lock()
        self.now, self.most, self.timeouts = {}, {}, []

    def __call__(self, url, server, tool, args, timeout):
        site = "web" if tool == "web_search" else args["site"]
        with self.lock:
            self.timeouts.append(timeout)
            self.now[site] = self.now.get(site, 0) + 1
            for name, many in ((site, self.now[site]), ("all", sum(self.now.values()))):
                self.most[name] = max(self.most.get(name, 0), many)
        time.sleep(min(self.takes, timeout or 9))
        with self.lock:
            self.now[site] -= 1
        if timeout and self.takes > timeout:
            raise Failed("timeout")
        return self.real(url, server, tool, args, timeout)


def test_at_most_four_searches_at_once_and_two_at_a_site(think):
    w = everywhere(think, items=FIFTEEN)
    w.ask = slow = Slow(w, 0.05)
    w.run()
    assert slow.most.pop("all") == 4 and max(slow.most.values()) <= 2, slow.most
    assert len(w.asked) == 22 and not slow.now.get("kijiji")
    w = everywhere(think, items=FIFTEEN, sources=["kijiji"])
    w.ask = slow = Slow(w, 0.02)
    w.run(4)
    assert slow.most == {"kijiji": 2, "all": 2}
    w = everywhere(think, items=FIFTEEN, sources=["kijiji", "facebook"])
    w.ask = slow = Slow(w, 0.02)
    w.run(4)
    assert slow.most == {"kijiji": 2, "facebook_marketplace": 2, "all": 4}


def test_a_run_of_20_slow_searches_ends_within_its_time(think):
    """In small: 0.15 s for each of 22 searches is 3.3 s one after the other, and the run has 2."""
    w = everywhere(think, items=FIFTEEN)
    w.ask = slow = Slow(w, 0.15)
    w.cfg.max_minutes = 2 / 60
    began = time.monotonic()
    w.run()
    assert time.monotonic() - began < 2 and len(w.asked) == 22
    assert not any("time limit" in n for n in w.report()["notes"])
    assert all(0 < t <= 2 for t in slow.timeouts if t)              # none may go on after the end of the run
    w.cfg.max_minutes = 12.0
    slow.timeouts.clear()
    w.run(4)
    assert {t for t in slow.timeouts if t} == {w.cfg.search_timeout_s} == {75.0}


def test_a_search_never_outlives_the_run(think):
    w = everywhere(think, sources=["kijiji"])
    w.ask, w.cfg.max_minutes = Slow(w, 5), 0.3 / 60
    began = time.monotonic()
    w.run()
    assert time.monotonic() - began < 2 and w.report()["sources"][0]["error"] == "not searched: out of time"


def test_an_error_nobody_foresaw_in_one_of_the_searches_ends_the_run(think, capsys):
    w = everywhere(think)
    w.answers["canadacomputers"] = ValueError("Zanzibar")
    assert w.run()["failed"] == 1 and not w.docs("runs")
    assert "Zanzibar" not in capsys.readouterr().out


@pytest.mark.parametrize("query, item, simple", [
    ("Tesla P40 24GB", "Nvidia Tesla P40 24GB", "Tesla P40"), ("GPU 16GB", None, "GPU"), ("carte graphique 16 Go", None, "carte graphique"),
    ("x", "RTX 3090 24G", "RTX 3090"), ("x", "AMD Radeon RX 7600 XT 16GB VRAM", "RX 7600 XT"), ("x", "Giant TCR carbon 56", "TCR carbon 56"),
    ("x", "Ryzen 7 5800X", "Ryzen 7 5800X"), ("RTX 4090", None, "RTX 4090"), ("road bike", None, "road bike"), ("Nvidia 3090", None, "Nvidia 3090"),
    ("16GB", None, "")])
def test_a_simpler_wording_has_no_brand_and_no_memory_size(query, item, simple):
    assert hunt.simpler(query, item) == simple


def test_a_free_search_that_finds_nothing_is_tried_once_more(think, in_order):
    """The first real run: Kijiji gave 0. It stays empty here, whatever it is asked."""
    w = everywhere(think, items=[{"name": "Nvidia Tesla P40 24GB", "price": 300}, {"name": "RTX 3090", "price": 700}], sources=["kijiji", "shopping"])
    w.cfg.shopping_sites, w.answers["kijiji"] = [], [{"ok": True, "no_results": True, "ads": []}]
    w.run()
    said = [(s["query"], s.get("retry_of")) for s in w.report()["searched"] if s["source"] == "kijiji"]
    assert sorted(said, key=str) == sorted([
        ("GPU 16GB", None), ("GPU", "GPU 16GB"), ("carte graphique 16 Go", None), ("carte graphique", "carte graphique 16 Go"),
        ("Nvidia Tesla P40 24GB", None), ("Tesla P40", "Nvidia Tesla P40 24GB"), ("RTX 3090", None),        # nothing simpler is left to ask
        ("RTX 4060 Ti 16GB", None), ("RTX 4060 Ti", "RTX 4060 Ti 16GB"), ("RX 7600 XT", None),
        ("16GB graphics card", None), ("graphics card", "16GB graphics card")], key=str)
    assert queries(w, "shopping") == ["GPU 16GB", "Nvidia Tesla P40 24GB"]     # what is paid is not asked again
    assert {s["source"]: s["ok"] for s in w.report()["sources"]}["kijiji"]


def test_the_second_try_counts_in_the_limit_and_what_it_finds_is_kept(think, in_order):
    w = everywhere(think, sources=["kijiji"])
    w.cfg.max_free_searches, real = 3, w.ask
    w.ask = lambda url, server, tool, args, timeout: real(url, server, tool, args, timeout) if args["query"] == "GPU" else (
        w.asked.append((args["site"], args)) or [{"ok": True, "ads": []}])
    w.run()
    assert queries(w, "kijiji") == ["GPU 16GB", "GPU", "carte graphique 16 Go"]
    assert w.report()["sources"] == [{"source": "kijiji", "ok": True, "error": None, "found": 1}]


def test_a_search_that_failed_is_not_tried_again(think):
    w = everywhere(think, sources=["kijiji"])
    w.answers["kijiji"] = Failed("no listings recognized")          # the page could not be read: nobody knows what it has
    w.run()
    assert not w.report()["searched"] and w.report()["sources"][0]["error"] == "no listings recognized"


def funnel_world(think, **more):
    """One listing at least for each place where one can go, over four sources."""
    ok = lambda title, group: {"title": title, "group": group, "reasons": [["It says so", title]]}
    cards = [ok("RTX 3090 one", "match"), ok("RTX 3090 dear", "match"), ok("PC RTX 3090 full", "bundle"), ok("RTX 3090 half", "partial"),
             ok("GTX 1060", "drop"), ok("GTX 1070 at 800", "drop"), ok("RTX 3090 ask", "match"), ok("RTX 3090 Eagle", "match"), ok("RTX 3090 shop", "match")]
    w = everywhere(think, items=[{"name": "RTX 3090", "price": 600}], **more)
    w.rig.reply.case = {**w.case, "listings": cards}
    price = {"RTX 3090 dear": 730.0, "PC RTX 3090 full": 1100.0, "RTX 3090 half": 650.0, "GTX 1060": 90.0, "GTX 1070 at 800": 800.0, "RTX 3090 ask": None}
    rest = [("RTX 3090 one", 600.0), ("RTX 3090 gone", 1300.0), ("RTX 3090 cheap", 20.0), ("RTX 3090 for parts", 200.0),
            ("RTX 3090 for parts too dear", 2000.0), ("Wanted: RTX 3090", 300.0), ("We sell RTX 3090, large selection", 300.0), *price.items()]
    w.answers["kijiji"] = kijiji([{"title": t, "price": p} for t, p in rest])
    w.answers["kijiji"][0]["ads"].append({"title": "RTX 3090 far", "price": 500.0, "id": "1900000199",
                                          "url": "https://www.kijiji.ca/v-a/city-of-toronto/x/1900000199"})
    w.answers["web"] = [[{"title": "RTX 3090 one", "url": w.answers["kijiji"][0]["ads"][0]["url"], "snippet": "$600"},     # the same ad
                         {"title": "RTX 3090", "url": f"https://www.amazon.ca/dp/{ASIN}", "snippet": "Free delivery."},
                         {"title": "GPUs", "url": "https://shop.example/category/gpus", "snippet": "$300"}]]
    w.answers["shopping"] = offers(("RTX 3090 Eagle", "Newegg", 590.0), ("RTX 3090 Eagle", "Walmart", 600.0), ("RTX 3090 x", "Best Buy", 500.0))
    w.answers["canadacomputers"] = Failed("timeout")
    w.answers["facebook_marketplace"] = [{"ok": True, "ads": []}]
    w.agent(what=GPU + "\nnot from Best Buy", target=600.0, minimum=50.0, **more)
    return w


def test_every_listing_is_counted_once_under_its_first_reason(think, capsys):
    w = funnel_world(think)
    w.run()
    said = w.report()["funnel"]
    assert said.pop("sellers") == [{"seller": "Best Buy", "found": 1, "counts": {"seller": 1}}, {"seller": "Newegg", "found": 1, "counts": {"match": 1}},
                                   {"seller": "Walmart", "found": 1, "counts": {"duplicate": 1}}]
    assert said == {"found": 20, "above": 720.0, "below": 50.0, "counts": {
        "shop": 2, "no_price_amazon": 1, "no_price": 1, "above": 3, "below": 1, "outside": 1, "seller": 1, "condition": 1,
        "not_acceptable": 3, "duplicate": 2, "match": 2, "partial": 1, "bundle": 1}}, said
    assert sum(said["counts"].values()) == said["found"] == sum(s["found"] for s in w.report()["sources"])
    kept = [c["group"] for c in w.opened("results")]
    assert {g: kept.count(g) for g in ("match", "partial", "bundle", "unpriced")} == {"match": 2, "partial": 1, "bundle": 1, "unpriced": 1}
    w.run(4)                                    # and what was looked at by then is only seen
    said = w.report()["funnel"]
    assert sum(said["counts"].values()) == said["found"] == 20 and not {"match", "partial", "bundle"} & set(said["counts"])
    assert said["counts"]["seen"] == 10, said
    (logged, _), kept = capsys.readouterr(), stored(w)
    for word in ("funnel", "not_acceptable", "seen", "outside", "duplicate"):       # sealed, and never in the log
        assert word not in logged + kept, word


def test_the_line_by_seller_adds_up_to_the_shopping_total(w, serper, capsys):
    serper.items = saved("shopping_gpu16")["shopping"]
    w.answers["kijiji"] = kijiji([{"title": "RTX 5060 Ti 16GB", "price": 500}])
    w.agent(sources=["shopping", "kijiji"], what="RTX 5060 Ti", target=1000.0)      # up to $1,200
    w.run()
    funnel, sources = w.report()["funnel"], {s["source"]: s["found"] for s in w.report()["sources"]}
    sellers = funnel["sellers"]
    assert sources["shopping"] == sum(s["found"] for s in sellers) == 40 and funnel["found"] == sum(sources.values()) > 40
    assert all(s["found"] == sum(s["counts"].values()) for s in sellers)
    assert len(sellers) == 13 and [(s["seller"], s["found"]) for s in sellers[:3]] == [
        ("Amazon CA", 16), ("Canada Computers & Electronics", 8), ("Newegg.ca", 3)]
    assert sellers[2]["counts"] == {"above": 3}
    assert {why for s in sellers for why in s["counts"]} == {"above", "partial"}
    assert "Newegg" not in capsys.readouterr().out and "Newegg" not in stored(w)      # sealed, and not in the log
    w.agent(B, sources=["kijiji"])
    w.run()
    assert "sellers" not in w.report(B)["funnel"]


def test_the_funnel_adds_up_without_a_model_and_beyond_the_limit_of_results(w, monkeypatch):
    import runner.deal_finder as deal_finder
    w.answers["web"] = [WEB]
    w.run()
    said = w.report()["funnel"]
    assert sum(said["counts"].values()) == said["found"] == 21 and said["counts"]["no_price_web"] == 2, said
    w.agent(what="RTX 4060 Ti", sources=["kijiji"])
    w.fs.docs.pop(f"aiui_agents/{A}/memory")
    monkeypatch.setattr(deal_finder, "NEW_MAX", 2)
    w.run(4)
    said = w.report()["funnel"]
    assert sum(said["counts"].values()) == said["found"] == 14 and said["counts"]["later"] > 0
    assert sum(said["counts"].get(g, 0) for g in (*agent_format.GROUPS, "no_price")) == 2


def test_with_one_item_its_name_is_no_query():
    plan = {"items": ["motherboard with a CPU"], "prices": {"motherboard with a CPU": 200.0}, "queries": {"web": ["b", "a"]}}
    assert plans.searches(plan, "web") == [("a", None)] and plans.broad(plan, "web") == ["b"]
    plan = {"items": ["dear", "cheap"], "prices": {"cheap": 10.0, "dear": 90.0}, "queries": {"web": ["dear x", "dear y", "cheap y"]}, "broad": ["all"]}
    assert plans.searches(plan, "web") == [("cheap y", "cheap"), ("dear x", "dear"), ("dear y", "dear")]


def test_also_lines_are_added_to_the_plan(think):
    w = think("card")
    w.agent(what=w.case["what"] + "\nalso RTX 3090, RX 6800 XT or rtx 4070\nAlso: Arc B580", target=400.0, sources=["kijiji"])
    w.run()
    told = json.loads(w.plans()[0]["messages"][1]["content"].split("\n")[0])
    assert told["also"] == ["RTX 3090", "RX 6800 XT", "rtx 4070", "Arc B580"]
    assert plan_of(w)["plan"]["items"] == [*w.case["plan"]["items"], "RTX 3090", "RX 6800 XT", "Arc B580"]
    assert '"RX 6800 XT", "Arc B580"' in w.judgings()[0]["messages"][1]["content"]
    assert plans.also("a card, also good\nalso") == []


@pytest.mark.parametrize("what, part, bundle, shown", [
    ("a 4060 ti or better", True, "a complete system containing one of the acceptable items", "a complete system containing one of the acceptable items"),
    ("a 4060 ti or better", True, "", "a complete system containing one of the acceptable items"),
    ("a road bike", False, "a lot of bikes", "a lot of bikes"), ("a road bike", None, "", ""),
    ("a 4060 ti or better\nno bundles", True, "a gaming PC", ""), ("a 4060 ti, not a bundle", True, "a gaming PC", "")])
def test_the_bundle_of_a_part_is_a_whole_system(what, part, bundle, shown):
    said = {**BRIEFS["card"]["plan"], "bundle": bundle, **({"part": part} if part is not None else {})}
    assert plans.read_plan(json.dumps(said), ["kijiji"], what)["bundle"] == shown


def test_no_bundles_drops_them_whatever_the_model_says(think):
    w = think("card")
    w.agent(what=w.case["what"] + "\nno bundles", target=400.0, sources=["kijiji"])
    w.run()
    assert "PC gamer Ryzen 7 RTX 4070 32 Go" not in groups(w) and "MSI GeForce RTX 4070 Ventus 12GB" in groups(w)
    brief = {**BRIEF, "what": "RTX 4060 Ti 16 GB\nno bundles"}
    assert listings.score(listings.Wanted(brief["what"]), brief, record("Gaming PC RTX 4060 Ti 16GB", 300)) is None


def test_the_call_limit_counts_the_plan_and_the_rest_is_scored_by_code(think):
    case = [{"title": f"RTX 4060 Ti number {n}", "price": 300.0, "group": "match", "reasons": [["The card", "RTX 4060 Ti"]]}
            for n in range(35)]
    w = think("card", listings=case)
    w.cfg.max_model_calls = 3
    w.run()
    assert len(w.plans()) == 1 and [len(titles_in(b)) for b in w.judgings()] == [10, 10]
    said = w.report()
    assert said["model_calls"] == 3 and said["notes"] == [
        "The limit of 3 model calls a run was reached.",
        "Scored by basic matching, as the model was not asked: 15 listings."]
    assert sorted(groups(w).values()) == ["match"] * 20 + ["partial"] * 15


def test_no_model_running_later_keeps_the_plan_and_uses_the_words(think):
    w = think("card")
    w.run()
    w.rig.models, w.asked = [], []
    w.run(4)
    assert [a["query"] for _, a in w.asked] == ["graphic card 4060 ti"]
    assert plan_of(w)["basic"] == "none running" and plan_of(w)["plan"]["items"] == w.case["plan"]["items"]
    w.rig.models = [model("one")]
    w.run(4)
    assert len(w.plans()) == 1 and plan_of(w)["basic"] is None


def test_the_daily_limit_in_the_middle_leaves_the_rest_to_code(think):
    w = think("card")
    real = w.rig.reply
    w.rig.reply = lambda body: real(body) if is_plan(body) else (429, {"error": {"code": "person_daily_tokens"}})
    w.run()
    assert w.report()["notes"] == ["The model stopped: daily limit of the owner.",
                                   "Scored by basic matching, as the model was not asked: 5 listings."]
    assert groups(w) == {"Gigabyte RTX 4060 Ti Eagle": "partial"}


def test_plan_and_verdicts_are_stored_encrypted(think):
    w = think("card")
    w.run()
    said = stored(w)
    for word in ("4070", "4060", "gaming", "drop", "bundle", "match"):
        assert word not in said, word
    memory = w.docs("memory")
    assert len(memory) == 5 and all(set(m) == {"owner", "price", "verdict"} for m in memory.values())
    one, two, *_ = memory
    assert KEYS.open_verdict(MINE, A, one, memory[one]["verdict"])[1] in ("match", "bundle", "partial", "drop")
    with pytest.raises(agent_format.Unreadable):                # not that of another listing
        KEYS.open_verdict(MINE, A, two, memory[one]["verdict"])


# --- a run asked for by hand ---------------------------------------------------------------------------------

def ask(w, agent=A):
    w.fs.docs["aiui_agents"][agent]["run_requested_at"] = w.now.isoformat()


def test_a_requested_agent_runs_at_the_next_start_and_once(w):
    w.run()
    w.now += timedelta(minutes=31)
    assert w.runner().due() == []
    ask(w)
    assert w.runner().due() == [A]
    assert w.run()["ran"] == 1
    assert w.fs.docs["aiui_agents"][A]["run_requested_at"] is None and len(w.docs("runs")) == 2
    assert w.run() == {"agents": 0, "ran": 0, "skipped": 0, "failed": 0}
    assert w.fs.docs["aiui_agents"][A]["last_run_at"] == w.now.isoformat()


def test_a_run_says_how_many_results_it_kept_and_a_broken_one_nothing(w, monkeypatch):
    kept = lambda: w.fs.docs["aiui_agents"][A]["last_run_kept"]         # noqa: E731
    w.run()
    assert kept() == sum(d["unread"] for d in w.docs("results").values()) > 0
    w.run(5)
    assert kept() == 0                          # all of it seen before
    monkeypatch.setattr(type(w.runner()), "run", lambda *a: 1 / 0)
    w.now += timedelta(hours=5)
    w.runner().run_all()
    assert kept() is None


def test_two_starts_never_run_the_same_request_twice(w, in_order):
    w.run()
    w.now += timedelta(minutes=31)
    ask(w)
    one, two = w.runner(), w.runner()
    ids = [one.due(), two.due()]                    # both saw the request
    assert ids == [[A], [A]]
    during = []
    w.on_search = lambda: during.append(two.run_all(ids=ids[1])) if not during else None
    before = len(w.asked)
    assert one.run_all(ids=ids[0])["ran"] == 1
    assert during == [{"agents": 1, "ran": 0, "skipped": 1, "failed": 0}]       # while the first runs
    assert two.run_all(ids=ids[1])["skipped"] == 1                              # and after it
    assert len(w.docs("runs")) == 2 and len(w.asked) - before <= 6


def test_two_starts_at_the_same_moment(w):
    w.run()
    w.now += timedelta(minutes=31)
    ask(w)
    one, two = w.runner(), w.runner()
    real, done = one._state, []

    def state(agent_id):                            # the other runs it between the read and the claim
        got = real(agent_id)
        if not done:
            done.append(two.run_all(ids=[A]))
        return got
    one._state = state
    assert one.run_all(ids=[A])["skipped"] == 1 and done[0]["ran"] == 1 and len(w.docs("runs")) == 2


def test_a_run_that_breaks_uses_up_its_request(w):
    ask(w)
    w.answers["kijiji"] = ValueError("x")
    assert w.run()["failed"] == 1 and w.runner().due() == []


def test_a_paused_agent_is_not_run_though_it_was_asked(w):
    w.agent(status="paused")
    ask(w)
    assert w.run()["agents"] == 0 and not w.asked


def test_requested_agents_go_first(w):
    w.agent(B, last=NOW - timedelta(hours=1))
    ask(w, B)
    assert w.runner().due() == [B, A]


def test_a_start_with_nothing_to_do_costs_one_read_an_agent(w, tmp_path, monkeypatch, capsys):
    for agent in (A, B):
        w.agent(agent, last=NOW - timedelta(hours=1))
    w.cfg.cache_dir = str(tmp_path / "c")
    monkeypatch.setattr(log, "quiet", lambda: None)
    monkeypatch.setattr(config, "load", lambda path: w.cfg)
    monkeypatch.setattr(command, "now", lambda: w.now)
    monkeypatch.setattr(command, "connect", lambda cfg: (
        w.client, w.fs.FieldFilter, lambda: pytest.fail("the secret was read")))
    before = w.fs.read, w.fs.queries, len(w.fs.written)
    assert command.main(["--config", "x"]) == 0
    assert (w.fs.read, w.fs.queries, len(w.fs.written)) == (before[0] + 2, before[1] + 1, before[2] + 1)
    assert w.fs.written[-1] == agent_format.RUNNER_DOC and not w.fs.docs["aiui_runner"]["state"]["busy"]
    assert "end" in capsys.readouterr().out


def test_the_timer_starts_it_every_five_minutes():
    assert "OnCalendar=*:0/5\n" in (AIUI / "runner" / "aiui-agents.timer").read_text()


# --- the schedule ---------------------------------------------------------------------------------------------

def scheduled(w, due=None, status="active", **schedule):
    w.agent(status=status, last=NOW - timedelta(hours=1))
    w.fs.docs["aiui_agents"][A].update(schedule=KEYS.seal_schedule(MINE, A, {"tz": "America/Toronto", **schedule}),
                                       next_run_at=(due or NOW).isoformat())


def coming(w):
    return w.fs.docs["aiui_agents"][A]["next_run_at"]


def test_an_agent_runs_at_the_first_start_after_it_is_due(w):
    nine = NOW.replace(hour=14)                                 # 9:00 in Toronto, in winter
    scheduled(w, nine, every="day", at="09:00")
    w.now = nine - timedelta(minutes=2)
    assert w.run()["agents"] == 0
    w.now = nine + timedelta(minutes=3)
    assert w.run()["ran"] == 1 and coming(w) == (nine + timedelta(days=1)).isoformat()
    w.now += timedelta(hours=12)
    assert w.run()["agents"] == 0                               # not every 4 hours


@pytest.mark.parametrize("schedule, then", [
    ({"every": "hours", "hours": 2}, "2026-12-29T14:00"), ({"every": "day", "at": "07:30"}, "2026-12-29T12:30"),
    ({"every": "week", "at": "09:00", "day": 3}, "2026-12-31T14:00"),
    ({"every": "month", "at": "09:00", "day": 28}, "2027-01-28T14:00")])
def test_the_next_run_is_stored_by_the_schedule(w, schedule, then):
    scheduled(w, **schedule)
    assert w.run()["ran"] == 1 and coming(w).startswith(then)


def test_run_now_does_not_move_the_schedule(w):
    later = NOW + timedelta(hours=20)
    scheduled(w, later, every="day", at="03:00")
    ask(w)
    assert w.run()["ran"] == 1 and coming(w) == later.isoformat()
    w.now = later
    assert w.run()["ran"] == 1 and coming(w) == (later + timedelta(days=1)).isoformat()


def test_a_run_that_breaks_waits_for_the_next_time(w):
    scheduled(w, every="hours", hours=6)
    w.answers["kijiji"] = ValueError("x")
    assert w.run()["failed"] == 1 and coming(w) == (NOW + timedelta(hours=6)).isoformat()
    assert w.runner().due() == []


def test_a_paused_agent_does_not_run_though_it_is_due(w):
    scheduled(w, status="paused", every="hours", hours=2)
    assert w.run(48)["agents"] == 0


def test_an_agent_of_another_kind_keeps_to_its_schedule_too(w):
    scheduled(w, every="hours", hours=10)
    w.fs.docs["aiui_agents"][A]["kind"] = "house_hunter"
    assert w.run()["skipped"] == 1 and coming(w) == (NOW + timedelta(hours=10)).isoformat()


# --- kinds and names --------------------------------------------------------------------------------------------

def test_an_unknown_kind_is_refused_and_said(w, capsys):
    w.fs.docs["aiui_agents"][A].update(kind="house_hunter", brief=b"not a brief that it knows")
    assert w.run() == {"agents": 1, "ran": 0, "skipped": 1, "failed": 0}
    assert not w.asked and not w.docs("results")
    assert w.report() == {"sources": [], "model": None, "model_calls": 0, "notes": [
        "Not run: the runner does not know this kind of agent. It may need an update."]}
    assert w.runner().due() == [] and "house" not in capsys.readouterr().out
    assert w.fs.docs["aiui_agents"][A]["kind"] == "house_hunter"


def test_the_runner_brings_up_an_agent_of_v1_0_8(w):
    w.agent(last=NOW - timedelta(hours=5), city="Longeuil")
    assert w.run()["ran"] == 1 and w.docs("results")
    kept = w.fs.docs["aiui_agents"][A]
    brief = KEYS.open_brief(MINE, A, kept["brief"])
    assert {k: brief[k] for k in ("delivery", "ships_from", "stretch", "city")} == {
        "delivery": "both", "ships_from": "ca", "stretch": 20.0, "city": "Longueuil"}
    assert KEYS.open_schedule(MINE, A, kept["schedule"]) == {"every": "hours", "hours": 4, "tz": "America/Toronto"}
    assert kept["settings_notice"] is True and kept["next_run_at"] == (NOW + timedelta(hours=4)).isoformat()
    before = kept["brief"]
    w.run(4)
    assert w.fs.docs["aiui_agents"][A]["brief"] is before       # once


def test_the_runner_too_brings_up_an_agent_without_kind_or_name(w):
    w.run()
    kept = w.fs.docs["aiui_agents"][A]
    assert kept["kind"] == "deal_finder" and KEYS.open_name(MINE, A, kept["name"]) == "Used RTX 4060 Ti 16 GB"
    kept["name"] = mine = KEYS.seal_name(MINE, A, "Mine")
    w.run(4)
    assert w.fs.docs["aiui_agents"][A]["name"] == mine


# --- the time limit ------------------------------------------------------------------------------------------

STOPPED = "This run was stopped at the time limit. Left for the next one: "


def stopped(w):
    return next((n.removeprefix(STOPPED).rstrip(".") for n in w.report()["notes"] if n.startswith(STOPPED)), None)


def test_searches_that_hang_are_cancelled_at_the_time_limit_and_what_was_found_is_kept(think, capsys, in_order):
    w = everywhere(think, sources=["kijiji", "web"])
    w.rig.reply.judge = everything
    w.answers["kijiji"] = kijiji([{"title": "RX 7600 XT 16GB", "price": 300}])
    real, w.cfg.max_free_searches, w.cfg.max_minutes = w.ask, 6, 1.0 / 60
    hangs = threading.Event()

    def ask(url, server, tool, args, timeout):
        if tool == "web_search":
            hangs.wait(4)                       # it does not even keep to the timeout that it was given
        return real(url, server, tool, args, timeout)
    w.ask, began = ask, time.monotonic()
    assert w.run()["ran"] == 1
    took = time.monotonic() - began
    hangs.set()
    assert 0.9 < took < 2, took
    # one search ended and the second was cut short: 5 are left; and nobody could judge what the first found
    assert stopped(w) == "5 searches, judging 1 listing"
    assert {s["source"]: s["error"] for s in w.report()["sources"]} == {"kijiji": None, "web": "not searched: out of time"}
    assert w.report()["funnel"]["counts"] == {"later": 1} and not w.docs("results") and not w.docs("memory")
    assert "timed_out=yes" in capsys.readouterr().out
    w.ask, w.cfg.max_minutes = real, 12.0
    w.run(4)                                    # it was not remembered as if somebody had looked at it
    assert [c["title"] for c in w.opened("results")] == ["RX 7600 XT 16GB"] and stopped(w) is None


def test_a_model_call_in_flight_is_cancelled_and_what_is_judged_already_is_saved(think):
    w = everywhere(think, sources=["kijiji"])
    w.answers["kijiji"] = kijiji([{"title": f"RX 7600 XT 16GB number {n}", "price": 300 + 20 * n} for n in range(25)])
    batches = []

    def judge(titles):
        batches.append(len(titles))
        if len(batches) == 2:
            time.sleep(1.5)
        return everything(titles)
    w.rig.reply.judge, w.cfg.max_minutes = judge, 1.0 / 60
    w.agent(what=GPU, target=900.0, sources=["kijiji"])
    began = time.monotonic()
    assert w.run()["ran"] == 1
    assert time.monotonic() - began < 1.45 and batches == [10, 10]
    assert stopped(w) == "judging 15 listings"
    assert len(w.docs("results")) == len(w.docs("memory")) == 10 and w.report()["funnel"]["counts"]["later"] == 15
    assert not any("basic matching" in n for n in w.report()["notes"])
    time.sleep(0.6)                             # the model of the test ends its answer
    w.cfg.max_minutes = 12.0
    w.run(4)
    assert len(w.docs("results")) == 25 and stopped(w) is None


def test_a_plan_that_takes_all_the_time_is_said_to_be_left(think):
    w = everywhere(think, sources=["kijiji"])
    real = w.rig.reply
    w.rig.reply = lambda body: time.sleep(0.6) or real(body)
    w.cfg.max_minutes = 0.3 / 60
    began = time.monotonic()
    w.run()
    assert time.monotonic() - began < 0.55 and not w.asked
    assert stopped(w).startswith("the plan, ") and not w.docs("results")


def test_the_agents_that_were_not_reached_go_first_the_next_time(w, in_order, capsys):
    C = "c" * 32
    w.agent(sources=["kijiji"], last=NOW - timedelta(days=3))
    w.agent(B, sources=["kijiji"], target=500.0, last=NOW - timedelta(days=2))
    w.agent(C, sources=["kijiji"], target=600.0, last=NOW - timedelta(minutes=10))
    w.cfg.max_minutes = 0.3 / 60
    w.on_search = lambda: time.sleep(0.4)
    assert w.run()["agents"] == 1
    assert "stopped agents=1 reason=out_of_time" in capsys.readouterr().out and w.fs.docs["aiui_agents"][B]["run_left_at"]
    ask(w, C)                                   # a request comes before what is due, but not before that
    w.agent("d" * 32, sources=["kijiji"], last=NOW - timedelta(days=9))
    assert w.runner().due() == [B, C, "d" * 32]
    w.cfg.max_minutes, w.on_search = 12.0, lambda: None
    w.run()
    assert w.fs.docs["aiui_agents"][B]["run_left_at"] is None


def test_a_run_whose_lock_was_cleared_writes_nothing_any_more(w, in_order):
    """Another start took it for dead, and may have begun the agent again."""
    w.on_search = lambda: w.fs.docs["aiui_agents"][A].update(run_id="e" * 32)
    assert w.runner().run(A) == "changed meanwhile"
    assert not w.docs("results") and w.fs.docs["aiui_agents"][A]["run_id"] == "e" * 32


# --- how far a run is ---------------------------------------------------------------------------------------

def steps(said, *events):
    """[(event, {name: value})] of these events in what the runner logged."""
    out = []
    for line in said.splitlines():
        event, *values = line.removeprefix("[aiui-agents] ").split(" ")
        if event in events:
            out.append((event, dict(v.split("=", 1) for v in values)))
    return out


def everything(titles):
    """A model that calls all of it a match."""
    return json.dumps([{"n": n, "group": "match", "price": None, "city": None, "reasons": [{"why": "It is one", "words": t.split()[0]}]}
                       for n, t in enumerate(titles)])


def test_every_step_of_a_run_is_a_line_in_the_log(think, capsys, in_order):
    w = everywhere(think, sources=["kijiji", "web"])
    w.cfg.max_free_searches = 5
    w.answers["web"] = Failed("timeout")
    w.answers["kijiji"] = kijiji([{"title": f"RX 7600 XT 16GB number {n}", "price": 300} for n in range(12)])
    w.rig.reply.judge = everything
    w.run()
    said = capsys.readouterr().out
    assert "[left out]" not in said
    lines = steps(said, "plan", "search", "searched", "judged", "sealed", "agent")
    assert all(its.pop("agent") == A for _, its in lines)
    assert [(e, its["plan"], its["items"]) for e, its in lines[:1]] == [("plan", "made", str(len(ORDERED["gpu"])))]
    begun, ended = ([its for e, its in lines if e == event] for event in ("search", "searched"))
    assert [b["n"] for b in begun] == [e["n"] for e in ended] == ["1", "2", "3", "4", "5"]
    assert {b["of"] for b in begun} == {"5"}
    assert [(e["source"], e["found"], e["retry"], e["timed_out"]) for e in ended] == [
        ("kijiji", "12", "no", "no"), ("web", "0", "no", "yes"), *[("kijiji", "12", "no", "no")] * 3]
    assert [(its["batch"], its["of"], its["listings"]) for e, its in lines if e == "judged"] == [("1", "2", "10"), ("2", "2", "2")]
    assert [e for e, _ in lines][-2:] == ["sealed", "agent"] and lines[-2][1]["results"] == str(len(w.docs("results")))
    assert all(its["ms"].isdigit() for e, its in lines if e != "search")
    w.run(4)
    ((_, plan),) = steps(capsys.readouterr().out, "plan")
    assert plan["plan"] == "reused"


def test_a_search_that_is_made_again_is_said_in_the_log(think, capsys, in_order):
    w = everywhere(think, sources=["kijiji"])
    w.answers["kijiji"] = kijiji([])
    w.cfg.max_free_searches = 3
    w.run()
    assert "yes" in [its["retry"] for _, its in steps(capsys.readouterr().out, "searched")]


def test_the_log_of_a_whole_run_has_no_word_of_the_brief_the_plan_the_queries_or_the_listings(think, capsys):
    w = everywhere(think)
    w.rig.reply.judge = everything
    w.run()
    said = capsys.readouterr().out
    assert len(steps(said, "searched")) > 5 and steps(said, "judged")
    its = [w.case["what"], json.dumps(w.case["plan"]), *(json.dumps(a) for _, a in w.asked),
           *(x["title"] for x in w.case["listings"]), *(json.dumps(c) for c in w.opened("results")), "Montréal"]
    known = {"search", "searched", "source", "kijiji", "facebook", "marketplace", "shopping", "canadacomputers", "agent", "agents",
             "site", "items", "plan", "found", "unpriced", "model", "none", "results", "listings"}
    words = {x.lower() for text in its for x in re.findall(r"[^\W\d_]{4,}|\d{3,}", text)} - known
    logged = set(re.findall(r"[^\W\d_]{4,}|\d{3,}", re.sub(r"agent=\w+|\bms=\d+", "", said).lower()))
    assert len(words) > 20 and not words & logged, words & logged


def current(w, agent=A):
    """The document of the run that goes on."""
    run_id = w.fs.docs["aiui_agents"][agent].get("run_id")
    return dict(w.docs("runs", agent).get(run_id) or {}) if run_id else {}


def soon(what, most=3.0):
    """What `what()` gives, once it gives something."""
    end = time.monotonic() + most
    while not (got := what()) and time.monotonic() < end:
        time.sleep(0.005)
    return got


def watched(w, monkeypatch):
    """Every progress that is written, as each step of the run waits until its own is."""
    monkeypatch.setattr(progress, "EVERY_S", 0.0)
    seen, real = [], progress.Progress._at

    def at(self, step, **values):
        real(self, step, **values)
        assert soon(lambda: (current(w).get("progress") or {}).get("step") == step and current(w)["progress"] == self._last), step
        seen.append(current(w))
    monkeypatch.setattr(progress.Progress, "_at", at)
    return seen


def test_each_step_is_in_the_document_of_the_run_and_nothing_of_its_content(think, monkeypatch, in_order):
    w = everywhere(think, sources=["kijiji", "web"])
    w.rig.reply.judge = everything
    w.answers["kijiji"] = kijiji([{"title": f"RX 7600 XT 16GB number {n}", "price": 300} for n in range(12)])
    w.cfg.max_free_searches = 3
    seen = watched(w, monkeypatch)
    assert w.run()["ran"] == 1
    assert [d["progress"] for d in seen] == [
        {"step": "plan"}, {"step": "search", "source": "kijiji", "n": 1, "of": 3}, {"step": "search", "source": "web", "n": 2, "of": 3},
        {"step": "search", "source": "kijiji", "n": 3, "of": 3}, {"step": "judge", "n": 1, "of": 2}, {"step": "judge", "n": 2, "of": 2},
        {"step": "seal"}]
    for d in seen:
        assert set(d) == {"owner", "created_at", "started_at", "progress", "progress_at"} and d["owner"] == MINE
    # the report took the place of it all
    (doc,) = w.docs("runs").values()
    assert set(doc) == {"owner", "created_at", "kid", "sealed"} and w.fs.docs["aiui_agents"][A]["run_id"] is None


def test_progress_takes_only_known_words():
    p = progress.Progress(A)
    p._at("search", source="Zanzibar", n="4060", of=20, query="RTX")
    assert p._last == {"step": "search", "of": 20}


def test_progress_is_written_at_most_once_in_3_seconds(w, monkeypatch):
    assert progress.EVERY_S == 3.0
    monkeypatch.setattr(progress, "EVERY_S", 0.2)
    at, doc = [], type("Doc", (), {"update": lambda self, fields: at.append((time.monotonic(), fields["progress"]["n"]))})()
    p = progress.Progress(A, doc, lambda: NOW)
    for n in range(50):
        p.judging(n, 50)
        time.sleep(0.01)
    time.sleep(0.25)
    p.close()
    assert 3 <= len(at) <= 5 and all(b[0] - a[0] >= 0.2 for a, b in zip(at, at[1:]))
    assert at[-1][1] == 49                                      # the last is not lost
    p.judging(50, 50)
    time.sleep(0.05)
    assert at[-1][1] == 49                                      # and nothing comes after the end


def test_a_store_that_is_slow_or_down_does_not_hold_up_the_run(w, monkeypatch, capsys):
    def down(self, fields):
        raise RuntimeError("Zanzibar")
    real = progress.Progress.__init__
    monkeypatch.setattr(progress.Progress, "__init__", lambda self, agent, ref, now: real(self, agent, type("Doc", (), {"update": down})(), now))
    assert w.run()["ran"] == 1 and w.docs("results")
    said = capsys.readouterr().out
    assert "kind=RuntimeError" in said and "Zanzibar" not in said


@pytest.mark.parametrize("how", ["breaks", "edited", "deleted"])
def test_a_run_that_keeps_nothing_leaves_no_document_and_is_over(w, monkeypatch, how):
    if how == "breaks":
        w.answers["kijiji"] = ValueError("x")
    else:
        w.on_search = {"edited": lambda: w.fs.docs["aiui_agents"][A].update(brief=KEYS.seal_brief(MINE, A, BRIEF)),
                       "deleted": lambda: w.fs.docs["aiui_agents"].pop(A, None)}[how]
    w.run()
    assert not w.docs("runs") and not w.fs.docs["aiui_agents"].get(A, {}).get("run_id")
    import agents_store
    monkeypatch.setattr(agents_store, "_now", w.now.isoformat)
    assert not agents_store.run_state(w.fs.docs["aiui_agents"].get(A, {}))["running"]       # as the card has it


def started(w, monkeypatch, *args):
    """One start of the whole program, on this world."""
    w.cfg.cache_dir = str(w.folder)
    monkeypatch.setattr(log, "quiet", lambda: None)
    monkeypatch.setattr(config, "load", lambda path: w.cfg)
    monkeypatch.setattr(command, "now", lambda: w.now)
    monkeypatch.setattr(command, "connect", lambda cfg: (w.client, w.fs.FieldFilter, lambda: SECRET))
    monkeypatch.setattr(command, "build", lambda *a: w.runner())
    return command.main(["--config", "x", *args])


def test_the_runner_says_when_it_is_at_an_agent_and_nothing_of_which(w, monkeypatch):
    during = []
    w.on_search = lambda: during.append(dict(w.fs.docs["aiui_runner"]["state"]))
    assert started(w, monkeypatch) == 0
    state = w.fs.docs["aiui_runner"]["state"]
    assert during[0] == {"started_at": NOW.isoformat(), "limit_at": (NOW + timedelta(minutes=12)).isoformat(), "busy": True,
                         "run_now_per_day": 0, "run_now_gap_minutes": 5.0}
    assert state == {**during[0], "busy": False}
    monkeypatch.setattr(w, "runner", lambda: 1 / 0)                 # nor is it busy after a start that broke
    w.now += timedelta(hours=5)
    assert started(w, monkeypatch) == 1
    assert w.fs.docs["aiui_runner"]["state"]["busy"] is False


def test_every_start_stores_what_the_config_allows_of_run_now(w, monkeypatch, tmp_path):
    for cfg in (config.Config(), config.load(AIUI / "runner" / "config.example.toml")):
        assert (cfg.run_now_per_day, cfg.run_now_gap_minutes) == (0, 5.0)
    (tmp_path / "c.toml").write_text('project = "p"\nservice_account_file = "f"\nrun_now_per_day = 4\nrun_now_gap_minutes = 10\n')
    said = config.load(tmp_path / "c.toml")
    w.agent(last=NOW)                           # nothing is due
    w.cfg.run_now_per_day, w.cfg.run_now_gap_minutes = said.run_now_per_day, said.run_now_gap_minutes
    assert started(w, monkeypatch) == 0 and not w.asked
    state = w.fs.docs["aiui_runner"]["state"]
    assert (state["run_now_per_day"], state["run_now_gap_minutes"]) == (4, 10.0)


def test_a_run_that_ended_with_its_process_is_over_at_the_next_start(w, monkeypatch, capsys):
    w.agent(last=NOW)
    w.fs.docs["aiui_agents"][A].update(run_id="d" * 32, run_started_at=NOW.isoformat())
    w.fs.seed(f"aiui_agents/{A}/runs", "d" * 32, owner=MINE, created_at=NOW.isoformat(), started_at=NOW.isoformat())
    w.now += timedelta(minutes=5)
    assert w.runner().due() == [] and w.docs("runs")                # who does not have the lock touches nothing
    assert started(w, monkeypatch) == 0
    assert not w.docs("runs") and w.fs.docs["aiui_agents"][A]["run_id"] is None and not w.asked
    assert f"skipped agent={A} reason=broke_off" in capsys.readouterr().out


# --- rule 8: nothing in a log ---------------------------------------------------------------------------

PRIVATE = ("4060", "Zanzibar", "quietude", "riser", "Montr", "example.invalid", "Gaming", "380",
           "a-gateway-key", "shop.example", "Quixotic", "Brobdingnag", "Lilliput", "Houyhnhnm")


def test_rule_8_a_whole_run_logs_nothing_of_a_brief_or_a_result(tmp_path):
    """In a process of its own, as systemd starts it: with its real log set-up, libraries that
    log, sites that fail with the query in what they say, a run that breaks and a crash."""
    code = f"""
import sys; sys.path[:0] = [{str(Path(__file__).parent)!r}, {str(AIUI / "python")!r}, {str(AIUI)!r}]
import conftest, logging, threading, warnings, pathlib
import test_runner as t
logging.basicConfig(level=logging.DEBUG)
class W(t.World):
    def ask(self, url, server, tool, args, timeout):
        logging.getLogger("httpx").warning("GET %s", args["query"])
        warnings.warn(args["query"])
        if args.get("site") == "shopping":
            raise t.Failed("unavailable") from ValueError(args["query"])
        if args.get("site") == "facebook_marketplace" and self.breaks:
            raise ValueError(args["query"])
        return super().ask(url, server, tool, args, timeout)
def thinks(body):
    if w.breaks:
        return 200, "Houyhnhnm " + body["messages"][1]["content"]
    if t.is_plan(body):
        return 200, t.json.dumps({{"queries": {{k: ["Quixotic 4060", "Lilliput"] for k in ("kijiji", "shopping", "web")}},
                                  "items": ["Quixotic card"], "must": ["Lilliput"], "exclude": [], "bundle": "Brobdingnag"}})
    return 200, t.json.dumps([{{"n": n, "group": "match", "price": None, "city": None, "reasons": [
        {{"why": "Houyhnhnm", "words": title.split()[0]}}]}} for n, title in enumerate(t.titles_in(body))])
rig = t.HTTPServer(("127.0.0.1", 0), t.Rig)
rig.seen, rig.models, rig.reply = [], [t.model("one")], thinks
threading.Thread(target=rig.serve_forever, daemon=True).start()
w = W(pathlib.Path({str(tmp_path / "c")!r})).owner().agent()
w.breaks = False
w.answers["web"] = [t.WEB]
t.config.load = lambda path: w.cfg
key = pathlib.Path({str(tmp_path / "key")!r}); key.write_text("a-gateway-key"); key.chmod(0o400)
w.cfg.gateway_url, w.cfg.gateway_key_file, w.cfg.models = f"http://127.0.0.1:{{rig.server_port}}", str(key), ["R/one"]
t.command.now = lambda: w.now
w.cfg.cache_dir = {str(tmp_path / "c")!r}
t.command.connect = lambda cfg: (w.client, w.fs.FieldFilter, lambda: t.SECRET)
real = t.command.build
def build(*a):
    r = real(*a); r._rate._read = lambda: t.saved("bankofcanada"); r.searcher._ask = w.ask; r.searcher._paid = w.paid; r._now = lambda: w.now; return r
t.command.build = build
print("exit", t.command.main(["--config", "x"]), len(w.docs("results")), len(rig.seen), sum(
    "Houyhnhnm" in str(c) for c in w.opened("results")))
w.breaks = True; w.now += t.timedelta(hours=9)
w.fs.docs["aiui_agents"][t.A].pop("plan")
print("exit", t.command.main(["--config", "x"]))
threading.Thread(target=lambda: 1 / 0 if not t.BRIEF else int(t.BRIEF["what"])).start()
def broken(cfg): raise RuntimeError(t.BRIEF["what"])
t.command.connect = broken
print("exit", t.command.main(["--config", "x"]))
raise RuntimeError(t.BRIEF["what"])
"""
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60)
    said = done.stdout + done.stderr
    assert "exit 0 10 4 10" in said and "unpriced=3" in said and "judged=" in said and said.count("exit 1") == 2 and "ms=" in said, said
    assert "source=shopping reason=unavailable" in said and "kind=ValueError" in said
    assert done.returncode == 1 and said.count("kind=RuntimeError") == 2, said
    said = re.sub(r"\d\d:\d\d:\d\d\.\d+|\bms=\d+", "", said)       # a time may end in the digits of a price
    for word in PRIVATE:
        assert word.lower() not in said.lower(), word
    assert "Traceback" not in said
    for word in re.findall(r"\w{4,}", BRIEF["what"]):
        assert word.lower() not in said.lower()


def test_the_log_takes_only_known_words(capsys):
    log.say("agent", agent="Zanzibar", source="shop", reason="a 4060 Ti", kind="Error: x", found="Laval",
            query="4060", new=3)
    log.say("Zanzibar")
    assert capsys.readouterr().out == ("[aiui-agents] agent " + "[left out] " * 6 + "new=3\n"
                                       "[aiui-agents] failed\n")


def test_every_reason_the_runner_gives_is_a_known_one():
    given = set()
    for path in (AIUI / "runner").glob("*.py"):
        given |= set(re.findall(r'(?:Failed|NoModel|_stop)\("([^"]+)"', path.read_text()))
    assert len(given) > 8 and given <= log.REASONS


# --- the proxy, the config and the install ---------------------------------------------------------------

def test_a_search_through_a_real_mcp_session():
    from mcp_mock import start_proxy
    proxy = start_proxy()
    url = getattr(proxy, "url", proxy)
    try:
        found = call(url, "safe-web", "web_search", {"query": "x"}, 20)
        assert "https://m3.ca" in repr(found)
        with pytest.raises(Failed, match="^timeout$"):
            call(url, "slowpoke", "sleepy", {"seconds": 3}, 0.5)
        with pytest.raises(Failed, match="^unavailable$"):
            call("http://127.0.0.1:9", "safe-web", "web_search", {"query": "x"}, 5)
    finally:
        getattr(proxy, "stop", lambda: None)()


def test_the_config_is_checked(tmp_path):
    path = tmp_path / "c.toml"
    good = 'project = "p"\nservice_account_file = "f"\n'
    for text, why in (("", "project is not set"), (good + "x = 1", "unknown setting: x"),
                      (good + 'models = "a"', "models must be a list"), ("=", "not TOML"),
                      (good + 'models = ["a"]', "gateway_key_file"), (good + "max_searches = -1", "negative"),
                      (good + "max_searches = true", "must be int")):
        path.write_text(text)
        with pytest.raises(config.Bad, match=why):
            config.load(path)
    path.write_text(good + "every_hours = 2")
    assert config.load(path).every_hours == 2.0
    assert config.load(AIUI / "runner" / "config.example.toml").models == []


def test_a_key_file_that_others_can_read_is_refused(tmp_path):
    key = tmp_path / "k"
    key.write_text("x")
    key.chmod(0o640)
    with pytest.raises(config.Bad, match="only its owner"):
        config.private(key, "gateway_key_file")
    key.chmod(0o400)
    assert config.private(key, "gateway_key_file") == key


def test_the_runner_needs_no_streamlit():
    code = (f"import sys; sys.path.insert(0, {str(AIUI)!r}); import runner.__main__, runner.run, runner.model; "
            "print('streamlit' in sys.modules)")
    assert subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60).stdout == "False\n"


def test_install_check_install_and_undo(tmp_path):
    """Under a folder of its own (ROOT), with a stand-in for the packages."""
    root = tmp_path / "root"
    user = subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()
    home = Path("~").expanduser()

    def go(*args):
        return subprocess.run(["bash", str(AIUI / "runner" / "install.sh"), *args], capture_output=True, text=True,
                              timeout=60, env={"PATH": os.environ["PATH"], "HOME": str(home), "ROOT": str(root),
                                               "RUN_AS": user})
    done = go("--check")
    assert done.returncode == 0 and "new  /opt/aiui-agents/runner/run.py" in done.stdout, done.stderr
    assert not root.exists()
    assert go("--undo").returncode == 1                     # nothing was installed

    python = root / "opt/aiui-agents/venv/bin/python"       # this Python, and pip does nothing
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/bash\n[ "$2" = pip ] && exit 0\nexec {sys.executable} "$@"\n')
    python.chmod(0o755)
    assert go().returncode == 1                             # a folder that is not from this script
    (root / "etc/aiui-agents").mkdir(parents=True)
    (root / "etc/aiui-agents/installed").touch()
    done = go()
    assert done.returncode == 0 and "FAIL" not in done.stdout, done.stdout + done.stderr
    unit = (root / "etc/systemd/system/aiui-agents.service").read_text()
    assert f"User={user}\n" in unit and not re.search(r"@[A-Z]+@", unit)
    assert "  new" not in go("--check").stdout and "  changed" not in go("--check").stdout
    config_file = root / "etc/aiui-agents/config.toml"
    config_file.write_text("mine")
    (root / "etc/aiui-agents/note").write_text("mine")
    assert go().returncode == 0 and config_file.read_text() == "mine"       # an update keeps the config
    done = go("--undo")
    assert done.returncode == 0, done.stdout + done.stderr
    assert [p.name for p in root.rglob("*") if p.is_file()] == ["note"]     # not from the script: left


def test_the_requirements_are_the_apps_versions():
    from importlib.metadata import version
    for line in (AIUI / "runner" / "requirements.txt").read_text().splitlines():
        if line and not line.startswith("#"):
            name, pinned = line.split("==")
            assert version(name) == pinned
