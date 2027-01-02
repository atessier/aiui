"""Hiding a result: from the button in the browser through the store to the next runs, and back.

The browser's code runs in node with the bundled libsodium; the runner and the store are the real ones, over the in-memory Firestore.

    .venv/bin/python -m pytest python/tests/test_hide.py -q
"""
import base64
import json
import subprocess
from types import SimpleNamespace

import pytest
from conftest import owned
from nacl.public import PrivateKey, SealedBox
from test_agents import KEYS as PAGE_KEYS
from test_agents import db, make, stored  # noqa: F401
from test_agents_home import home, lines
from test_encrypt import ME, OTHER, bucket, fs, tab  # noqa: F401
from test_grocery import DOM, Rig
from test_runner import A, GPU, KEYS, MINE, everything, kijiji, plan_of, planned, rig, think, w  # noqa: F401
from test_session_cache import use_owner_key

import agent_format
import agents_browser
import agents_store
import fake_runner
import runner.config as config
import runner.listings as listings

PY = agents_browser.Path(agents_browser.__file__).parent
W7700 = "Radeon Pro W7700"
REASONS = ["not interested", "wrong item", "sold or gone", "too far"]


@pytest.fixture(autouse=True)
def owner_key(monkeypatch):
    use_owner_key(monkeypatch)


def node(tmp_path, code):
    """The page's code with this after it; `sodium` is the bundled one."""
    core, wrappers = tmp_path / "core.mjs", tmp_path / "wrappers.mjs"
    core.write_text((PY / "static/sodium/libsodium.mjs").read_text())
    wrappers.write_text((PY / "static/sodium/libsodium-wrappers.mjs").read_text().replace('from"libsodium"', f'from"{core.as_uri()}"'))
    (tmp_path / "t.mjs").write_text(f'import sodium from "{wrappers.as_uri()}";\nawait sodium.ready;\n' + agents_browser._JS + DOM + code)
    done = subprocess.run(["node", str(tmp_path / "t.mjs")], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def results_of(w, agent=A):  # noqa: F811
    """[{id, content, hidden}] as the browser has them, the newest first."""
    out = []
    for i, d in w.docs("results", agent).items():
        content = json.loads(SealedBox(w.private[d["owner"]]).decrypt(d["sealed"]))["content"]
        out.append((d["created_at"], {"id": i, "content": content, "hidden": bool(d.get("hidden")), "why": ""}))
    return [r for _, r in sorted(out, key=lambda x: x[0], reverse=True)]


def move(w, title, hide=True, why=""):  # noqa: F811
    """What the browser says to hide this one: moveOf(), written again here; the test below holds the two together."""
    its = [r for r in results_of(w) if r["content"]["title"] == title]
    price = its[0]["content"]["price"]
    return {"n": 1, "hide": hide, "results": {r["id"]: "" for r in its}, "price": price if hide and why != "sold or gone" else None,
            "prints": sorted({p for r in its for p in r["content"].get("prints") or []})}


def hide(w, title, **more):  # noqa: F811
    agents_store.hide(w.client, ME, A, move(w, title, **more))


def shown(w):  # noqa: F811
    return [(r["content"]["title"], r["content"]["price"]) for r in results_of(w) if not r["hidden"]]


CARD = "RTX 4060 Ti 16GB comme neuve"       # $380 in the saved answers


@pytest.fixture
def one(w):  # noqa: F811
    """A run that found one listing at $950; `one.at(price)` runs again with it at another."""
    w.agent(target=1000.0, sources=["kijiji"])
    ad = {"title": CARD, "price": 950.0}

    def at(price):
        ad["price"] = price
        w.answers["kijiji"] = kijiji([ad])
        w.run(4)
        return shown(w)
    w.at = at
    assert at(950.0) == [(CARD, 950.0)]
    return w


# --- the store ---------------------------------------------------------------------------------------

def test_a_hidden_listing_is_marked_by_its_fingerprint_with_its_price_and_no_more(one):
    hide(one, CARD, why="wrong item")
    mark = KEYS.fingerprint(MINE, A, "kijiji", "1900000101")
    assert one.docs("hidden") == {mark: {"owner": MINE, "price": 950.0}}
    (doc,) = one.docs("results").values()
    assert doc["hidden"] is True and doc["unread"] is False
    assert not shown(one)
    hide(one, CARD, hide=False)
    assert not one.docs("hidden") and shown(one) == [(CARD, 950.0)]
    assert one.at(950.0) == [(CARD, 950.0)]         # it is known still, and does not come twice


@pytest.mark.parametrize("wrong", [
    None, {}, {"results": {}}, {"results": {"x/y": ""}}, {"results": {"a" * 32: "not base64!"}}, {"results": {"a" * 32: "A" * 4000}},
    {"prints": ["../x"]}, {"prints": [7]}, {"prints": None}, {"prints": ["a" * 64] * 201}, {"price": "5"}, {"price": -1}, {"price": float("nan")},
    {"price": True}, {"results": {"f" * 32: ""}}])
def test_what_the_browser_says_is_checked(one, wrong):
    before = repr(one.fs.docs)
    with pytest.raises(agents_store.Refused):
        agents_store.hide(one.client, ME, A, wrong and {**move(one, CARD), **wrong})
    assert repr(one.fs.docs) == before


def test_nobody_hides_what_is_somebody_elses(one):
    before = repr(one.fs.docs)
    with pytest.raises(agents_store.NotFound):
        agents_store.hide(one.client, OTHER, A, move(one, CARD))
    assert repr(one.fs.docs) == before


def test_deleting_the_agent_deletes_what_it_had_hidden(one):
    hide(one, CARD)
    agents_store.delete(one.client, ME, A)
    assert not one.docs("hidden") and not one.docs("results")


# --- the runs after it ---------------------------------------------------------------------------------

def test_it_stays_hidden_until_the_price_drops_by_ten_percent_and_comes_back_with_the_reason(one):
    hide(one, CARD, why="not interested")
    for price in (950.0, 1000.0, 900.0, 855.01):
        assert one.at(price) == [], price
        assert one.report()["funnel"]["counts"] == {"hidden": 1}
    assert one.at(840.0) == [(CARD, 840.0)]
    new = results_of(one)[0]["content"]
    assert new["reasons"][0] == "back: price dropped from $950 to $840" and new["dropped_from"] == 950.0
    doc = next(d for d in one.docs("results").values() if not d.get("hidden"))
    assert doc["unread"] is True and not one.docs("hidden")
    assert one.at(840.0) == [(CARD, 840.0)]         # once
    hide(one, CARD)                                 # hidden again: it counts from the price of now, and the old result goes too
    assert [d["price"] for d in one.docs("hidden").values()] == [840.0]
    assert one.at(800.0) == [] and one.at(756.0) == [(CARD, 756.0)]
    assert results_of(one)[0]["content"]["reasons"][0] == "back: price dropped from $840 to $756"


def test_exactly_ten_percent_is_enough(one):
    hide(one, CARD)
    assert one.at(855.0) == [(CARD, 855.0)]


@pytest.mark.parametrize("percent, price, back", [(25.0, 720.0, False), (25.0, 712.5, True), (0.0, 950.0, False), (0.0, 949.0, True), (100.0, 1.0, False)])
def test_how_much_is_in_the_config(one, percent, price, back):
    one.cfg.hide_reshow_drop_percent = percent
    hide(one, CARD)
    assert bool(one.at(price)) is back


def test_the_config_has_ten_by_default(tmp_path):
    assert config.Config().hide_reshow_drop_percent == 10.0
    text = (PY.parent / "runner" / "config.example.toml").read_text()
    assert "\nhide_reshow_drop_percent = 10\n" in text
    file = tmp_path / "c.toml"
    file.write_text(text.replace("hide_reshow_drop_percent = 10", "hide_reshow_drop_percent = 15"))
    assert config.load(file).hide_reshow_drop_percent == 15.0


def test_what_is_sold_or_gone_never_comes_back(one):
    hide(one, CARD, why="sold or gone")
    assert [d["price"] for d in one.docs("hidden").values()] == [None]
    for price in (900.0, 500.0, 1.0):
        assert one.at(price) == [], price
    hide(one, CARD, hide=False)
    assert shown(one) == [(CARD, 950.0)]


def test_what_is_hidden_while_the_model_judges_stays_hidden(think):  # noqa: F811
    """The run began before its owner hid it. Nothing that the run then writes undoes that."""
    w = think("card")
    w.rig.reply.plan, w.rig.reply.judge = planned([{"name": "RTX 4060 Ti 16GB", "price": 400}], "RTX 4060 Ti"), everything
    w.answers["kijiji"] = kijiji([{"title": CARD, "price": 390.0}])
    w.run()
    w.agent(what=w.case["what"], target=399.0, sources=["kijiji"])      # another plan: it is judged again, as it is cheaper
    w.answers["kijiji"] = kijiji([{"title": CARD, "price": 380.0}])

    def judge(titles):
        hide(w, CARD)
        return everything(titles)
    w.rig.reply.judge = judge
    w.run(4)
    assert not shown(w) and len(w.docs("hidden")) == 1 and w.report()["funnel"]["counts"] == {"hidden": 1}


def test_the_same_thing_at_another_seller_is_hidden_with_it(w):  # noqa: F811
    shop = {"title": "RTX 4060 Ti 16GB Ventus", "link": "https://a.example/p/1", "price": 390.0, "source": "A shop"}
    other = {**shop, "link": "https://b.example/p/1", "price": 389.0, "source": "B shop"}
    w.agent(sources=["shopping"])
    w.answers["shopping"], w.answers["canadacomputers"] = [shop, other], [{"ok": True, "ads": []}]
    w.run()
    ((title, price),) = shown(w)
    assert price == 389.0
    hide(w, title)
    assert len(w.docs("hidden")) == 2
    w.answers["shopping"] = [{**shop, "price": 385.0}]         # the one that was only "also at"
    w.run(4)
    assert not shown(w)
    w.answers["shopping"] = [{**shop, "price": 340.0}]
    w.run(4)
    assert shown(w) == [(title, 340.0)]


def test_a_result_of_a_runner_before_can_be_hidden_too(one):
    m = {**move(one, CARD), "prints": []}
    agents_store.hide(one.client, ME, A, m)
    assert not shown(one) and not one.docs("hidden")


# --- the badge and Home -----------------------------------------------------------------------------------

def test_a_hidden_result_leaves_the_badge_and_home(db, fs, tab):  # noqa: F811
    agent = make(db, name="ONE")
    ids = fake_runner.run(db, PAGE_KEYS, agent)
    stored(fs)[agent].update(last_run_kept=4)
    at = home()

    def said():
        home(at)
        return lines(at)["ONE"], [p.label for p in at.sidebar.page_link if p.label.startswith("Agents")]
    line, badge = said()
    assert "[4 new]" in line and ", 4 kept" in line and badge == ["Agents :primary-badge[4]"]
    agents_store.hide(db, ME, agent, {"hide": True, "results": {ids[0]: ""}, "prints": ["a" * 64], "price": 380.0})
    line, badge = said()
    assert "[3 new]" in line and ", 3 kept" in line and badge == ["Agents :primary-badge[3]"]
    agents_store.hide(db, ME, agent, {"hide": False, "results": {ids[0]: ""}, "prints": ["a" * 64], "price": None})
    line, _ = said()
    assert ", 4 kept" in line and "[3 new]" in line             # its owner has seen it: it is not new again
    stored(fs)[agent].update(last_run_at="2027-01-01T00:00:00+00:00", last_run_kept=2)     # a later run counts its own
    agents_store.hide(db, ME, agent, {"hide": True, "results": {ids[1]: ""}, "prints": [], "price": None})
    assert ", 2 kept" in said()[0]


def test_a_hidden_week_leaves_home_and_the_next_one_is_there(tmp_path, monkeypatch):
    rig = Rig(tmp_path / "cache").planner()  # noqa: F811
    monkeypatch.setattr(agents_store.session_store, "firestore", rig.fs.module())
    rig.run()
    (week,) = rig.docs("results")
    head = lambda: agents_store.overview(rig.client, ME, KEYS)[0]       # noqa: E731
    assert head()["headline"] and head()["kept"] == 1
    agents_store.hide(rig.client, ME, A, {"hide": True, "results": {week: ""}, "prints": [], "price": None})
    assert head()["headline"] is None and head()["kept"] == 0
    agents_store.hide(rig.client, ME, A, {"hide": False, "results": {week: ""}, "prints": [], "price": None})
    assert head()["headline"]
    agents_store.hide(rig.client, ME, A, {"hide": True, "results": {week: ""}, "prints": [], "price": None})
    rig.run(24 * 7)
    assert head()["headline"] and head()["kept"] == 1 and len(rig.docs("results")) == 2


# --- the reason -----------------------------------------------------------------------------------------------

def test_the_reason_is_sealed_in_the_browser_and_is_nowhere_in_clear(one, tmp_path, capsys):
    (result,), private = results_of(one), one.private[MINE]
    public = agent_format.b64(bytes(private.public_key))
    got = node(tmp_path, f"""
      const at = (id) => ({{ kind: "hide", owner: {json.dumps(MINE)}, agent: {json.dumps(A)}, id }}), items = [{json.dumps(result)}];
      console.log(JSON.stringify([...REASONS, ""].map((why) => moveOf(items, items[0], true, why, 5,
        (id, w) => sealWhy(sodium, fromB64({json.dumps(public)}), at(id), w)))));""")
    boxes = [base64.b64decode(m["results"][result["id"]]) for m in got]
    assert len({len(b) for b in boxes}) == 1                # its length does not tell which it is, nor whether there is one
    for why, m, box in zip([*REASONS, ""], got, boxes):
        said = json.loads(SealedBox(private).decrypt(box))
        assert (said["kind"], said["owner"], said["agent"], said["id"], said["content"]["why"]) == ("hide", MINE, A, result["id"], why)
        with pytest.raises(Exception):
            SealedBox(PrivateKey.generate()).decrypt(box)
        assert m["price"] == (None if why == "sold or gone" else 950.0)
        assert {k: v for k, v in m.items() if k not in ("results", "why", "n")} == {
            k: v for k, v in move(one, CARD, why=why).items() if k not in ("results", "n")}     # as the tests here say it
    agents_store.hide(one.client, ME, A, {k: v for k, v in got[1].items() if k != "why"})
    one.at(900.0)
    out = capsys.readouterr()
    for text in (repr(one.fs.docs), out.out, out.err):
        assert not any(word in text for word in (*REASONS, "wrong", CARD))
    assert agents_store.results(one.client, ME, A)["results"][0]["why"] == got[1]["results"][result["id"]]


def test_the_reason_opens_only_at_its_own_result(tmp_path):
    got = node(tmp_path, """
      const pair = sodium.crypto_box_keypair(), at = (id, kind = "hide") => ({ kind, owner: "o", agent: "a", id });
      const box = sealWhy(sodium, pair.publicKey, at("1"), "too far");
      console.log(JSON.stringify([at("1"), at("2"), at("1", "result")].map((p) => (open(sodium, pair, p, box) || {}).why ?? null)));""")
    assert got == ["too far", None, None]


def test_what_is_sent_never_has_the_reason_in_clear():
    js = (PY / "agents_browser.js").read_text()
    assert js.count('send("hide"') == 1 and 'send("hide", me.moves.map(({ why: _, ...m }) => m));' in js


def test_each_move_is_seen_to_once_and_a_failure_is_said(one, monkeypatch, capsys):
    state, said, drawn = {}, [], []
    monkeypatch.setattr(agents_browser.st, "session_state", state)
    monkeypatch.setattr(agents_browser, "_component", lambda: lambda **k: drawn.append(k))
    monkeypatch.setattr(agents_browser, "_locked", lambda user: {})
    monkeypatch.setattr(agents_browser.times, "shown", lambda at: at)
    monkeypatch.setattr(agents_browser.times, "zone_of", lambda at: "EST")

    def sends(moves):
        state[f"aiui_agents_results_{A}"] = SimpleNamespace(hide=moves)
        drawn[-1]["on_hide_change"]()
        agents_browser.show_results(one.client, ME, A, lambda *a: said.append(a))
        return drawn[-1]["data"]
    agents_browser.show_results(one.client, ME, A, lambda *a: said.append(a))
    assert drawn[-1]["data"]["handled"] == 0
    away, again = {**move(one, CARD), "n": 5}, {**move(one, CARD, hide=False), "n": 6}
    data = sends([away])
    assert data["handled"] == 5 and data["results"][0]["hidden"] and not said
    data = sends([away, again])                     # the first is sent until the browser knows that it was seen to
    assert data["handled"] == 6 and not data["results"][0]["hidden"] and not one.docs("hidden")
    assert sends([away])["results"][0]["hidden"] is False
    assert sends("x")["handled"] == sends([None, {"n": "7"}])["handled"] == 6 and not said
    assert sends([{"n": 8, "hide": True}])["handled"] == 8 and [ok for ok, _ in said] == [False]
    monkeypatch.setattr(agents_store, "hide", lambda *a: (_ for _ in ()).throw(RuntimeError(CARD)))
    assert sends([{**away, "n": 9}])["handled"] == 9 and said[-1] == (False, "That was not saved, try again.")
    assert CARD not in capsys.readouterr().out


# --- what the browser draws ---------------------------------------------------------------------------------------

def find(n, item=W7700, title=None, **more):
    return {"id": f"{n:032x}", "when": ["Thu 9:00", "EST"], "hidden": False, "why": "", "content": {
        "group": "match", "title": title or f"CARD {n}", "price": 100 + n, "source": "Kijiji", "link": "https://a.example/1", "reasons": [],
        "prints": [f"{n:064x}"], "item": item}, **more}


def test_hide_and_unhide_on_the_page(tmp_path):
    items = [find(1), find(2), find(3, hidden=True, why="too far"), find(4)]
    items[3]["content"].update(group="unpriced", price=None)
    got = node(tmp_path, f"""
      const items = {json.dumps(items)}, moves = [], acts = {{ state: {{}}, move: (...m) => moves.push(m), exclude() {{}} }};
      const box = view(items, [], {{ sources: {{}}, nots: [] }}, 0, acts), last = box.kids.at(-1);
      const buttons = (e, text) => e.all("button").filter((b) => b.text === text);
      box.all("select")[1].value = "wrong item";
      buttons(box, "Hide")[0].on.click(); buttons(box, "Hide")[1].on.click(); buttons(last, "Unhide")[0].on.click();
      const next = withMoves(items, [moveOf(items, items[0], true, "wrong item", 1, () => "s"), moveOf(items, items[2], false, "", 2, () => "s")]);
      const after = view(next, [], {{ sources: {{}}, nots: [] }}, 0, acts);
      const shut = last.open;
      last.open = true; last.on.toggle();
      const kept = view(items, [], {{ sources: {{}}, nots: [] }}, 0, acts).kids.at(-1);
      console.log(JSON.stringify({{ heads: box.all("h4").map((h) => h.text), hides: buttons(box, "Hide").length, last: [last.tagName, shut, last.text],
        moves: moves.map(([i, h, w]) => [i.id.slice(-1), h, w]), after: after.all("h4").map((h) => h.text), afterLast: after.kids.at(-1).text, kept: kept.open,
        options: box.all("select")[0].all("option").map((o) => o.text), none: view([items[0]], [], {{}}, 0, acts).text.includes("Show hidden") }}));""")
    assert got["heads"] == ["Last search", "Match · 2", "Partial · 0", "Bundle · 0"] and got["hides"] == 3
    assert got["last"][:2] == ["details", False] and got["last"][2].startswith("Show hidden (1) CARD 3") and "Hidden: too far Unhide" in got["last"][2]
    assert got["moves"] == [["1", True, ""], ["2", True, "wrong item"], ["3", False, ""]]
    assert got["after"][1] == "Match · 2" and got["afterLast"].startswith("Show hidden (1) CARD 1") and "Hidden: wrong item" in got["afterLast"]
    assert got["kept"] is True and got["none"] is False
    assert got["options"] == ["Reason (optional)", "Not interested", "Wrong item", "Sold or gone", "Too far"]


def test_all_the_results_of_a_listing_go_together_at_its_price_of_now(tmp_path):
    new, old, other = find(1), find(2), find(3)
    new["content"].update(prints=["a" * 64, "b" * 64], price=840)
    old["content"].update(prints=["b" * 64], price=950)
    (m, gone, back, none) = node(tmp_path, f"""
      const items = {json.dumps([new, old, other])}, one = (i, hide, why) => moveOf(items, items[i], hide, why, 1, () => "s");
      items[2].content.price = null;
      console.log(JSON.stringify([one(1, true, "too far"), one(1, true, "sold or gone"), one(0, false, ""), one(2, true, "")]));""")
    assert set(m["results"]) == {new["id"], old["id"]} and m["price"] == 840 and set(m["prints"]) == {"a" * 64, "b" * 64}
    assert gone["price"] is None and none["price"] is None and back["price"] is None and set(back["results"].values()) == {None}


def test_a_week_can_be_hidden_and_shown_again(tmp_path):
    def week(n, **more):
        return {"id": str(n), "when": [f"Dec {n}", "EST"], "hidden": False, "why": "", "content": {"group": "week", "budget": 220, "stop_cost": 10, "names": {
            "maxi": "Maxi"}, "mixes": [{"stores": ["maxi"], "goods": 9, "fees": 0, "stops": 0, "total": n, "over": -1, "missing": [], "buy": {}}],
            "stores": [], "items": [], "swaps": [], "with_swaps": None}, **more}
    got = node(tmp_path, f"""
      const moves = [], acts = {{ state: {{}}, move: (i, ...m) => moves.push([i.id, ...m]) }};
      const draw = (items) => weekView(items, [], {{}}, 0, null, acts);
      const a = draw({json.dumps([week(31), week(24), week(17, hidden=True)])}), last = a.kids.at(-1);
      a.all("button").filter((b) => b.text === "Hide")[0].on.click(); last.all("button")[0].on.click();
      console.log(JSON.stringify([a.text, last.text, last.tagName, moves, draw({json.dumps([week(31, hidden=True), week(24)])}).text,
        draw({json.dumps([week(31, hidden=True)])}).text]));""")
    text, last, tag, moves, second, all_ = got
    assert "Prices of Dec 31" in text and last.startswith("Show hidden (1) Dec 17") and tag == "details"
    assert moves == [["31", True, ""], ["17", False, ""]]
    assert "Prices of Dec 24" in second and "All weeks are hidden" in all_


# --- what three "wrong item" suggest ---------------------------------------------------------------------------------

def hidden(n, why="wrong item", **more):
    return find(n, hidden=True, why=why, **more)


def test_a_line_is_suggested_after_three_wrong_items_of_one_plan_item_and_not_before(tmp_path):
    three = [hidden(1), hidden(2), hidden(3)]
    twice = hidden(4)
    twice["content"]["prints"] = three[1]["content"]["prints"]              # the same listing at an earlier price
    cases = [three, three[:2], [*three[:2], twice], [*three[:2], hidden(3, "too far")], [*three[:2], hidden(3, item="RTX 3090")],
             [*three[:2], find(3, why="wrong item")], [hidden(n, item=None) for n in range(4)], []]
    got = node(tmp_path, f"""
      const cases = {json.dumps(cases)}, said = (items, nots) => suggested(items, nots), added = [];
      const acts = {{ state: {{}}, move() {{}}, exclude: (i) => added.push(i) }}, box = view(cases[0], [], {{ nots: [] }}, 0, acts);
      const texts = [box.kids[0].text, view(cases[1], [], {{ nots: [] }}, 0, acts).text];
      const before = [...added];
      box.kids[0].all("button")[0].on.click();
      console.log(JSON.stringify([cases.map((c) => said(c, [])), said(cases[0], ["not radeon pro w7700"]), texts, before, added,
        view(cases[0], [], {{ nots: null }}, 0, acts).text.includes("Add:")]));""")
    says, already, texts, before, added, without_key = got
    assert says == [[W7700], *[[]] * 7] and already == [] and without_key is False
    assert texts[0].startswith(f"Add: not {W7700}? ") and "Add:" not in texts[1]
    assert before == [] and added == [W7700]


def test_accepting_it_edits_the_brief_once_and_nothing_else_does(db, fs, monkeypatch):  # noqa: F811
    agent = make(db)
    was = agents_store.list_agents(db, ME, PAGE_KEYS)[0]["brief"]
    drawn, said, state = [], [], {}
    monkeypatch.setattr(agents_browser.st, "session_state", state)
    monkeypatch.setattr(agents_browser, "_component", lambda: lambda **k: drawn.append(k))
    monkeypatch.setattr(agents_browser, "_locked", lambda user: {})

    def draw():
        agents_browser.show_finds(db, ME, PAGE_KEYS, agents_store.list_agents(db, ME, PAGE_KEYS)[0], lambda *a: said.append(a))
        return drawn[-1]
    assert draw()["data"]["nots"] == [] and agents_store.list_agents(db, ME, PAGE_KEYS)[0]["brief"] == was
    state[f"aiui_agents_results_{agent}"] = SimpleNamespace(exclude={"item": f" {W7700}\n", "n": 1})
    for _ in range(2):
        drawn[-1]["on_exclude_change"]()
    now = agents_store.list_agents(db, ME, PAGE_KEYS)[0]["brief"]
    assert now == {**was, "what": f"{was['what']}\nnot {W7700}"} and draw()["data"]["nots"] == [f"not {W7700.lower()}"]
    assert PAGE_KEYS.brief_mark(MINE, agent, now) != PAGE_KEYS.brief_mark(MINE, agent, was)
    assert "7700" not in repr(stored(fs)) and [ok for ok, _ in said] == [True, True]
    for bad in (None, "x", {"item": ""}, {"item": "x" * 101}, {"item": None}):
        state[f"aiui_agents_results_{agent}"] = SimpleNamespace(exclude=bad)
        drawn[-1]["on_exclude_change"]()
        assert said[-1][0] is False
    assert agents_store.list_agents(db, ME, PAGE_KEYS)[0]["brief"] == now
    with pytest.raises(agents_store.NotFound):
        agents_store.add_not(db, OTHER, PAGE_KEYS, agent, W7700)
    assert owned(ME) == MINE


def test_from_three_wrong_items_to_the_plan_of_the_next_run(think, tmp_path, monkeypatch):  # noqa: F811
    w = think("card")
    monkeypatch.setattr(agents_store.session_store, "firestore", w.fs.module())
    ads = [{"title": f"{W7700} 16GB no {n}", "price": 500.0 + 40 * n} for n in range(3)] + [{"title": "RTX 4060 Ti 16GB", "price": 450.0}]
    items = [{"name": W7700, "price": 550}, {"name": "RTX 4060 Ti 16GB", "price": 480}]
    w.rig.reply.plan, w.rig.reply.judge, w.answers["kijiji"] = planned(items, "GPU 16GB"), everything, kijiji(ads)
    w.agent(what=GPU, target=700.0, sources=["kijiji"])
    w.run()
    items_ = results_of(w)
    assert [r["content"]["item"] for r in items_].count(W7700) == 3
    for r in items_:
        r.update(hidden=r["content"]["item"] == W7700, why="wrong item")
    (item,) = node(tmp_path, f"console.log(JSON.stringify(suggested({json.dumps(items_)}, [])));")
    assert len(w.plans()) == 1
    agents_store.add_not(w.client, ME, KEYS, A, item)
    w.run(4)
    assert len(w.plans()) == 2 and w.plans()[1]["messages"][1]["content"].endswith(f"{GPU}\nnot {W7700}") and plan_of(w)["plan"]


def test_without_a_model_the_line_rules_out_that_product_and_not_its_maker():
    wanted = listings.Wanted(f"Radeon 16GB\nnot {W7700}\nnot RTX 4060 Ti 16GB\nnot a laptop")
    assert wanted.not_these == {"w7700", *listings.words("4060 Ti"), "laptop"} and wanted.query == "Radeon 16GB"
    for title, is_ in (("Radeon RX 7600 XT 16GB", True), (f"{W7700} 16GB", False)):
        assert listings.about(wanted, {"title": title, "price": 5, "location": None, "local": True, "origin": None}) is is_, title


def test_the_tests_know_every_reason(tmp_path):
    assert node(tmp_path, "console.log(JSON.stringify(REASONS));") == REASONS
