"""What a search gave, as records; what they are to a brief; and what a listing is known by.

Plain code, no model and no network. A record is a dict: site (the source as people read it),
key (site and listing id, for the fingerprint), title, price (CAD, or None), usd (what the price is
in US dollars, if it is said in them: in_cad() converts it), location (text or
None), link, text (all there is to read of it), unsure (the price could not be read plainly),
at (the site's name, where `site` does not tell it), local (it is picked up, so the area counts; else it is shipped), origin (where it ships from, as it says itself if origin_stated, else as its price or site suggests: "ca",
"us", or None if it does not say).
"""
from __future__ import annotations

import math
import re
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

import agent_format
import places

SITES = agent_format.SITES
LOCAL = frozenset({"kijiji", "facebook_marketplace"})
TITLE_MAX = 300
BRANDS = frozenset("""nvidia geforce amd radeon intel asus msi gigabyte evga zotac pny sapphire xfx powercolor asrock palit
gainward inno3d dell hp lenovo acer apple samsung sony lg canon nikon""".split())
_HOSTS = {"kijiji.ca": "kijiji", "ebay.ca": "ebay_ca", "ebay.com": "ebay_ca", "facebook.com": "facebook_marketplace",
          "bestbuy.ca": "bestbuy_ca", "newegg.ca": "newegg_ca", "canadacomputers.com": "canadacomputers",
          "staples.ca": "staples_ca", "costco.ca": "costco_ca"}


# --- records ---------------------------------------------------------------------------

_SAYS_FROM = re.compile(
    r"(?<!not )(?<!n't )(?<!never )(?<!pas )\b(?i:ship(?:s|ped|ping)?|dispatched|sent|exp[ée]di[ée]e?s?|envoy[ée]e?s?)(?i: (?:only|directly|fast|free|quickly))?"
    r" (?i:from|du|des|depuis(?: les?)?)(?: (?i:within|the|our))?(?: [^\W\d][\w.' -]{1,30},)? ?"
    r"(?:(?P<ca>(?i:canada))|(?P<us>USA?\b|U\.S\.|(?i:united states|[ée]tats-unis)))(?!\w)")


def _from(text, link, currency, seller="") -> dict:
    """{origin}, and {origin_stated: True} if the listing itself says where it ships from; else it is only taken for that."""
    said = {m.lastgroup for m in _SAYS_FROM.finditer(" ".join(str(text or "").split()))}
    if len(said) == 1:
        return {"origin": said.pop(), "origin_stated": True}
    return {"origin": _origin(link, currency, seller)}


def _origin(link, currency, seller=""):
    """Where an offer is taken to ship from, by what it shows: a .ca site, or a price in Canadian dollars, is
    Canada; one in US dollars the US. A bare "$" does not say."""
    if _parts(link)[1].endswith(".ca") or re.search(r"\.ca\b", str(seller), re.I) or currency == "CAD":
        return "ca"
    return "us" if currency == "USD" else None


def _parts(link):
    try:
        url = urlsplit(str(link or ""))
        host = (url.hostname or "").removeprefix("www.").removeprefix("m.")
        return (url, host) if url.scheme in ("https", "http") and host else (None, "")
    except ValueError:
        return None, ""


def _asin(link):
    """The number of a product in an address of Amazon, or None."""
    url, host = _parts(link)
    found = url is not None and host in ("amazon.ca", "amazon.com") and re.search(
        r"/(?:dp|gp/product)/([A-Z0-9]{10})(?:/|$)", url.path)
    return found[1] if found else None


def key_of(site, link, listing_id=None):
    """(site, listing id) that stays the same from one search to the next, or None. The site
    comes from the link, so that an ad found on Kijiji and on the web is one."""
    url, host = _parts(link)
    if url is None:
        return None
    site = _HOSTS.get(host, site if site != "web" else host)
    found = re.search(r"/(\d{6,})/?$", url.path) or re.search(r"/(?:itm|item)/(?:[^/]+/)?(\d{6,})", url.path)
    if found:
        return site, found.group(1)
    if asin := _asin(link):
        return host, asin
    if listing_id and site != host:
        return site, str(listing_id)
    kept = sorted((k, v) for k, v in parse_qsl(url.query)
                  if not re.match(r"utm_|ref$|ref_|gclid|fbclid|hash$|_trk|src$|source$", k, re.I))
    return site, f"{host}{url.path.rstrip('/')}" + (f"?{urlencode(kept)}" if kept else "")


def _kijiji_place(link):
    """The city in the address of a Kijiji ad: /v-category/CITY/title/id."""
    url, host = _parts(link)
    steps = [unquote(s) for s in url.path.split("/") if s] if host == "kijiji.ca" else []
    return steps[1].replace("-", " ") if len(steps) >= 4 and steps[0].startswith("v-") else None


_LISTED = re.compile(r"\b(?:listed|publi[ée]e?|mise? en vente|affich[ée]e?)\b[^\n·|]{0,40}?(?<!\w)(?:in|à) "
                     r"([^\W\d][^,\n·|]{1,40}(?:, ?[A-Z]{2}\b)?)", re.I)


def _listed_in(text):
    """The place in how Marketplace says it: "Listed 3 days ago in Montréal, QC"; None if it does not."""
    found = _LISTED.search(str(text or ""))
    return found[1].strip() if found else None


def _amount(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value), 2) if math.isfinite(value) and 0 < value < 10_000_000 else None


def from_ads(site, ads) -> list[dict]:
    """The records of a fetch_search answer."""
    out = []
    for ad in ads if isinstance(ads, list) else []:
        if not isinstance(ad, dict) or not str(ad.get("title") or "").strip():
            continue
        key = key_of(site, ad.get("url"), ad.get("id"))
        if not key:
            continue
        title = " ".join(str(ad["title"]).split())[:TITLE_MAX]
        place = ad.get("location") if isinstance(ad.get("location"), str) else None
        price, currency = ad.get("price"), None
        if isinstance(price, str):          # as the page has it: "CA$2,000 · In stock"
            price, _, currency = price_in(price)
        price = _amount(price)
        out.append({"site": SITES.get(site, site), "key": key, "title": title, "link": ad["url"],
                    "price": None if currency == "USD" else price, "usd": price if currency == "USD" else None,
                    "text": title, "unsure": False,
                    "location": _listed_in(place) or place or _kijiji_place(ad["url"]), "local": site in LOCAL,
                    **({"origin": None} if site in LOCAL else {"origin": "ca", **(     # the shops of fetch_search are Canadian
                        said if (said := _from(title, "", None))["origin"] else {})})})
    return out


def from_offers(offers) -> list[dict]:
    """The records of a shopping_search answer, one for each offer, whoever sells. Their links may be Google's and
    change, or be missing, so such an offer is known by its seller and title."""
    out = []
    for offer in offers if isinstance(offers, list) else []:
        seller, title = str(offer.get("seller") or ""), " ".join(str(offer.get("title") or "").split())[:TITLE_MAX]
        url, host = _parts(offer.get("link"))
        if not title:
            continue
        link = offer["link"] if url else ""
        price, currency = offer.get("price"), offer.get("currency")
        if isinstance(price, str):          # "$649.99 used": more than the price is written there
            price, _, currency = price_in(price)
        said = currency if price is not None else None
        currency = currency or "CAD"        # a bare number: the search is made for Canada
        key, ebay = key_of("web", link), places.folded(seller).startswith("ebay")
        if not key or re.match(r"google\.", host) or key[0] == "ebay_ca" and not key[1].isdigit():
            key = ("ebay_ca" if ebay else "shop", f"{places.folded(seller)}|{places.folded(title)}")
        out.append({"site": seller[:100] or host or "Shopping search", "offer": True, "key": key, "title": title, "link": link, "text": title,
                    "price": _amount(price) if currency == "CAD" else None,
                    "usd": _amount(price) if currency == "USD" else None,
                    "unsure": False, "location": None, "local": False,
                    **_from(f"{title}\n{offer.get('delivery') or ''}", link, said, seller)})
    return out


def records(site, found) -> list[dict]:
    """The records of what a search of this site gave."""
    make = {"web": from_web, "shopping": from_offers}.get(site)
    return make(found) if make else from_ads(site, found)


_NUM = r"\d{1,3}(?:[ ,\u00a0\u202f]\d{3})+(?:[.,]\d{2})?|\d+(?:[.,]\d{2})?"
_PRICE = re.compile(rf"(?P<mark>US ?|USD ?|U\.S\. ?|CA ?|CAD ?|C)?\$ ?(?P<a>{_NUM})(?!\d)"
                    rf"|(?<![\d.,$])(?P<b>{_NUM}) ?\$(?P<after> ?USD?\b)?", re.I)
_NOT_ONE = re.compile(r"\s*(?:/|per |par |a month|monthly|off\b|de rabais|-\s*\$?\d)", re.I)


def _currency(m, text):
    """"USD" or "CAD", as this price in the text is marked, before or after it; None if it is not."""
    mark = (m.group("mark") or "").strip().upper()
    after = re.match(r" ?(?:(USD?|U\.S\.)|CAD?|CDN)\b", text[m.end():], re.I)
    if mark.startswith("U") or m.group("after") or after and after[1]:
        return "USD"
    return "CAD" if mark or after else None


def currency_in(text):
    """"USD" or "CAD" if the prices in the text are said to be that, and that alone; else None."""
    seen = {_currency(m, text) for m in _PRICE.finditer(text)}
    return seen.pop() if len(seen) == 1 else None


def price_in(text):
    """(price or None, whether it is unsure, "USD" or "CAD"): sure only when the text has exactly one
    amount, and not a monthly one, a rebate or a range. What is not marked is taken for Canadian."""
    seen, odd = set(), False
    for m in _PRICE.finditer(str(text or "")):
        if _NOT_ONE.match(text[m.end():]):
            odd = True
        elif amount := _amount(float(_number(m))):
            seen.add((amount, _currency(m, text) or "CAD"))
    price, currency = seen.pop() if len(seen) == 1 and not odd else (None, "CAD")
    return price, price is None, currency


def _number(m) -> str:
    number = re.sub(r"[ \u00a0\u202f]", "", m.group("a") or m.group("b"))
    return re.sub(r",(?=\d{3})", "", number).replace(",", ".")


def has_amount(text) -> bool:
    return bool(_PRICE.search(str(text)))


def set_price(record, price) -> None:
    """The price that a model read in the record's text, in the currency the text gives it in."""
    said = {_currency(m, record["text"]) for m in _PRICE.finditer(record["text"])
            if price is not None and float(_number(m)) == price}
    record["price"], record["usd"] = (None, price) if said == {"USD"} else (price, None)


def in_cad(record, rate) -> None:
    """The price in Canadian dollars of what is sold in US dollars."""
    if record.get("usd"):
        record["price"] = round(record["usd"] * rate, 2)


def from_web(results) -> list[dict]:
    """The records of a web_search answer. Their prices are in the text, if anywhere."""
    out = []
    for r in results if isinstance(results, list) else []:
        if not isinstance(r, dict) or not str(r.get("title") or "").strip():
            continue
        key = key_of("web", r.get("url"))
        if not key:
            continue
        title = " ".join(str(r["title"]).split())[:TITLE_MAX]
        text = f"{title}\n{' '.join(str(r.get('snippet') or '').split())}"[:1500]
        price, unsure, currency = price_in(text)
        usd = currency == "USD"
        place = _kijiji_place(r["url"]) or (_listed_in(text) if "facebook.com" in _parts(r["url"])[1] else None)
        out.append({"site": "Web", "at": _parts(r["url"])[1], "key": key, "title": title, "link": r["url"], "price": None if usd else price,
                    "usd": price if usd else None,
                    "text": text, "unsure": unsure, "location": place, "amazon": _parts(r["url"])[1] in ("amazon.ca", "amazon.com"), "local": _HOSTS.get(_parts(r["url"])[1]) in LOCAL,
                    **_from(text, r["url"], currency_in(text))})
    return out


# --- the same thing at several sellers, and sellers nobody wants ------------------------------------------

SAME_PRICE = 1.05


def together(records) -> list[dict]:
    """These records, in their order, with those of the same product in one: `also` of the cheapest has
    the others. The same: shipped, the same words and numbers in the title, and within 5% of its price."""
    records = list(records)
    firsts, others = {}, set()
    for r in sorted(records, key=lambda r: (r["price"] is None, r["price"] or 0)):
        r["also"] = []
        its = frozenset(words(r["title"])) - _STOP
        if not r["local"] and r["price"] is not None and its:
            first = next((f for f in firsts.get(its, []) if r["price"] <= round(f["price"] * SAME_PRICE, 2)), None)
            if first:
                first["also"].append(r)
                others.add(id(r))
            else:
                firsts.setdefault(its, []).append(r)
    return [r for r in records if id(r) not in others]


def also_at(record) -> list[str]:
    """["also at: ..."] with the other sellers of the same thing, or nothing."""
    first, others = seller(record), {}
    for r in record.get("also") or []:
        if seller(r) != first:
            others.setdefault(seller(r), _money(r["price"]))
    return ["also at: " + ", ".join(f"{name} ({price})" for name, price in others.items())] if others else []


def seller(record) -> str:
    return record.get("at") or record["site"]


_NO_BUNDLES = re.compile(r"\b(?:no|not|without)(?: an?| any)? bundles?\b|\bpas de (?:bundles?|lots?|ensembles?)\b", re.I)


def no_bundles(what) -> bool:
    return bool(_NO_BUNDLES.search(str(what)))


_NOT_FROM = re.compile(r"\b(?:(?:not|nothing|never|none) from|pas (?:de )?chez)[ :]+((?:[^.,;\n]|[.](?=\w)|, ?(?! ?(?:no|not|must)\b))+)", re.I)


def not_from(what) -> list[str]:
    """The sellers that a brief does not want: "not from Best Buy, Walmart or eBay"."""
    return [name for m in _NOT_FROM.finditer(str(what)) for part in re.split(r",|/|&|\b(?:or|nor|and|ou|et|ni)\b", m[1])
            if (name := places.folded(part))]


def is_from(name, unwanted) -> bool:
    """Whether a seller is one of these: "Best Buy Canada" and "bestbuy.ca" are "best buy"."""
    said = places.folded(name)
    return any(f" {u} " in f" {said} " or len(u) >= 4 and said.replace(" ", "").startswith(u.replace(" ", ""))
               for u in map(places.folded, unwanted) if u)


# --- what a brief asks for ----------------------------------------------------------------

_STOP = set("""a an and any are as at be better best buy by cad cheap condition find for from good great i
in is it like look looking me my need new of on one or please search second hand something that the these this to
under used want wanted with would au aux avec bon bonne ce cette cherche dans de des du en est et etat je la le
les leur meilleur meilleure mon moins neuf neuve occasion ou par plus pour prix qui recherche sous sur
un une usage usagee usages veux""".split())
_UNITS = {"go": "gb", "gig": "gb", "gigs": "gb", "to": "tb", "mo": "mb"}
_WHOLE = set("""pc computer ordinateur desktop tower tour setup workstation laptop bundle lot combo
ensemble build rig""".split())
_SPARE = re.compile(r"\b(?:for|pour)(?: (?:a|un|une|your|votre|gaming))? (?:pc|computer|ordinateur|desktop|laptop|tower)s?\b")
_WANTED = re.compile(r"^(?:wanted|wtb|iso|looking (?:for|to buy)|(?:je |on )?(?:re)?cherche|achete|i buy|we buy)\b")
_BROKEN = re.compile(r"\b(?:broken|(?<!looking )(?<!search )(?<!shop )for (?:spare )?parts|(?:not|non) (?:working|functional|fonctionnel(?:le)?)"
                     r"|(?:doesn t|does not|won t) (?:work|turn on|boot)|defective|as is|pour (?:les |des )?pieces"
                     r"|ne (?:fonctionne|marche|s allume) (?:pas|plus)|defectueu(?:x|se)|brisee?s?|tel(?:le)?s? quel(?:le)?s?)\b")
_NOT_BROKEN = re.compile(r"\b(?:no|not|nothing|never|without|avoid|dont|don t want|pas|sans|non|rien|aucune?|jamais)(?: \w+){0,2} $")
_EMPTY = re.compile(r"\b(?:box only|empty box|boite (?:seulement|vide))\b")


def broken(text) -> bool:
    """Whether it says that the thing is broken, for parts or sold as it is, in English or French; not
    when it denies that ("not for parts"). Of a brief: whether it asks for such things."""
    for part in re.split(r"[.,;:!?()\n]", re.sub(r"['’]", " ", str(text or ""))):
        said = places.folded(part)
        if any(not _NOT_BROKEN.search(said[:m.start()]) for m in _BROKEN.finditer(said)):
            return True
    return False


def words(text) -> list[str]:
    """The words of a text in one form: "16 Go" is 16gb, "4060 Ti" is 4060ti, a kit of
    "2x16GB" is also 32gb, and a plural is its singular."""
    text = re.sub(r"(\d)[.,](?=\d)", r"\1p", str(text or ""))
    text = places.folded(text)
    text = re.sub(r"\b(\d+(?:p\d+)?) ?(gb|go|gigs?|tb|mb|ghz|mhz|hz|kwh|wh|kg|mm)\b|\b(\d+(?:p\d+)?)(to|mo|w|v)\b",
                  lambda m: (m[1] or m[3]) + _UNITS.get(m[2] or m[4], m[2] or m[4]), text)
    text = re.sub(r"\b(\d+) ?x ?(\d+)(gb|tb)\b", lambda m: f"{int(m[1]) * int(m[2])}{m[3]} {m[2]}{m[3]}", text)
    text = re.sub(r"\b([a-z]{0,3}\d{3,4}) ?(ti super|ti|super|xtx|xt|gre)\b", lambda m: m[1] + m[2].replace(" ", ""), text)
    return [w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") and w.isalpha() else w
            for w in text.split()]


_SIZE = re.compile(r"(\d+(?:p\d+)?)(gb|tb|mb|ghz|mhz|hz|kwh|wh|kg|mm|w|v)")
def is_size(word) -> bool:
    return bool(_SIZE.fullmatch(word))


_YEAR = re.compile(r"(?:19|20)\d\d")


_NOT_THIS = re.compile(r"\b(?:no|not|without|except|sans|sauf|pas de|pas)(?: an?| une?| the| le| la)? "
                       r"(\S+(?: (?:gb|go|ti)\b)?)")
# "no more than 400", "not working is fine": these say nothing of what is for sale
_NOT_A_THING = set(words("""more less over above under older newer working rush problem issue matter only
necessary necessarily needed plus moins presse probleme important fonctionnel""")) | _STOP


# Words that say one thing together: "mid-range", and a number with what it counts ("4 RAM slots").
_LETTERS = r"[^\W\d_]+"
_TOGETHER = re.compile(rf"\b{_LETTERS}(?:-{_LETTERS})+\b"
                       rf"|(?<![\w.,-])\d{{1,2}}\s+(?!(?:gb|go|tb|to|mb|mo|ti|xt|x|hz|w|v|kg|mm)\b)"
                       rf"(?:{_LETTERS}\s+)?{_LETTERS}s\b", re.I)


FILLER = _NOT_A_THING | set("minimum maximum least most up must have has some gpu item product".split())


def _not_model(line) -> set[str]:
    """{"w7700"} of a line "not Radeon Pro W7700", which says one product: the others of its maker are not meant. Nothing
    of any other line."""
    said = re.fullmatch(r"\s*not ([^,;:]{1,120})", str(line), re.I)
    return {w for w in words(said[1]) if len(w) > 2 and re.search(r"\d", w) and not is_size(w)} if said else set()


class Wanted:
    """What to look for, read from the first line of the brief's text."""

    def __init__(self, what: str):
        self.broken_too = broken(what)
        what = _NOT_FROM.sub("", str(what))         # not_from() reads that
        line = next((x for x in str(what).splitlines() if x.strip()), "")[:300]
        said = places.folded(line)
        # what it must not be may be said in the lines after it too
        self.not_these = {w for part in str(what).splitlines() for w in _not_model(part) or (
            w for m in _NOT_THIS.finditer(places.folded(part)) for w in words(m[1]))} - _NOT_A_THING
        self.phrases = {}           # as written: its words
        for m in _TOGETHER.finditer(line):
            its = words(m[0])
            if not self.not_these & set(its) and not (m[0][0].isdigit() and _STOP & set(its)):
                self.phrases[m[0]] = its
        alone = line
        for phrase in self.phrases:
            alone = alone.replace(phrase, " , ")
        line_words = [w for w in dict.fromkeys(words(alone))
                      if w not in self.not_these and w not in ("no", "not", "without", "except", "san", "sauf", "pas")]
        self.sizes = [w for w in line_words if _SIZE.fullmatch(w) or _YEAR.fullmatch(w)]
        self.models = [w for w in line_words if w not in self.sizes and len(w) >= 3
                       and any(c.isdigit() for c in w)]
        self.words = [w for w in line_words if w.isalpha() and len(w) > 1 and w not in _STOP]
        self.asked = {*self.words, *(w for its in self.phrases.values() for w in its)}
        self.any_model = bool(re.search(r"\b(?:or|ou)\b", said)) or "/" in line
        # as it was written, for the sites: the first words that say something
        kept = [w for w in re.findall(r"[\w.\-]+", line) if places.folded(w) and places.folded(w) not in _STOP
                and not set(words(w)) & self.not_these
                and places.folded(w) not in ("no", "not", "without", "except", "sans", "sauf", "pas")]
        self.query = " ".join(kept[:8])


    def unsaid(self, title) -> list[str]:
        """The words and phrases that a title does not have. What every computer has in it,
        a whole computer need not say."""
        have = set(words(title))
        if self.words and set(self.words) <= have | _IN_A_PC and _is_pc(title):
            have |= _IN_A_PC
        return [w for w in self.words if w not in have] + [
            shown for shown, its in self.phrases.items()
            if not set(its) <= have and "".join(its) not in have]


# --- computers, shops and categories ------------------------------------------------------------

_IN_A_PC = set("""motherboard mainboard cpu processor processeur ram memory memoire psu fan
case boitier atx""".split())
# Of a computer only when the title also names a part of one: a tower, a case and a "tour"
# are other things too.
_HOUSING = set("tower tour boitier case graveur".split())
_PART = re.compile(r"cpu|motherboard|mainboard|processeur|processor|ram|ryzen|i[3579]|xeon|celeron|pentium")
_PC = r"(?:pc|ordinateur|computer|desktop|tower|tour)"
_PC_SAID = re.compile(rf"\b{_PC} (?:complete?|gamer|gaming|de bureau)\b"
                      rf"|\b(?:complete|gaming|gamer|desktop) (?:pc|computer|desktop|tower)\b"
                      rf"|\b{_PC}\b(?=.*\b(?:{_PART.pattern})\b)|\b(?:{_PART.pattern})\b.*\b{_PC}\b")
_WITH_A_PC = (r"(?:case|boitier|desk|table|chair|chaise|speakers?|haut parleurs?|monitor|ecran|moniteur|keyboard|clavier"
              r"|mouse|souris|headset|casque|cables?|bag|sac|backpack|stand|support|cooler|fans?|parts|pieces|accessor\w+)")
_BESIDE = re.compile(rf"\b{_WITH_A_PC}\b")
_AFTER = re.compile(rf" ?{_WITH_A_PC}\b")


def _plain(text) -> str:
    """folded(), with a comma where the text has a mark that parts one thing from the next."""
    text = re.sub(r"['’]", " ", str(text))
    return " , ".join(places.folded(x) for x in re.split(r"[,+/&()|;:]|\s-\s|\.\s", text) if places.folded(x))


def _is_pc(title) -> bool:
    """Whether it is a whole computer, and not something that goes with one. A laptop is not:
    its parts are of no use to who looks for a part."""
    whole = _SPARE.sub(" ", _plain(title))
    if re.search(r"\b(?:laptop|portable|notebook)s?\b", whole):
        return False
    for part in re.split(r" , | and | et | with | avec ", whole):
        said = _PC_SAID.search(part)
        if said and not _BESIDE.search(part[:said.start()]) and not _AFTER.match(part[said.end():]):
            return True
    # "Dell tower, i5": the part is named after a comma
    return bool(re.search(rf"\b{_PC}\b", whole) and _PART.search(whole) and not _BESIDE.search(whole))


_KINDS = re.compile(r"(?<!\d )\b(?:computers|ordinateurs|laptops|portables|desktops|pcs|parts|pieces|components|composants"
                    r"|cpus|processors|processeurs|motherboards|cartes|cards|gpus|cases|boitiers|supplies|alimentations"
                    r"|monitors|ecrans|moniteurs|printers|imprimantes|accessories|accessoires|consoles|phones"
                    r"|telephones|tablets|tablettes|tires|pneus|wheels|roues|furniture|meubles)\b")
_SHOP = re.compile(r"\b(?:(?:we|i) (?:sell|repair|fix|carry|stock|build)|nous (?:vendons|reparons|achetons|offrons)"
                   r"|(?:visit|come to) our|our (?:store|shop)|notre (?:magasin|boutique)|(?:magasin|boutique) (?:de|d)"
                   r"|(?:computer|pc|laptop|phone|electronics|parts) (?:store|shop|repairs?)"
                   r"|(?:large|wide|huge|big|great) selection|(?:grande?|vaste) (?:selection|choix)|all kinds of"
                   r"|toutes sortes de|reparation (?:de|d))\b")
_CATEGORY = re.compile(r"/(?:category|categories|categorie|c|collections?|departments?|browse|search|sch|b)(?:/|$)|/b-", re.I)
_PRODUCT = re.compile(r"/(?:products?|p|itm|item|dp)/", re.I)


def is_shop(record) -> bool:
    """Whether it is a shop or a category and not one thing for sale: several kinds in the plural
    (but "2 fans" are two fans), what only a shop says, or on the web the address of a category."""
    title = _plain(record["title"])
    if len(set(_KINDS.findall(title))) >= 3 or _SHOP.search(title.replace(" , ", " ")):
        return True
    url, _ = _parts(record.get("link")) if record.get("site", "Web") == "Web" else (None, "")
    return url is not None and bool(_CATEGORY.search(url.path)) and not _PRODUCT.search(url.path)


def _shown(word):
    m = _SIZE.fullmatch(word)
    return f"{m[1].replace('p', '.')} {m[2].upper()}" if m else word


def _money(value):
    return f"${value:,.2f}".removesuffix(".00")


def about(wanted: Wanted, record) -> bool:
    """Whether this can be what is wanted at all, by its title."""
    have = set(words(record["title"]))
    if broken(record.get("text") or record["title"]) and not wanted.broken_too:
        return False
    if _EMPTY.search(places.folded(record["title"])) or wanted.not_these & have or not for_sale(record):
        return False
    if wanted.models:
        return bool(set(wanted.models) & have)
    asked = len(wanted.words) + len(wanted.phrases) + len(wanted.sizes)
    missing = len(wanted.unsaid(record["title"])) + sum(w not in have for w in wanted.sizes)
    return 0 < asked and missing < asked and missing * 2 <= asked


def _abroad(record) -> list[str]:
    return [f"US{_money(record['usd'])}: may add shipping and duties"] if record.get("usd") else []


def for_sale(record) -> bool:
    """Whether it is one thing that somebody sells: no shop, and nobody who wants to buy."""
    return not _WANTED.search(places.folded(record["title"])) and not is_shop(record)


_SHIPS = {"ca": ("ca",), "us": ("ca", "us"), "any": ("ca", "us")}      # and what does not say, as partial
_FROM = {"ca": "Canada", "us": "the US"}


def limits(brief) -> tuple[float, float]:
    """The most that a single item, and that a bundle, may cost."""
    stretch = brief.get("stretch", 20.0)
    return round(brief["target"] * (1 + stretch / 100), 2), round(brief["target"] * brief["multiple"], 2)


def ruled_out(brief, record) -> str | None:
    """Why it is nothing to the brief, whoever says what the listing is: "above" both limits(), "below" the
    minimum price, "outside" the area or not to be had the way that was asked. Else None."""
    price = record["price"]
    if price is not None and price > max(limits(brief)):
        return "above"
    if price is not None and price < (brief.get("minimum") or 0):
        return "below"
    return "outside" if _where(brief, record) is None else None


def placed(brief, record):
    """(reasons, doubts) of where it is, or None when it is ruled_out()."""
    return None if ruled_out(brief, record) else _where(brief, record)


def _where(brief, record):
    delivery = brief.get("delivery", "both")
    if delivery == ("shipped" if record["local"] else "pickup"):
        return None
    if not record["local"]:             # it is shipped: how far away it is does not matter
        origin = record.get("origin")
        if origin is None:
            return [], ["Doesn't say where it ships from"]
        if origin not in _SHIPS[brief.get("ships_from", "ca")]:
            return None
        if record.get("origin_stated"):
            return [f"Ships from {_FROM[origin]}"], []
        return [f"Priced in {'USD' if record.get('usd') or origin == 'us' else 'CAD'}; origin not stated"], []
    here, there = places.find(brief["city"]), places.find(record["location"])
    if not here or not there:
        return [], ["Its distance is not known"]
    away = places.km(here, there)
    if away > brief["km"]:
        return None
    return [f"About {round(away)} km away" if away >= 1 else f"In {brief['city']}"], []


NO_PRICE = "No price was found"


def judged(brief, record, group, said):
    """{group, reasons} of a record that a model put in this group, for these reasons; None as
    in score(). The price and the place are for code to tell: they can make it partial."""
    where = placed(brief, record)
    if where is None or group == "drop" or group == "bundle" and no_bundles(brief["what"]):
        return None
    price, target, (reasons, doubts) = record["price"], brief["target"], where
    single, bundle = limits(brief)
    if price is not None and price > (bundle if group == "bundle" else single):
        return None
    if price is None:
        return {"group": agent_format.UNPRICED, "reasons": [NO_PRICE, *doubts, *said, *reasons]}
    if price <= target:
        reasons.insert(0, f"At or under the target of {_money(target)}")
    elif group == "bundle":
        reasons.insert(0, f"Under the ceiling of {_money(bundle)} for a bundle")
    else:
        doubts.insert(0, f"{_money(price - target)} above the target of {_money(target)}")
    return {"group": "partial" if doubts else group, "reasons": [*doubts, *said, *reasons, *_abroad(record)]}


def score(wanted: Wanted, brief, record):
    """{group, reasons} of a record that is about() what is wanted, or None as placed() says, or when
    it is above the limit for what it is: a single item, or a bundle.

    match: all that was asked, at the target price or less. bundle: what was asked, as part of
    more, up to the ceiling; its title need not say every quality, but the model and the size.
    partial: something is missing or unknown, or a single item is above the target."""
    target, (single, ceiling) = brief["target"], limits(brief)
    where = placed(brief, record)
    if where is None:
        return None
    price, unsaid, (reasons, doubts) = record["price"], [], where
    have = set(words(record["title"]))

    models = [w for w in wanted.models if w in have]
    if wanted.models and not wanted.any_model:
        doubts += [f"The title does not say {w}" for w in wanted.models if w not in have]
    terms = len(wanted.words) + len(wanted.phrases)
    if terms:
        missing = wanted.unsaid(record["title"])
        if len(missing) == terms or not wanted.models and len(missing) * 4 > terms:
            unsaid = ["The title does not say: " + ", ".join(missing)]
    sizes = [w for w in have if _SIZE.fullmatch(w)]
    for w in wanted.sizes:
        if w not in have:
            unit = _SIZE.fullmatch(w)
            other = sorted(x for x in sizes if unit and x.endswith(unit[2]))
            doubts.append(f"Says {_shown(other[0])}, not {_shown(w)}" if other
                          else f"The title does not say {_shown(w)}")

    whole = set(words(_SPARE.sub(" ", places.folded(record["title"])))) & (
        _WHOLE | _HOUSING if any(_PART.fullmatch(w) for w in have) else _WHOLE - _HOUSING) - wanted.asked
    if whole and no_bundles(brief["what"]) or price is not None and price > (ceiling if whole else single):
        return None
    if not whole:                   # a bundle may leave a quality unsaid
        doubts += unsaid
    if price is None:
        return {"group": agent_format.UNPRICED, "reasons": [NO_PRICE, *doubts, *reasons]}
    if price <= target:
        reasons.insert(0, f"At or under the target of {_money(target)}")
    elif whole and not doubts:
        reasons.insert(0, f"Under the ceiling of {_money(ceiling)} for a bundle")
    else:
        doubts.insert(0, f"{_money(price - target)} above the target of {_money(target)}")
    if whole:
        reasons += unsaid
        reasons.append("Sold as part of more: " + ", ".join(sorted(whole)))
    if models or wanted.sizes and not doubts:
        reasons.append("Has " + ", ".join(models + [_shown(w) for w in wanted.sizes if w in have]))
    return {"group": "partial" if doubts else "bundle" if whole else "match", "reasons": doubts + reasons + _abroad(record)}
