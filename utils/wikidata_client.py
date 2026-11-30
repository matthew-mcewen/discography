from __future__ import annotations

import asyncio
import logging
import random
from dataclasses import dataclass

import httpx
from unidecode import unidecode

logger = logging.getLogger(__name__)

WIKIDATA_API = "https://www.wikidata.org/w/api.php"
REQUEST_TIMEOUT = 5.0  # seconds per call — these are small REST calls, not SPARQL
# Wikimedia's User-Agent policy (meta.wikimedia.org/wiki/User-Agent_policy) asks
# for a real contact/project URL; requests without one are throttled harder by
# WMF's edge rate limiter, which is likely why a generic placeholder UA was
# getting hit with frequent 429s from the droplet's (shared, datacenter) IP.
USER_AGENT = "DiscographyBot/1.0 (https://github.com/matthew-mcewen/discography; Discord GeoNames game)"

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


_ALLOWED_SET = set(ALLOWED_CLASS_QIDS)
_LANDMARK_SET = set(LANDMARK_CLASS_QIDS)


_RATE_LIMIT_BACKOFFS = (1.5, 3.0)  # seconds, used only for a bare 429


async def _wd_api_get(client: httpx.AsyncClient, params: dict) -> dict:
    # A bare 429 is almost always a brief burst-rate limit rather than a real
    # outage, so it gets a couple of short backoff-and-retries here, honoring
    # Retry-After when WMF sends one; any other failure (timeout, connection
    # error, other HTTP status) is still a single bounded attempt — the
    # player's natural re-send is the retry path.
    attempts = len(_RATE_LIMIT_BACKOFFS) + 1
    for attempt in range(1, attempts + 1):
        try:
            resp = await client.get(
                WIKIDATA_API,
                params={**params, "format": "json"},
                headers={"User-Agent": USER_AGENT},
            )
            if resp.status_code == 429 and attempt < attempts:
                retry_after = resp.headers.get("Retry-After")
                delay = float(retry_after) if retry_after and retry_after.isdigit() else _RATE_LIMIT_BACKOFFS[attempt - 1]
                await asyncio.sleep(min(delay, 10.0))
                continue
            resp.raise_for_status()
            return resp.json()
        except (httpx.TimeoutException, httpx.ConnectError, httpx.HTTPStatusError) as exc:
            raise WikidataLookupError(f"Wikidata API call failed: {exc}") from exc
    raise WikidataLookupError("Wikidata API call failed: repeated 429 Too Many Requests")


async def _search_candidates(client: httpx.AsyncClient, text: str) -> list[dict]:
    """wbsearchentities: label/alias search. Each hit reports which string
    actually matched (match.text) — used to require an exact match below,
    rather than trusting relevance ranking."""
    data = await _wd_api_get(
        client,
        {"action": "wbsearchentities", "search": text, "language": "en", "limit": 10, "type": "item"},
    )
    return data.get("search", [])


async def _get_entities(client: httpx.AsyncClient, ids: list[str]) -> dict[str, dict]:
    """wbgetentities, batched: direct P31 (instance-of) ids and the en label.
    One call for up to 50 ids.

    Deliberately does NOT use P1813 ("short name") for the canonical name:
    live testing showed it's frequently a sports/ISO-style abbreviation
    ("AUS", "DRC", "USA") rather than a nice common name, which would have
    silently broken both the display and the same-first/last-letter check.
    strip_political_form(label) below is the sole 'nice name' mechanism."""
    if not ids:
        return {}
    data = await _wd_api_get(
        client,
        {"action": "wbgetentities", "ids": "|".join(ids), "props": "claims|labels", "languages": "en"},
    )
    entities = data.get("entities", {})

    out: dict[str, dict] = {}
    for qid, ent in entities.items():
        claims = ent.get("claims", {})
        p31_ids = [
            c["mainsnak"]["datavalue"]["value"]["id"]
            for c in claims.get("P31", [])
            if c.get("mainsnak", {}).get("datavalue", {}).get("value", {}).get("id")
        ]
        label = ent.get("labels", {}).get("en", {}).get("value")
        out[qid] = {"label": label, "p31": p31_ids}
    return out


# Real-world administrative-division class hierarchies are often several
# levels deep and country-specific (e.g. Wikidata's "metropolitan municipality
# of Turkey" sits a few P279 hops below "administrative territorial entity"),
# so a single hop isn't enough — but walking it breadth-first in small batched
# REST calls, bounded to a handful of hops, stays far cheaper than the old
# unbounded SPARQL P279* property path.
MAX_CLASS_HOPS = 6

# Class hierarchy is effectively static and heavily reused across different
# place lookups (the same "city"/"municipality of X" classes recur constantly),
# so an in-memory cache for the lifetime of the process avoids repeat calls.
_CLASS_PARENTS_CACHE: dict[str, set[str]] = {}


async def _get_direct_parents(client: httpx.AsyncClient, qids: list[str]) -> dict[str, set[str]]:
    to_fetch = [q for q in qids if q not in _CLASS_PARENTS_CACHE]
    if to_fetch:
        data = await _wd_api_get(
            client, {"action": "wbgetentities", "ids": "|".join(to_fetch), "props": "claims"}
        )
        entities = data.get("entities", {})
        for qid in to_fetch:
            _CLASS_PARENTS_CACHE[qid] = {
                c["mainsnak"]["datavalue"]["value"]["id"]
                for c in entities.get(qid, {}).get("claims", {}).get("P279", [])
                if c.get("mainsnak", {}).get("datavalue", {}).get("value", {}).get("id")
            }
    return {q: _CLASS_PARENTS_CACHE.get(q, set()) for q in qids}


async def _classify_class_qids(client: httpx.AsyncClient, class_qids: set[str]) -> dict[str, str]:
    """Resolve each P31 class to the specific ALLOWED/LANDMARK class qid it
    transitively belongs to. Classes already in one of those sets resolve to
    themselves; anything else walks P279 breadth-first, up to MAX_CLASS_HOPS,
    stopping as soon as an ALLOWED/LANDMARK ancestor is found. Returns
    {class_qid: resolved_qid_or_'other'}."""
    result = {q: q for q in class_qids if q in _ALLOWED_SET or q in _LANDMARK_SET}
    unresolved = {q for q in class_qids if q not in result}
    ancestors: dict[str, set[str]] = {q: {q} for q in unresolved}

    for _ in range(MAX_CLASS_HOPS):
        if not unresolved:
            break
        to_fetch = set()
        for q in unresolved:
            to_fetch |= ancestors[q]
        parents_map = await _get_direct_parents(client, list(to_fetch))

        resolved_now = set()
        for q in unresolved:
            next_frontier = set()
            hit = None
            for f in ancestors[q]:
                for p in parents_map.get(f, set()):
                    if p in _ALLOWED_SET or p in _LANDMARK_SET:
                        hit = p
                        break
                    next_frontier.add(p)
                if hit:
                    break
            if hit:
                result[q] = hit
                resolved_now.add(q)
            else:
                ancestors[q] = next_frontier

        unresolved -= resolved_now
        unresolved = {q for q in unresolved if ancestors[q]}  # drop dead ends (no further parents)

    for q in unresolved:
        result[q] = "other"
    return result


def _allowed_entity_type(p31_ids: list[str], class_kind: dict[str, str]) -> str | None:
    for qid in p31_ids:
        resolved = class_kind.get(qid, qid)
        if resolved in _ALLOWED_SET:
            return _entity_type_for_class(resolved)
    return None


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

    normalized_input = normalize(text)

    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
        candidates = await _search_candidates(client, text)
        # Only trust candidates whose matched string is exactly what was typed
        # (case/accent-insensitive) — mwapi/wbsearchentities ranks by
        # relevance, not exactness, so without this filter an unrelated but
        # "relevant" entity could be picked.
        exact = [c for c in candidates if normalize(c.get("match", {}).get("text", "")) == normalized_input]
        if not exact:
            return PlaceLookupResult(False, None, None, None)

        ids = [c["id"] for c in exact]
        entities = await _get_entities(client, ids)

        all_class_qids: set[str] = set()
        for qid in ids:
            all_class_qids.update(entities.get(qid, {}).get("p31", []))
        class_kind = await _classify_class_qids(client, all_class_qids)

    # Perth Airport rule: accept if ANY exact-matching entity resolves to an
    # allowed class, even if another exact-matching entity is a landmark.
    for qid in ids:
        entry = entities.get(qid)
        if not entry:
            continue
        entity_type = _allowed_entity_type(entry["p31"], class_kind)
        if entity_type is None:
            continue
        label = entry["label"] or text
        canonical = strip_political_form(label)
        return PlaceLookupResult(True, canonical, entity_type, qid)

    return PlaceLookupResult(False, None, None, None)
