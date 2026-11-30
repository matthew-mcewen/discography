from __future__ import annotations

import logging
import random
from dataclasses import dataclass

import httpx
from unidecode import unidecode

logger = logging.getLogger(__name__)

SPARQL_ENDPOINT = "https://query.wikidata.org/sparql"
REQUEST_TIMEOUT = 8.0  # seconds — conservative given this is a shared public endpoint
USER_AGENT = "DiscographyBot/1.0 (Discord GeoNames game; https://github.com/)"

# Wikidata classes a submitted name is allowed to resolve to (via wdt:P31/P279*):
#   Q486972  human settlement        (city/town/village/hamlet, ...)
#   Q56061   administrative territorial entity (state/province/county/LGA/
#            department/canton/prefecture/region/borough/municipality, ...)
#   Q6256    country
#   Q3624078 sovereign state
#   Q5107    continent
ALLOWED_CLASS_QIDS = ("Q486972", "Q56061", "Q6256", "Q3624078", "Q5107")

# Classes that mark a match as a landmark/building/address rather than a place
# in its own right. A match against one of these is only a REJECT if no other
# entity sharing the same label also resolved to an ALLOWED class (the "Perth
# Airport" case: the airport entity is a landmark, but "Perth Airport" is also
# a real suburb name, so it's accepted).
LANDMARK_CLASS_QIDS = ("Q41176", "Q811979", "Q1248784", "Q174782", "Q9842")

_ALL_CLASS_QIDS = ALLOWED_CLASS_QIDS + LANDMARK_CLASS_QIDS

# Non-continent macro-regions with no single clean Wikidata class — checked
# before any network call. Extend this dict as new regions come up; it's a
# constant in code (not DB-editable) since the list is small and curated.
MACRO_REGION_ALLOWLIST: dict[str, str] = {
    "middle east": "Middle East",
    "nordics": "Nordics",
    "fennoscandia": "Fennoscandia",
    "scandinavia": "Scandinavia",
    "asia-pacific": "Asia-Pacific",
    "asia pacific": "Asia-Pacific",
    "oceania": "Oceania",
    "australasia": "Australasia",
    "south east asia": "South East Asia",
    "southeast asia": "South East Asia",
    "south asia": "South Asia",
    "west asia": "West Asia",
    "north africa": "North Africa",
    "southern africa": "Southern Africa",
    "east africa": "East Africa",
    "west africa": "West Africa",
    "central africa": "Central Africa",
    "horn of africa": "Horn of Africa",
    "sahara": "Sahara",
    "sahel": "Sahel",
    "maghreb": "Maghreb",
    "latin america": "Latin America",
    "central america": "Central America",
    "caribbean": "Caribbean",
    "balkans": "Balkans",
    "levant": "Levant",
    "caucasus": "Caucasus",
    "indochina": "Indochina",
    "polynesia": "Polynesia",
    "melanesia": "Melanesia",
    "micronesia": "Micronesia",
}

# A small curated list the bot can pick from to seed a fresh/reset chain
# without needing a (slow, potentially flaky) Wikidata round-trip at startup.
SEED_PLACES: tuple[tuple[str, str], ...] = (
    ("Perth", "settlement"),
    ("Sydney", "settlement"),
    ("London", "settlement"),
    ("Tokyo", "settlement"),
    ("Jakarta", "settlement"),
    ("Nairobi", "settlement"),
    ("Toronto", "settlement"),
    ("Lisbon", "settlement"),
    ("Oslo", "settlement"),
    ("Manila", "settlement"),
)

POLITICAL_PREFIXES = (
    "the democratic republic of ",
    "the people's republic of ",
    "the federal republic of ",
    "the islamic republic of ",
    "the united states of ",
    "the kingdom of ",
    "the republic of ",
    "the state of ",
    "the commonwealth of ",
    "the principality of ",
    "democratic republic of ",
    "people's republic of ",
    "federal republic of ",
    "islamic republic of ",
    "united states of ",
    "kingdom of ",
    "republic of ",
    "state of ",
    "commonwealth of ",
    "principality of ",
)
POLITICAL_SUFFIXES = (
    " federation",
    " federal republic",
)


class WikidataLookupError(Exception):
    """Raised on timeout/connection failure. Callers must not penalize the
    player on this path — no streak/cooldown/chain state should be mutated."""


@dataclass(frozen=True)
class PlaceLookupResult:
    is_valid: bool
    canonical_name: str | None
    entity_type: str | None
    wikidata_qid: str | None


def normalize(text: str) -> str:
    """Accent/diacritic-folded, case-folded, whitespace-trimmed form used for
    dedup/cache keys and for comparisons that shouldn't be letter-case/accent
    sensitive."""
    return unidecode(text).strip().casefold()


def strip_political_form(label: str) -> str:
    """Fallback 'nice name' derivation when Wikidata has no short-name alias:
    strip a known political prefix/suffix. e.g. 'Republic of Korea' -> 'Korea'."""
    stripped = label.strip()
    lowered = stripped.lower()
    for prefix in POLITICAL_PREFIXES:
        if lowered.startswith(prefix):
            stripped = stripped[len(prefix):].strip()
            lowered = stripped.lower()
            break
    for suffix in POLITICAL_SUFFIXES:
        if lowered.endswith(suffix):
            stripped = stripped[: -len(suffix)].strip()
            break
    return stripped or label.strip()


def _entity_type_for_class(class_qid: str) -> str:
    if class_qid == "Q486972":
        return "settlement"
    if class_qid == "Q56061":
        return "admin_division"
    if class_qid in ("Q6256", "Q3624078"):
        return "country"
    if class_qid == "Q5107":
        return "continent"
    return "landmark"


def pick_seed_place() -> tuple[str, str]:
    return random.choice(SEED_PLACES)


_SPARQL_QUERY = """
SELECT DISTINCT ?item ?itemLabel ?class ?shortName WHERE {
  SERVICE wikibase:mwapi {
    bd:serviceParam wikibase:api "EntitySearch" .
    bd:serviceParam wikibase:endpoint "www.wikidata.org" .
    bd:serviceParam mwapi:search "%(text)s" .
    bd:serviceParam mwapi:language "en" .
    ?item wikibase:apiOutputItem mwapi:item .
  }
  ?item wdt:P31 ?instanceOf .
  ?instanceOf wdt:P279* ?class .
  VALUES ?class { %(classes)s }
  OPTIONAL { ?item wdt:P1813 ?shortName . FILTER(LANG(?shortName) = "en") }
  SERVICE wikibase:label { bd:serviceParam wikibase:language "en,mul" . }
}
LIMIT 50
"""


async def _query_wikidata(raw_text: str) -> list[dict]:
    classes = " ".join(f"wd:{q}" for q in _ALL_CLASS_QIDS)
    # SPARQL string literal: escape backslashes and double quotes.
    escaped = raw_text.replace("\\", "\\\\").replace('"', '\\"')
    query = _SPARQL_QUERY % {"text": escaped, "classes": classes}

    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            resp = await client.get(
                SPARQL_ENDPOINT,
                params={"query": query, "format": "json"},
                headers={"Accept": "application/sparql-results+json", "User-Agent": USER_AGENT},
            )
            resp.raise_for_status()
            data = resp.json()
    except (httpx.TimeoutException, httpx.ConnectError, httpx.HTTPStatusError) as exc:
        raise WikidataLookupError(f"Wikidata query failed: {exc}") from exc

    return data.get("results", {}).get("bindings", [])


async def validate_place(raw_text: str) -> PlaceLookupResult:
    """
    Validate a submitted place name against Wikidata.

    Raises WikidataLookupError on timeout/network failure — callers must treat
    this distinctly from an invalid result and must not mutate player state.
    """
    text = raw_text.strip()
    if not text:
        return PlaceLookupResult(False, None, None, None)

    macro_hit = MACRO_REGION_ALLOWLIST.get(normalize(text))
    if macro_hit:
        return PlaceLookupResult(True, macro_hit, "macro_region", None)

    bindings = await _query_wikidata(text)
    if not bindings:
        return PlaceLookupResult(False, None, None, None)

    # Group by item: an item may match multiple classes (e.g. a city that is
    # also a capital) — we just need the set of classes per item and any
    # short-name alias.
    by_item: dict[str, dict] = {}
    for b in bindings:
        qid = b["item"]["value"].rsplit("/", 1)[-1]
        entry = by_item.setdefault(qid, {"label": None, "classes": set(), "short_name": None})
        entry["label"] = b.get("itemLabel", {}).get("value", entry["label"])
        class_qid = b.get("class", {}).get("value", "").rsplit("/", 1)[-1]
        if class_qid:
            entry["classes"].add(class_qid)
        short = b.get("shortName", {}).get("value")
        if short:
            entry["short_name"] = short

    # Prefer an item with an ALLOWED class (the "Perth Airport" rule: accept if
    # ANY matching entity is an allowed place class, even if another same-label
    # entity is a landmark).
    allowed_items = [
        (qid, e) for qid, e in by_item.items() if e["classes"] & set(ALLOWED_CLASS_QIDS)
    ]
    if not allowed_items:
        return PlaceLookupResult(False, None, None, None)

    qid, entry = allowed_items[0]
    allowed_class = next(iter(entry["classes"] & set(ALLOWED_CLASS_QIDS)))
    entity_type = _entity_type_for_class(allowed_class)

    label = entry["label"] or text
    canonical = entry["short_name"] or strip_political_form(label)

    return PlaceLookupResult(True, canonical, entity_type, qid)
