"""Where cities are, to keep to a brief's area: about, and as the crow flies. For the page, which
offers them, and the runner.

A city that is not here is not guessed. The Kijiji names are what its links have in them.
"""
from __future__ import annotations

import difflib
import math
import re
import unicodedata

# name: (latitude, longitude, other names and Kijiji's)
_CITIES = {
    "Montréal": (45.51, -73.59, "city of montreal", "ville de montreal"),
    "Laval": (45.58, -73.75, "laval north shore", "laval rive nord"),
    "Longueuil": (45.52, -73.50, "longueuil south shore", "longueuil rive sud"),
    "Brossard": (45.46, -73.45), "Boucherville": (45.59, -73.44), "Saint-Lambert": (45.50, -73.51, "st lambert"),
    "Saint-Hubert": (45.50, -73.42, "st hubert"), "La Prairie": (45.42, -73.50), "Candiac": (45.38, -73.52),
    "Châteauguay": (45.38, -73.75), "Vaudreuil-Dorion": (45.40, -74.03, "vaudreuil"),
    "West Island": (45.45, -73.82, "ouest de lile"), "Dorval": (45.45, -73.75), "Pointe-Claire": (45.45, -73.82),
    "Kirkland": (45.45, -73.87), "Dollard-des-Ormeaux": (45.49, -73.82, "ddo"),
    "Terrebonne": (45.70, -73.64), "Mascouche": (45.75, -73.60), "Repentigny": (45.74, -73.45),
    "Blainville": (45.67, -73.88), "Boisbriand": (45.61, -73.84), "Sainte-Thérèse": (45.64, -73.83, "ste therese"),
    "Saint-Eustache": (45.56, -73.89, "st eustache"), "Mirabel": (45.65, -74.08),
    "Saint-Jérôme": (45.78, -74.00, "st jerome"), "Laurentides": (45.78, -74.00),
    "Joliette": (46.02, -73.44), "Lanaudière": (46.02, -73.44),
    "Saint-Jean-sur-Richelieu": (45.31, -73.26, "st jean sur richelieu"),
    "Saint-Hyacinthe": (45.63, -72.96, "st hyacinthe"),
    "Granby": (45.40, -72.73), "Sherbrooke": (45.40, -71.89), "Drummondville": (45.88, -72.48),
    "Trois-Rivières": (46.34, -72.54), "Québec": (46.81, -71.21, "quebec city", "ville de quebec"),
    "Lévis": (46.80, -71.18), "Saguenay": (48.43, -71.07, "saguenay lac saint jean", "chicoutimi"),
    "Ottawa": (45.42, -75.70, "ottawa gatineau area"), "Gatineau": (45.48, -75.70), "Kanata": (45.31, -75.91),
    "Nepean": (45.35, -75.73), "Orléans": (45.47, -75.51),
    "Toronto": (43.65, -79.38, "city of toronto"), "Scarborough": (43.77, -79.23), "North York": (43.76, -79.41),
    "Etobicoke": (43.64, -79.55), "Mississauga": (43.59, -79.64, "mississauga peel region"),
    "Brampton": (43.73, -79.76), "Markham": (43.86, -79.34, "markham york region"), "Vaughan": (43.84, -79.50),
    "Richmond Hill": (43.87, -79.44), "Aurora": (44.00, -79.47), "Newmarket": (44.05, -79.46),
    "Pickering": (43.84, -79.09), "Ajax": (43.85, -79.02), "Whitby": (43.90, -78.94),
    "Oshawa": (43.90, -78.85, "oshawa durham region"), "Milton": (43.52, -79.88),
    "Oakville": (43.45, -79.68, "oakville halton region"), "Burlington": (43.33, -79.80),
    "Hamilton": (43.26, -79.87), "St. Catharines": (43.16, -79.24), "Barrie": (44.39, -79.69),
    "Guelph": (43.55, -80.25), "Kitchener": (43.45, -80.49), "Waterloo": (43.47, -80.52), "London": (42.98, -81.25),
    "Windsor": (42.31, -83.04), "Kingston": (44.23, -76.49),
    "Winnipeg": (49.90, -97.14), "Regina": (50.45, -104.62), "Saskatoon": (52.13, -106.67),
    "Calgary": (51.05, -114.07), "Edmonton": (53.55, -113.49), "Vancouver": (49.28, -123.12),
    "Burnaby": (49.25, -122.98), "Surrey": (49.19, -122.85), "Victoria": (48.43, -123.37),
    "Halifax": (44.65, -63.58), "Moncton": (46.09, -64.78), "Fredericton": (45.96, -66.64), "St. John's": (47.56, -52.71),
}
NAMES = sorted(_CITIES, key=lambda n: unicodedata.normalize("NFKD", n).casefold())      # as they are offered
# The cities that the proxy's Kijiji search can ask for (KIJIJI_LOCATIONS there), and the
# name Marketplace has for the city.
_HUBS = {"Montréal": ("city-of-montreal", "montreal"), "Toronto": ("city-of-toronto", "toronto"),
         "Ottawa": ("ottawa", "ottawa")}
_HUB_REACH_KM = 60          # a brief for Laval is searched in Montréal


def folded(text) -> str:
    """In lower case, without accents, and with a space for whatever is no letter or digit."""
    text = unicodedata.normalize("NFKD", str(text or ""))
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    text = re.sub(r"['’]", "", text)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


_NAMED = {name: city for city, where in _CITIES.items() for name in (folded(city), *where[2:])}
_BY_NAME = {name: _CITIES[city][:2] for name, city in _NAMED.items()}


def city(text):
    """The name of the city that somebody means, however they write it: "montreal", "Laval, QC",
    "Longeuil". None if it is none of those here."""
    name = re.sub(r" (?:qc|on|canada|quebec|ontario)$", "", folded(str(text or "").split(",")[0]))
    if name in _NAMED:
        return _NAMED[name]
    near = difflib.get_close_matches(name, _NAMED, 1, 0.8) if len(name) > 4 else []
    return _NAMED[near[0]] if near else None


def problem(text):
    """Why nothing can be picked up around this city, or None: "city not known", or "no search for
    this city" when none that can be searched is near."""
    name = city(text)
    if not name:
        return "city not known"
    return None if hub(name) else "no search for this city"


def find(text):
    """(latitude, longitude) of a place as a site or a person writes it ("Montréal, QC H2M"),
    or None."""
    if not text:
        return None
    for part in (str(text), str(text).split(",")[0]):
        name = re.sub(r" (?:qc|on|canada)$", "", folded(part))
        if name in _BY_NAME:
            return _BY_NAME[name]
    name = folded(str(text).split(",")[0])
    if name.startswith("montreal "):        # a borough: "Montréal-Nord"
        return _BY_NAME["montreal"]
    return None


def km(a, b) -> float:
    (la, lo), (lb, lp) = ([math.radians(x) for x in p[:2]] for p in (a, b))
    h = math.sin((lb - la) / 2) ** 2 + math.cos(la) * math.cos(lb) * math.sin((lp - lo) / 2) ** 2
    return 2 * 6371 * math.asin(math.sqrt(h))


def hub(city):
    """{kijiji, facebook, at} of the searchable city nearest to this one, or None."""
    here = find(city)
    if not here:
        return None
    name = min(_HUBS, key=lambda n: km(here, _CITIES[n]))
    if km(here, _CITIES[name]) > _HUB_REACH_KM:
        return None
    return {"kijiji": _HUBS[name][0], "facebook": _HUBS[name][1], "at": _CITIES[name][:2]}
