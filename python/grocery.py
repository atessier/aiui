"""The grocery planner, a kind of agent of its own: what its owner enters, and all the arithmetic of a week.

Plain Python, no Streamlit, no Firestore and no network, as the page and the runner on the rig both use it. A model
proposes a list and swaps; what things cost, which stores to go to and what a swap saves is worked out here.

A brief is {v, people [{age, allergies, dislikes}], budget, postal, stores {id: {how, fee, minimum}}, stop_cost, max_stores,
items [{id, name, qty, size, by}], gone [names that the owner took off the list]}. Money is counted in whole cents here,
and is dollars in what is stored.
"""
from __future__ import annotations

import math
import re
import secrets
from datetime import date
from itertools import combinations

import places

VERSION = 1
SERVER = "grocery"                  # on the MCP proxy
STORES = {"superc": "Super C", "maxi": "Maxi", "voila": "Voilà"}         # those that a plan can use
# ... and all that the dataset takes prices of
PRICED_AT = {**STORES, "iga": "IGA", "metro": "Metro", "provigo": "Provigo", "walmart": "Walmart", "costco": "Costco"}
HOW = {"in_store": "In store", "delivery": "Delivery", "no": "Not used"}
STOP_COST = 10.0
SCHEDULE = {"every": "week", "day": 3, "at": "09:00"}       # Thursday, when the flyers change; with the owner's zone
PEOPLE_MAX, ITEMS_MAX, NAME_MAX, TEXT_MAX, QTY_MAX, GONE_MAX = 12, 60, 80, 200, 50, 100
MIXES = 3                           # stores in one mix, at most
SWAPS = 5
OWNER, MODEL = "owner", "model"     # `by` of an item: who put it on the list, or changed it last


class Wrong(ValueError):
    """What was entered cannot be used; the sentence says why."""


# --- what the owner enters -------------------------------------------------------------------

def _amount(value, low, high, name):
    """Dollars, as typed or as stored. "1,50" is refused and not guessed at."""
    if isinstance(value, str):
        value = value.strip()
        if not re.fullmatch(r"[0-9]+(?:\.[0-9]{1,2})?", value):
            raise Wrong(f"{name} must be a plain amount, like 200 or 7.50.")
        value = float(value)
    if type(value) not in (int, float) or not low <= value <= high:         # also refuses nan
        raise Wrong(f"{name} must be between {low:,g} and {high:,g}.")
    return round(float(value), 2)


def _whole(value, low, high, name):
    if type(value) is float and value.is_integer():
        value = int(value)
    if type(value) is not int or not low <= value <= high:
        raise Wrong(f"{name} must be a whole number from {low} to {high}.")
    return value


def _text(value, longest, name):
    text = " ".join(str(value or "").split())
    if len(text) > longest:
        raise Wrong(f"{name} can have {longest} characters.")
    return text


def _person(said):
    said = said if isinstance(said, dict) else {}
    return {"age": _whole(said.get("age"), 0, 120, "An age"),
            "allergies": _text(said.get("allergies"), TEXT_MAX, "Allergies"),
            "dislikes": _text(said.get("dislikes"), TEXT_MAX, "Dislikes")}


def _store(name, said):
    said = said if isinstance(said, dict) else {}
    how = said.get("how") or "no"
    if how not in HOW:
        raise Wrong(f"Choose how you use {name}.")
    out = {"how": how, "fee": None, "minimum": None}
    for field, words, high in (("fee", "delivery fee", 100), ("minimum", "minimum order", 500)):
        value = said.get(field)
        if value is None or not str(value).strip():
            if how == "delivery":
                raise Wrong(f"Give the {words} of {name}, 0 if there is none: the store's site does not show it here.")
        elif how == "delivery":
            out[field] = _amount(value, 0, high, f"The {words} of {name}")
        else:               # hidden, and kept as it was if it can be
            try:
                out[field] = _amount(value, 0, high, words)
            except Wrong:
                pass
    return out


def item(said, by=OWNER) -> dict:
    """An item of the list as it is stored."""
    name = _text(said.get("name"), NAME_MAX, "An item")
    if not name:
        raise Wrong("An item needs a name.")
    size = _text(said.get("size"), 20, f"The size of {name}")
    if size and not amount(size):
        raise Wrong(f"The size of {name} must be like 4 L, 454 g, 2 lb or 12 un, or empty.")
    return {"id": said.get("id") if re.fullmatch(r"[0-9a-f]{8}", str(said.get("id") or "")) else secrets.token_hex(4),
            "name": name, "qty": _whole(said.get("qty"), 1, QTY_MAX, f"The quantity of {name}"), "size": size,
            "by": said.get("by") if said.get("by") in (OWNER, MODEL) else by}


def checked(brief) -> dict:
    """The brief as it is stored: these fields and no others. Raises Wrong."""
    people = [_person(p) for p in brief.get("people") or []]
    if not 1 <= len(people) <= PEOPLE_MAX:
        raise Wrong(f"A household has 1 to {PEOPLE_MAX} people.")
    postal = re.sub(r"[\s-]", "", str(brief.get("postal") or "")).upper()
    if not re.fullmatch(r"[A-Z]\d[A-Z](?:\d[A-Z]\d)?", postal):
        raise Wrong("Give a Canadian postal code, or its first three characters, like H2X.")
    said = brief.get("stores") or {}
    stores = {s: _store(name, said.get(s)) for s, name in STORES.items()}
    if not used({"stores": stores}):
        raise Wrong("Choose at least one store.")
    cap = brief.get("max_stores")
    items = [item(i) for i in brief.get("items") or []]
    if len(items) > ITEMS_MAX:
        raise Wrong(f"A list can have {ITEMS_MAX} items.")
    if len({i["id"] for i in items}) < len(items):
        raise Wrong("Two items have the same id.")
    if not str(brief.get("budget") or "").strip():
        raise Wrong("Give a weekly budget.")
    stop = brief.get("stop_cost")
    return {"v": VERSION, "people": people, "budget": _amount(brief["budget"], 1, 5000, "The weekly budget"),
            "postal": f"{postal[:3]} {postal[3:]}".strip(), "stores": stores,
            "stop_cost": _amount(STOP_COST if stop is None else stop, 0, 100, "The cost of one more store stop"),
            "max_stores": None if cap is None else _whole(cap, 1, MIXES, "The most stores"), "items": items,
            "gone": list(dict.fromkeys(_text(g, NAME_MAX, "A name") for g in brief.get("gone") or []))[-GONE_MAX:]}


def used(brief) -> list[str]:
    """The stores in use, in the order of STORES."""
    return [s for s in STORES if brief["stores"].get(s, {}).get("how") in ("in_store", "delivery")]


# --- the list, and who may change what of it --------------------------------------------------------

def edited(brief, rows) -> dict:
    """The brief with its list as the owner left it. What they added or changed is theirs from now on; what they took
    off is not proposed again. Raises Wrong."""
    was, items = {i["id"]: i for i in brief["items"]}, []
    for row in rows:
        old = was.get(row.get("id"))
        new = item({**row, "id": old and old["id"], "by": OWNER})
        same = old and all(new[k] == old[k] for k in ("name", "qty", "size"))
        items.append(old if same else new)
    names = {places.folded(i["name"]) for i in items}
    gone = [i["name"] for i in brief["items"] if places.folded(i["name"]) not in names]
    return checked({**brief, "items": items, "gone": [g for g in [*brief["gone"], *gone] if places.folded(g) not in names]})


def proposed(brief, items) -> dict:
    """The brief with what a model proposed. All that is the owner's stays as it is; of the model's own earlier
    items those of the new proposal take the place. Nothing that the owner took off comes back."""
    kept = [i for i in brief["items"] if i["by"] == OWNER]
    taken = {places.folded(x) for x in [*(i["name"] for i in kept), *brief["gone"]]}
    for new in items:
        name = places.folded(new["name"])
        if name not in taken and len(kept) < ITEMS_MAX:
            taken.add(name)
            kept.append(item({**new, "id": None, "by": MODEL}))
    return checked({**brief, "items": kept})


def swapped(brief, swap) -> dict:
    """The brief with one swap that its owner chose. Raises Wrong if that item is not on the list any more."""
    swap = swap if isinstance(swap, dict) else {}
    if not any(i["id"] == swap.get("item") for i in brief["items"]):
        raise Wrong("That item is not on the list any more.")
    return checked({**brief, "items": [
        item({"name": swap.get("name"), "qty": swap.get("qty"), "size": swap.get("size")}) if i["id"] == swap["item"] else i
        for i in brief["items"]]})


# --- allergies: the names are looked at, whatever a model made of them -------------------------------

_ALLERGENS = [frozenset(words.split()) for words in (
    "milk dairy lait laitier cheese fromage cheddar mozzarella parmesan yogurt yoghurt yogourt yaourt butter beurre cream creme",
    "peanut arachide", "nut noix almond amande cashew cajou walnut pecan hazelnut noisette pistachio pistache",
    "egg oeuf mayonnaise", "wheat gluten ble bread pain pasta pate spaghetti macaroni flour farine bagel tortilla cracker craquelin cereal couscous",
    "soy soya tofu edamame", "fish poisson salmon saumon tuna thon cod morue tilapia sardine",
    "shellfish crustace shrimp crevette crab crabe lobster homard mussel moule scallop petoncle", "sesame tahini hummus houmous", "mustard moutarde")]
_FREE = re.compile(r"\b[\w']+[- ]free\b|\b(?:sans|without|no) [\w']+")


def _words(text):
    return {re.sub(r"(?<=\w{2})[sx]$", "", w) for w in re.findall(r"[a-z]+", _folded(text))}


def _folded(text):
    return places.folded(str(text or "").replace("œ", "oe").replace("Œ", "oe"))


def allergen(people, name) -> str | None:
    """A word of this name that somebody in the household is allergic to, or None. It errs on the side of leaving out:
    "almond milk" is milk here. "gluten-free" is not gluten, but bread that says so has no other word against it."""
    plain = _FREE.sub(" ", _folded(name))
    free = _words(" ".join(_FREE.findall(_folded(name)))) - {"free", "san", "without", "no"}
    for person in people:
        named = _words(person["allergies"]) - {"and", "or", "et", "ou", "the", "all", "de", "la", "le"}
        groups = [g for g in _ALLERGENS if named & g and not free & g]
        if hit := named.union(*groups) & _words(plain):
            return min(hit)
    return None


# --- Canada's Food Guide ------------------------------------------------------------------------------

# Servings a day: vegetables and fruit, grains, milk and alternatives, meat and alternatives. Of the guide of 2007, the last
# one with amounts: that of 2019 has a plate, half of it vegetables and fruit. Between the numbers for men and women.
_GUIDE = ((2, (4, 3, 2, 1)), (4, (5, 4, 2, 1)), (9, (6, 6, 3.5, 1.5)), (14, (7.5, 6.5, 3.5, 2.5)), (19, (8.5, 7, 2, 2.5)), (51, (7, 6.5, 3, 2.5)))
_FOODS = ("vegetables and fruit", "grain products", "milk and alternatives", "meat and alternatives")


def servings(people) -> dict:
    """{food: servings a week} for this household; nobody under 2 is counted, as the guide does not."""
    rows = [next(row for age, row in reversed(_GUIDE) if p["age"] >= age) for p in people if p["age"] >= 2]
    return {food: round(7 * sum(r[n] for r in rows)) for n, food in enumerate(_FOODS)}


# --- how much of it, and what that costs ---------------------------------------------------------------

_N = r"(\d+(?:[.,]\d+)?)"
_SIZE = re.compile(rf"(?:(\d+) ?[x×] ?)?{_N}(?: ?- ?{_N})? ?([a-z]+)", re.I)
_UNITS = {"g": (.001, "kg"), "kg": (1, "kg"), "lb": (.45359237, "kg"), "lbs": (.45359237, "kg"), "oz": (.0283495, "kg"),
          "ml": (.001, "L"), "l": (1, "L"), "un": (1, "un"), "rolls": (1, "rolls"), "roll": (1, "rolls")}
NEAR = 0.1                          # 450 g will do for 454 g: this part of a pack may be missing


def amount(size) -> tuple[float, str] | None:
    """"4 L" -> (4.0, "L"), "12x100 g" -> (1.2, "kg"), "825-875 g" -> its lower end; None if it says no amount."""
    m = _SIZE.fullmatch(str(size or "").strip())
    if not m or m[4].lower() not in _UNITS:
        return None
    by, base = _UNITS[m[4].lower()]
    much = float(m[2].replace(",", ".")) * int(m[1] or 1) * by
    return (much, base) if much > 0 else None


def cents(dollars) -> int:
    return int(math.floor(dollars * 100 + 0.5))


def _cost(row, wanted) -> dict | None:
    """What the item costs by this row of the dataset: {cost, packs}, packs None if it is sold by weight. None if the
    row does not say enough to tell: an unknown size would only look cheap."""
    price, unit = row.get("price"), str(row.get("unit") or "")
    if type(price) not in (int, float) or not 0 < price < 10_000:
        return None
    need = amount(wanted["size"])
    if not row.get("size"):
        per = amount(f"1 {unit}") if unit in ("lb", "kg") else None
        if not (per and need and need[1] == "kg"):
            return None
        return {"cost": cents(price * need[0] * wanted["qty"] / per[0]), "packs": None}
    packs = wanted["qty"]
    if need:
        pack = amount(f"{row['size']} {unit}")
        if not pack or pack[1] != need[1]:
            return None
        packs = max(1, math.ceil(need[0] * wanted["qty"] / pack[0] - NEAR - 1e-9))
    least = row.get("min_qty")
    packs = max(packs, least if type(least) is int else 1)      # "3 for $9": what one alone costs is not known
    return {"cost": cents(price) * packs, "packs": packs}


_FROM = {"receipt": "receipt", "photo": "photo", "by_hand": "typed in", "browser": "store's site"}


def aged(row, today: date) -> str:
    """Where a price is from and how old it is: "flyer this week", "regular, receipt Dec 22"."""
    if row.get("kind") == "flyer":
        return "flyer this week"
    try:
        seen = date.fromisoformat(str(row.get("seen_at"))[:10])
    except ValueError:
        return "regular, of an unknown day"
    year = f", {seen.year}" if seen.year != today.year and (today - seen).days > 180 else ""
    return f"regular, {_FROM.get(row.get('source'), 'unknown source')} {seen:%b} {seen.day}{year}"


def offer(answer, wanted, today: date) -> dict:
    """What a store asks for an item, out of its part of the answer of price(): {cost, packs, price, product, size, said}, or {why}
    there is no price. A flyer that is valid today goes before a regular price, as in the dataset's own `best`; of flyers the
    cheapest for the whole amount; of regular prices one of the size that is asked, then the latest."""
    answer = answer if isinstance(answer, dict) else {}
    rows = [r for r in answer.get("matches") or [] if isinstance(r, dict)]
    found = [(r, c) for r in rows if (c := _cost(r, wanted))]
    if not found:
        if rows:
            why = "its size is not one to compare"
        elif answer.get("in_flyer_without_price"):
            why = "in the flyer, without a price that can be read"
        else:
            near = next((r.get("product") for r in answer.get("similar") or [] if isinstance(r, dict)), None)
            why = f"only something similar: {near}" if near else "no price"
        return {"why": why}
    flyers = [x for x in found if x[0].get("kind") == "flyer"]
    need = amount(wanted["size"])

    def other_size(row):
        pack = amount(f"{row.get('size')} {row.get('unit')}")
        return bool(need and pack and abs(pack[0] - need[0]) > need[0] * NEAR)
    row, cost = min(flyers, key=lambda x: x[1]["cost"]) if flyers else min(
        found, key=lambda x: (other_size(x[0]), x[0].get("age_days") or 0, x[1]["cost"]))
    size = " ".join(str(row[k]) for k in ("size", "unit") if row.get(k))
    return {**cost, "price": row["price"], "product": str(row.get("product") or wanted["name"]),
            "size": size if row.get("size") else f"per {size}", "said": aged(row, today)}


# --- which stores ------------------------------------------------------------------------------------------

_STATES = 6_000                      # sums that _assigned() keeps apart, at most


def _assigned(costs, stores, least, step=1) -> dict | None:
    """{item: store}: the cheapest way to buy all of it at these stores, so that each of them has something to sell and those of `least`
    {store: cents} their minimum order. None if there is no such way. Exact, but if a long list and high minimums make too many sums:
    then they are counted in steps of some cents, rounded down, so that what comes out can be ordered and may cost a little more."""
    sold = {i: [s for s in stores if s in its] for i, its in costs.items() if any(s in its for s in stores)}
    buy = {i: min(at, key=lambda s: costs[i][s]) for i, at in sold.items()}
    if set(buy.values()) == set(stores) and all(sum(costs[i][s] for i, s in buy.items() if s == d) >= m for d, m in least.items()):
        return buy
    need = tuple(math.ceil(m / step) if (m := least.get(s)) else 0 for s in stores)
    # {(what was bought at each store so far, up to its minimum; whether anything was): (the cost, how)}
    ways = {((0,) * len(stores), (False,) * len(stores)): (0, None)}
    for i, at in sold.items():
        new = {}
        for (sums, some), (cost, how) in ways.items():
            for s in at:
                n, price = stores.index(s), costs[i][s]
                state = ((*sums[:n], min(need[n], sums[n] + price // step), *sums[n + 1:]), (*some[:n], True, *some[n + 1:]))
                if state not in new or cost + price < new[state][0]:
                    new[state] = cost + price, (how, i, s)
        if len(new) > _STATES:
            return _assigned(costs, stores, least, step * 2)
        ways = new
    _, how = ways.get((need, (True,) * len(stores)), (0, None))
    found = {}
    while how:
        how, i, s = how
        found[i] = s
    return {i: found[i] for i in sold} if found else None


def _sum(brief, costs, stores, buy) -> dict:
    """What a way to shop costs, all in cents. `missing`: items without a price at any of these stores."""
    fees = sum(cents(brief["stores"][s]["fee"]) for s in stores if brief["stores"][s]["how"] == "delivery")
    in_person = sum(brief["stores"][s]["how"] == "in_store" for s in stores)
    stops = cents(brief["stop_cost"]) * max(0, in_person - 1)
    goods = sum(costs[i][s] for i, s in buy.items())
    return {"stores": list(stores), "goods": goods, "fees": fees, "stops": stops, "total": goods + fees + stops,
            "missing": [i for i in costs if i not in buy], "buy": buy}


def _minimum(brief, store) -> int:
    its = brief["stores"][store]
    return cents(its["minimum"]) if its["how"] == "delivery" else 0


def alone(brief, costs, store) -> dict:
    """The whole list at one store. `short`: how much is missing to the minimum order of a delivery."""
    got = _sum(brief, costs, [store], {i: store for i, its in costs.items() if store in its})
    return {**got, "short": max(0, _minimum(brief, store) - got["goods"])}


def rank(way):
    """What is missing comes first: a mix without a price for the milk is not cheaper, it is incomplete."""
    return len(way["missing"]), way["total"], len(way["stores"])


def mixes(brief, costs, among=None) -> list[dict]:
    """The best way to shop at 1, 2 and 3 stores, the best of these first. `costs`: {item id: {store: cents}}, with every item of the
    list. Every combination of the stores is looked at; at each store of a mix something is bought, and one that does not reach the
    minimum order of a delivery cannot be ordered."""
    stores, best = among or used(brief), []
    for n in range(1, min(len(stores), MIXES if among else brief["max_stores"] or MIXES) + 1):
        ways = []
        for some in combinations(stores, n):
            buy = _assigned(costs, some, {s: m for s in some if (m := _minimum(brief, s))})
            if buy:
                ways.append(_sum(brief, costs, some, buy))
        if ways:
            best.append(min(ways, key=rank))
    return sorted(best, key=rank)


# --- over the budget ----------------------------------------------------------------------------------------

def swaps(brief, costs, best, asked, deals, today) -> tuple[list[dict], int]:
    """(the swaps that save the most, their total together in cents). `asked`: [{item, deal, qty, name, why}] as a model proposed them, `deals`
    {number: (store, row)}. What each saves is worked out here, at the stores of the best mix: one that saves nothing is left out."""
    its, good = {i["id"]: i for i in brief["items"]}, {}

    def total(costs):
        ways = mixes(brief, costs, best["stores"])
        return ways[0]["total"] if ways and len(ways[0]["missing"]) <= len(best["missing"]) else None
    for said in asked:
        old, (store, row) = its.get(said.get("item")), deals.get(said.get("deal"), (None, None))
        if not old or old["id"] not in best["buy"] or store not in best["stores"]:
            continue
        size = " ".join(str(row[k]) for k in ("size", "unit") if row.get(k)) if row.get("size") else ""
        need, pack = amount(old["size"]), amount(size)
        if need and (not size and row.get("unit") in ("lb", "kg") or pack and pack[1] == need[1]):
            new = {"qty": old["qty"], "size": old["size"]}          # the same amount, whatever the model says
        elif size:
            new = {"qty": said.get("qty"), "size": size if pack else ""}
        else:
            continue
        try:
            new = item({**new, "name": said.get("name")})
        except Wrong:
            continue
        if allergen(brief["people"], f"{new['name']} {row.get('product')} {row.get('name_en') or ''}"):
            continue
        cost = _cost(row, new)
        after = cost and total({**costs, old["id"]: {store: cost["cost"]}})
        if after is None or after >= best["total"]:
            continue
        found = {"item": old["id"], "from": old["name"], "name": new["name"], "qty": new["qty"], "size": new["size"], "store": store,
                 "product": str(row.get("product") or ""), "cost": cost["cost"], "saves": best["total"] - after, "why": said.get("why") or "",
                 "said": aged({**row, "kind": "flyer"}, today)}
        if old["id"] not in good or good[old["id"]]["saves"] < found["saves"]:
            good[old["id"]] = found
    some = sorted(good.values(), key=lambda s: -s["saves"])[:SWAPS]
    return some, total({**costs, **{s["item"]: {s["store"]: s["cost"]} for s in some}}) if some else best["total"]
