"""Gazetteer matching — the hallucination firewall (PLAN §12).

No external geocoder is ever called. An event with neither a gazetteer match nor explicit
coordinates simply never gets a map position.
"""
from __future__ import annotations

import datetime as dt
import difflib
import math
import re
import unicodedata
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from sqlalchemy import text

from app.config import TRANSLIT_TABLE, settings
from app.extensions import db, log

_PUNCT = re.compile(r"[^\w\s-]", re.UNICODE)
_WS = re.compile(r"\s+")
# Prefixes/suffixes that carry no identity ("village of X", "смт X")
_NOISE_TOKENS = {
    "village", "town", "city", "settlement", "urban", "type", "district", "raion", "oblast",
    "region", "selo", "smt", "мiсто", "місто", "село", "селище", "смт", "район", "область",
    "муниципалитет", "поселок", "посёлок", "деревня", "город",
}

# Oblast aliases → canonical latin key used in the gazetteer's `oblast` column. This list does
# not try to enumerate every spelling — small variations ("Zaporizhia", "Kharkiw") are absorbed
# by the fuzzy fallback in canonical_oblast. What must be listed are different *word forms* the
# fuzzy match cannot bridge: adjectival vs noun (запорожская vs Запорожье) and the traditional
# Russian-derived English exonyms (Nikolaev, Chernigov).
OBLAST_ALIASES = {
    "donetsk": "donetsk", "донецька": "donetsk", "донецкая": "donetsk", "donetska": "donetsk",
    "донецьк": "donetsk", "донецк": "donetsk",
    "luhansk": "luhansk", "лугансь": "luhansk", "луганская": "luhansk", "lugansk": "luhansk",
    "луганськ": "luhansk", "луганск": "luhansk",
    "zaporizhzhia": "zaporizhzhia", "запорізька": "zaporizhzhia", "запорожская": "zaporizhzhia",
    "запоріжжя": "zaporizhzhia", "запорожье": "zaporizhzhia", "zaporozhye": "zaporizhzhia",
    "kherson": "kherson", "херсонська": "kherson", "херсонская": "kherson", "херсон": "kherson",
    "kharkiv": "kharkiv", "харківська": "kharkiv", "харьковская": "kharkiv", "kharkov": "kharkiv",
    "харків": "kharkiv", "харьков": "kharkiv",
    "dnipropetrovsk": "dnipropetrovsk", "дніпропетровська": "dnipropetrovsk",
    "днепропетровск": "dnipropetrovsk", "dnepropetrovsk": "dnipropetrovsk",
    "sumy": "sumy", "сумська": "sumy", "сумская": "sumy",
    "chernihiv": "chernihiv", "чернігівська": "chernihiv", "чернігів": "chernihiv",
    "чернигов": "chernihiv", "chernigov": "chernihiv",
    "mykolaiv": "mykolaiv", "миколаївська": "mykolaiv", "николаевская": "mykolaiv",
    "миколаїв": "mykolaiv", "николаев": "mykolaiv", "nikolaev": "mykolaiv",
    "odesa": "odesa", "одеська": "odesa", "одесская": "odesa", "odessa": "odesa",
    "одеса": "odesa", "одесса": "odesa",
    "kyiv": "kyiv", "київська": "kyiv", "киевская": "kyiv", "kiev": "kyiv", "київ": "kyiv",
    "crimea": "crimea", "крим": "crimea", "крым": "crimea", "ar krym": "crimea",
    "sevastopol": "sevastopol", "севастополь": "sevastopol",
    "poltava": "poltava", "полтавська": "poltava",
    "kirovohrad": "kirovohrad", "kirovograd": "kirovohrad",
    "cherkasy": "cherkasy", "vinnytsia": "vinnytsia", "vinnitsa": "vinnytsia",
    "zhytomyr": "zhytomyr", "zhitomir": "zhytomyr",
    "rivne": "rivne", "volyn": "volyn", "lviv": "lviv",
    "ternopil": "ternopil", "khmelnytskyi": "khmelnytskyi", "chernivtsi": "chernivtsi",
    "ivano-frankivsk": "ivano-frankivsk", "zakarpattia": "zakarpattia",
}


def transliterate(value: str) -> str:
    """Cyrillic → latin using the single static table of PLAN §12.1 (uk and ru schemes)."""
    out = []
    for char in value:
        lowered = char.lower()
        if lowered in TRANSLIT_TABLE:
            mapped = TRANSLIT_TABLE[lowered]
            out.append(mapped)
        else:
            out.append(char)
    return "".join(out)


def normalize(value: str | None) -> str:
    """lowercase → strip punctuation → transliterate → drop noise tokens → collapse spaces."""
    if not value:
        return ""
    text_body = unicodedata.normalize("NFC", value).lower().strip()
    text_body = text_body.replace("ʼ", "").replace("’", "").replace("'", "")
    text_body = _PUNCT.sub(" ", text_body)
    tokens = [t for t in _WS.split(text_body) if t and t not in _NOISE_TOKENS]
    text_body = " ".join(tokens)
    text_body = transliterate(text_body)
    tokens = [t for t in _WS.split(text_body) if t and t not in _NOISE_TOKENS]
    return " ".join(tokens).strip()


# Alias lookup keyed by the same normalization applied to inputs, so Cyrillic aliases match
# their own transliterations ("запорізька" and "zaporizka" are one entry, not two).
_NORM_ALIASES: dict[str, str] = {}
for _alias, _canon in OBLAST_ALIASES.items():
    _norm = normalize(_alias)
    if _norm:
        _NORM_ALIASES.setdefault(_norm, _canon)

# Fuzzy fallback: accept the closest alias when it is this similar to the input...
FUZZY_OBLAST_MIN_RATIO = 0.75
# ...and beats the best alias of any OTHER oblast by this margin. Guards the genuinely close
# pairs — a garbled "Chernig..." that scores chernihiv 0.78 and chernivtsi 0.74 stays
# unresolved rather than gambling on the wrong oblast.
FUZZY_OBLAST_MARGIN = 0.08


def _fuzzy_oblast(key: str) -> str | None:
    scored = sorted(
        ((difflib.SequenceMatcher(None, key, alias).ratio(), alias, canon)
         for alias, canon in _NORM_ALIASES.items()),
        reverse=True,
    )
    best_ratio, _, best_canon = scored[0]
    if best_ratio < FUZZY_OBLAST_MIN_RATIO:
        return None
    runner_up = next((r for r, _, canon in scored if canon != best_canon), 0.0)
    if best_ratio - runner_up < FUZZY_OBLAST_MARGIN:
        return None
    return best_canon


def canonical_oblast(value: str | None) -> str | None:
    """Map a free-form oblast mention to its canonical gazetteer key, or None.

    Exact alias lookup first, then a fuzzy pass so the LLM's spelling of the moment
    ("Zaporizhia", "Zaporizhzhya") still resolves instead of silently degrading the
    downstream match to a country-wide search.
    """
    if not value:
        return None
    key = normalize(value)
    if not key:
        return None
    tokens = key.split()
    for candidate in (key, *tokens):
        if candidate in _NORM_ALIASES:
            return _NORM_ALIASES[candidate]
    for candidate in (key, *(t for t in tokens if len(t) >= 5 and t != key)):
        canon = _fuzzy_oblast(candidate)
        if canon:
            return canon
    log.info("oblast hint %r did not canonicalize", value)
    return None


def name_search_value(*variants: str | None) -> str:
    """Concatenate every normalised name variant — the value stored in gazetteer.name_search."""
    seen: list[str] = []
    for variant in variants:
        norm = normalize(variant)
        if norm and norm not in seen:
            seen.append(norm)
    return " ".join(seen)


# Places outside Ukraine that war reporting names constantly (strike origins, targets of
# Ukrainian deep strikes, political datelines). The gazetteer only holds Ukrainian settlements,
# so without this guard these names fuzzy-match INTO Ukraine — an audit found Rostov placed in
# Zakarpattia and Orel in Odesa. Keys are normalize()d, so Cyrillic forms fold into the same
# entry. Events naming them simply stay unplaced.
NON_UKRAINE_PLACES = frozenset(
    normalize(name)
    for name in (
        # Russia — regions and cities that recur in strike reporting
        "Russia", "Росія", "Россия", "Российская Федерация",
        "Moscow", "Москва", "Moskva",
        "Rostov", "Rostov-on-Don", "Ростов-на-Дону", "Taganrog", "Таганрог",
        "Ростовская", "Ростовська",
        "Belgorod", "Бєлгород", "Белгород", "Shebekino", "Шебекіно", "Шебекино",
        "Белгородская", "Бєлгородська",
        "Bryansk", "Брянськ", "Брянск", "Брянская", "Брянська",
        "Kursk", "Курськ", "Курск", "Курская", "Курська",
        "Voronezh", "Воронеж", "Воронежская", "Воронезька",
        "Orel", "Oryol", "Орел", "Орёл", "Орловская", "Орловська",
        "Lipetsk", "Липецьк", "Липецк", "Tula", "Тула", "Kaluga", "Калуга",
        "Smolensk", "Смоленськ", "Смоленск", "Tver", "Твер", "Тверь",
        "Ryazan", "Рязань", "Pskov", "Псков", "Novgorod", "Новгород",
        "Krasnodar", "Краснодар", "Краснодарский", "Краснодарський",
        "Novorossiysk", "Новоросійськ", "Новороссийск",
        "Sochi", "Сочі", "Сочи", "Anapa", "Анапа",
        "Yeysk", "Єйськ", "Ейск", "Ейский", "Єйський", "Eysky",
        "Stavropol", "Ставрополь", "Volgograd", "Волгоград",
        "Saratov", "Саратов", "Engels", "Енгельс", "Энгельс",
        "Samara", "Самара", "Kazan", "Казань", "Tatarstan", "Татарстан",
        "Astrakhan", "Астрахань", "Saint Petersburg", "Санкт-Петербург",
        # Belarus
        "Belarus", "Білорусь", "Беларусь", "Minsk", "Мінськ", "Минск",
        "Gomel", "Homel", "Гомель", "Mazyr", "Мозир", "Мозырь", "Brest", "Брест",
    )
)




@dataclass
class Match:
    gazetteer_id: int
    name: str
    oblast: str | None
    similarity: float
    lat: float
    lon: float
    ambiguous: bool = False
    # How the match was made: "hinted" (found inside the LLM's oblast), "countrywide" (no
    # usable hint), "fallback" (hinted search was empty; a near-exact country-wide hit), or
    # "neighbour" (every hinted reading lay deep in the occupied rear; see _with_neighbours).
    resolution: str = "countrywide"
    # What settled it among equally good name matches: "unique" (only one), "population" (a
    # decisively larger town), "front" / "siblings" / "front+siblings" (spatial evidence, see
    # _choose), "most_populous" (no evidence; the larger head count won), or "tie" (nothing to
    # go on; the lowest gazetteer id won).
    basis: str = "unique"
    # The spatial evidence behind a "front"/"siblings" pick, for the audit trail.
    evidence: dict = field(default_factory=dict)


# Population ratio above which the larger settlement wins outright instead of being reported as
# ambiguous. War reporting that says "Kostiantynivka" means the 78,000-person frontline city, not
# an 8-person hamlet of the same name three oblasts away.
POPULATION_DOMINANCE = 10.0

# Scores within this window of the best are treated as equally good matches.
SCORE_TIE_WINDOW = 0.05

# When a *hinted* search found nothing and the country-wide fallback runs, only a near-exact
# name hit may place the event. An empty hinted search means either the LLM's oblast was wrong
# or the place isn't a gazetteer settlement at all (a city district, a street, a garbled name);
# a fuzzy country-wide hit can't tell those apart and routinely snaps onto a like-named village
# in the wrong oblast ("Holosiivskyi", a Kyiv district, scored 0.62 against Гольмівський on the
# Donetsk frontline). Near-exact hits stay allowed so a merely-wrong hint doesn't unplace a
# unique, well-known settlement.
FALLBACK_MIN_SIMILARITY = 0.85

# Event types that happen on the line of contact. For these, the reading of a shared name that
# lies near the line is the likelier one: daily front summaries name the villages being fought
# over, and Ukraine has a dozen of most of them (Тернове, Новоселівка, Березове...). Measured on
# one General Staff digest, the population tie-break put a Тернове 52 km into the occupied rear
# when the one under attack was 9 km from the line, one oblast over.
FRONT_EVENT_TYPES = frozenset({"frontline_advance", "frontline_claim", "shelling"})

# A front event read this deep inside Russian-held territory is implausible: fighting and
# shelling reports name places at the line, not in the occupied rear. When every reading in the
# hinted oblast lies that deep, the neighbouring oblasts are searched too — General Staff
# directions straddle oblast borders, so the extractor's oblast is often the adjacent one.
DEEP_REAR_KM = 25.0

# Within this distance of the line every reading is equally "at the front"; only the excess
# counts. Two namesakes 4 and 9 km from the line are a coin toss the line cannot settle — the
# article's other places can.
FRONT_BAND_KM = 10.0

# ...and beyond this distance every reading is equally far from it. Kyiv's districts sit 300 km
# from the line; which of two duplicate entries is 0.1 km closer is noise, not evidence.
FRONT_FAR_KM = 60.0

# A co-mentioned place further away than this says nothing about which reading is meant (a
# sentence listing strikes across four oblasts), so the distance to it saturates here.
SIBLING_RADIUS_KM = 50.0

# A reading outside the hinted oblast pays this much distance before it can win: the hint is
# still evidence, just not decisive.
OFF_HINT_PENALTY_KM = 10.0

# Same-named places in different oblasts with no usable hint stay ambiguous (unplaced) unless the
# spatial evidence prefers one by at least this much.
DECISIVE_MARGIN_KM = 25.0

# Population overrides spatial evidence only for a real town. GeoNames gives many hamlets a token
# head count, and a 69-person village must not beat its frontline namesake on that alone.
MIN_DOMINANT_POPULATION = 1000

# Candidates fetched when a context can weigh them. The default 8 is too few for that: an oblast
# can hold 20 settlements of one name (Шевченко in Donetsk), and the near-front one must not be
# cut off before the context sees it.
CONTEXT_CANDIDATE_LIMIT = 150

# Oblasts with Russian-held territory → the oblasts bordering them. The neighbour search needs a
# reading deep inside Russian-held territory, so only these oblasts can trigger it.
NEIGHBOUR_OBLASTS: dict[str, tuple[str, ...]] = {
    "luhansk": ("donetsk", "kharkiv"),
    "donetsk": ("luhansk", "kharkiv", "dnipropetrovsk", "zaporizhzhia"),
    "zaporizhzhia": ("donetsk", "dnipropetrovsk", "kherson"),
    "kherson": ("zaporizhzhia", "dnipropetrovsk", "mykolaiv", "crimea"),
    "kharkiv": ("luhansk", "donetsk", "dnipropetrovsk", "poltava", "sumy"),
    "dnipropetrovsk": (
        "donetsk", "zaporizhzhia", "kharkiv", "kherson", "mykolaiv", "kirovohrad", "poltava",
    ),
    "sumy": ("chernihiv", "poltava", "kharkiv"),
    "mykolaiv": ("kherson", "dnipropetrovsk", "kirovohrad", "odesa"),
    "crimea": ("kherson", "sevastopol"),
    "sevastopol": ("crimea",),
}


def candidates(
    query: str,
    limit: int = 8,
    oblast: str | None = None,
    oblasts: Sequence[str] | None = None,
) -> list[dict]:
    """Best gazetteer candidates for a normalised query.

    Scored with ``word_similarity``, not ``similarity``: ``name_search`` holds every name variant
    concatenated, so whole-string similarity penalises exactly the well-documented settlements it
    should favour — a full match on "kupiansk" scored 0.28 against a three-variant blob, and the
    Donetsk Kostiantynivka (pop. 78,179) lost to same-named hamlets purely for having more
    aliases. ``word_similarity`` scores the best-matching variant inside the blob instead, and is
    served by the same GIN trigram index.

    An oblast hint is applied in SQL rather than to an already-truncated candidate list, so the
    right settlement cannot be cut off before the filter runs. ``oblasts`` filters to any of
    several. The id is the last sort key so equal candidates always come back in the same order.
    """
    params: dict = {"q": query, "limit": limit}
    oblast_clause = ""
    if oblast:
        oblast_clause = "AND oblast = :oblast"
        params["oblast"] = oblast
    elif oblasts:
        oblast_clause = "AND oblast = ANY(:oblasts)"
        params["oblasts"] = list(oblasts)
    sql = text(
        f"""
        SELECT id, name_uk, name_ru, name_en, oblast, word_similarity(:q, name_search) AS s,
               ST_Y(geom) AS lat, ST_X(geom) AS lon, COALESCE(population, 0) AS pop
        FROM gazetteer
        WHERE :q <%% name_search
          {oblast_clause}
        ORDER BY s DESC, pop DESC, id
        LIMIT :limit
        """.replace("%%", "%")
    )
    rows = db.session.execute(sql, params).mappings().all()
    return [dict(r) for r in rows]


# --------------------------------------------------------------------------------------------
# placement context — where the front is, and where the article's other places are
# --------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class LinePosition:
    km: float      # distance to the edge of Russian-held territory
    held: bool     # inside Russian-held territory


class FrontLine:
    """Distances from gazetteer points to the edge of Russian-held territory.

    Measured against the ``ru`` control layer valid at the event's time (or the earliest one, for
    events older than every snapshot). The edge of that layer is mostly the line of contact, but
    also the occupied coastline and the stretch of state border the occupied areas touch — good
    enough to tell "at the front" from "50 km into the occupied rear", which is the distinction
    placement needs. Make one per geocoding pass: results are cached per snapshot.
    """

    def __init__(self) -> None:
        self._snapshot_ids: dict[dt.datetime | None, int | None] = {}
        self._positions: dict[tuple[int, int], LinePosition] = {}

    def _snapshot_id(self, at: dt.datetime | None) -> int | None:
        if at not in self._snapshot_ids:
            row = None
            if at is not None:
                row = db.session.execute(
                    text(
                        "SELECT id FROM frontline_snapshots WHERE layer = 'ru' AND valid_at <= :at "
                        "ORDER BY valid_at DESC LIMIT 1"
                    ),
                    {"at": at},
                ).first()
            if row is None:
                # No snapshot that old (or no time given): the earliest one is the closest in
                # time for an old event; with no time at all, take the newest.
                order = "ASC" if at is not None else "DESC"
                row = db.session.execute(
                    text(
                        "SELECT id FROM frontline_snapshots WHERE layer = 'ru' "
                        f"ORDER BY valid_at {order} LIMIT 1"
                    )
                ).first()
            self._snapshot_ids[at] = row.id if row else None
        return self._snapshot_ids[at]

    def measure(
        self, gazetteer_ids: Iterable[int], at: dt.datetime | None
    ) -> dict[int, LinePosition]:
        """Position of each gazetteer point relative to the line; {} when there is no line."""
        snapshot_id = self._snapshot_id(at)
        if snapshot_id is None:
            return {}
        ids = list(dict.fromkeys(gazetteer_ids))
        missing = [i for i in ids if (snapshot_id, i) not in self._positions]
        if missing:
            rows = db.session.execute(
                text(
                    """
                    SELECT g.id,
                           ST_Distance(ST_Boundary(s.geom)::geography, g.geom::geography) / 1000.0
                               AS km,
                           ST_Intersects(s.geom, g.geom) AS held
                    FROM frontline_snapshots s, gazetteer g
                    WHERE s.id = :sid AND g.id = ANY(:ids) AND NOT ST_IsEmpty(s.geom)
                    """
                ),
                {"sid": snapshot_id, "ids": missing},
            ).all()
            for row in rows:
                if row.km is not None:
                    self._positions[(snapshot_id, row.id)] = LinePosition(
                        float(row.km), bool(row.held)
                    )
        return {
            i: self._positions[(snapshot_id, i)] for i in ids if (snapshot_id, i) in self._positions
        }


@dataclass
class PlaceContext:
    """What the matcher may weigh beyond the name and the hint."""

    front: FrontLine | None = None      # set for FRONT_EVENT_TYPES: prefer readings near the line
    at: dt.datetime | None = None       # the event's time — which line to measure against
    # (lat, lon) of places named in the same sentence, where certain on their own
    anchors: tuple[tuple[float, float], ...] = ()


def great_circle_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in km."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(a))


def _spatial_costs(
    rows: list[dict], context: PlaceContext, hint: str | None
) -> tuple[dict[int, float], dict[int, dict], str] | None:
    """Cost in km per candidate (lower is likelier), its parts, and which evidence told them apart.

    The cost adds the distance to the line between FRONT_BAND_KM and FRONT_FAR_KM (front events
    only) and the
    distance to the nearest co-mentioned anchor up to SIBLING_RADIUS_KM, plus OFF_HINT_PENALTY_KM
    for a reading outside the hinted oblast. The parts keep the raw distances for the audit
    trail. None when no evidence tells the candidates apart.
    """
    parts: dict[int, dict] = {r["id"]: {} for r in rows}
    terms: dict[str, dict[int, float]] = {}
    if context.front is not None:
        line = context.front.measure([r["id"] for r in rows], context.at)
        if all(r["id"] in line for r in rows):
            terms["front"] = {}
            for r in rows:
                parts[r["id"]]["line_km"] = line[r["id"]].km
                terms["front"][r["id"]] = (
                    min(max(line[r["id"]].km, FRONT_BAND_KM), FRONT_FAR_KM) - FRONT_BAND_KM
                )
    if context.anchors:
        terms["siblings"] = {}
        for r in rows:
            km = min(
                great_circle_km(float(r["lat"]), float(r["lon"]), lat, lon)
                for lat, lon in context.anchors
            )
            parts[r["id"]]["anchor_km"] = km
            terms["siblings"][r["id"]] = min(km, SIBLING_RADIUS_KM)
    used = [name for name, term in terms.items() if max(term.values()) - min(term.values()) > 1e-6]
    if not used:
        return None
    costs = {
        r["id"]: sum(term[r["id"]] for term in terms.values())
        + (OFF_HINT_PENALTY_KM if hint and r["oblast"] != hint else 0.0)
        for r in rows
    }
    return costs, parts, "+".join(used)


def _choose(
    rows: list[dict], context: PlaceContext | None, hint: str | None
) -> tuple[dict, str, dict[int, float] | None, dict]:
    """Pick among equally good name matches → (row, basis, costs, evidence).

    A decisively larger town wins outright. Otherwise spatial evidence decides when the context
    has any, and population (then the lowest id) when it has none — the pre-context behaviour.
    """
    by_pop = sorted(rows, key=lambda r: (-int(r["pop"] or 0), -float(r["s"] or 0), r["id"]))
    top = by_pop[0]
    if len(rows) == 1:
        return top, "unique", None, {}
    top_pop, runner_pop = int(top["pop"] or 0), int(by_pop[1]["pop"] or 0)
    if top_pop >= MIN_DOMINANT_POPULATION and top_pop >= POPULATION_DOMINANCE * max(runner_pop, 1):
        return top, "population", None, {}
    spatial = _spatial_costs(rows, context, hint) if context is not None else None
    if spatial is not None:
        costs, parts, used = spatial
        best = min(
            rows, key=lambda r: (costs[r["id"]], -int(r["pop"] or 0), -float(r["s"] or 0), r["id"])
        )
        evidence = {k: round(v, 1) for k, v in parts[best["id"]].items()}
        evidence["candidates"] = len(rows)
        return best, used, costs, evidence
    return top, ("most_populous" if top_pop > runner_pop else "tie"), None, {}


_WORD_SPLIT = re.compile(r"[\s-]+")


def _words(value: str) -> int:
    return len([w for w in _WORD_SPLIT.split(value) if w])


def _compound(row: dict, query: str) -> bool:
    """Every name of this settlement has more words than the query."""
    counts = [_words(normalize(row.get(k))) for k in ("name_uk", "name_ru", "name_en")]
    counts = [c for c in counts if c]
    return bool(counts) and min(counts) > _words(query)


def _with_neighbours(
    query: str, hint: str, rows: list[dict], top_score: float, context: PlaceContext
) -> list[dict] | None:
    """The hinted readings plus near-front ones from bordering oblasts — or None to keep the
    hinted ones alone, which is the case unless every hinted reading lies deeper than
    DEEP_REAR_KM inside Russian-held territory."""
    neighbours = NEIGHBOUR_OBLASTS.get(hint)
    if not neighbours or context.front is None:
        return None
    line = context.front.measure([r["id"] for r in rows], context.at)
    if not all(
        r["id"] in line and line[r["id"]].held and line[r["id"]].km > DEEP_REAR_KM for r in rows
    ):
        return None
    floor = max(FALLBACK_MIN_SIMILARITY, top_score - SCORE_TIE_WINDOW)
    extra = [
        r
        for r in candidates(query, limit=CONTEXT_CANDIDATE_LIMIT, oblasts=neighbours)
        if float(r["s"] or 0) >= floor
    ]
    if not any(_compound(r, query) for r in rows):
        extra = [r for r in extra if not _compound(r, query)]
    near = context.front.measure([r["id"] for r in extra], context.at)
    extra = [r for r in extra if r["id"] in near and near[r["id"]].km <= DEEP_REAR_KM]
    return rows + extra if extra else None


def match_place(
    place_name: str | None,
    oblast_hint: str | None = None,
    context: PlaceContext | None = None,
) -> Match | None:
    """Resolve a free-text place name to a gazetteer point, or None (PLAN §12 steps 1-4).

    ``context`` decides between equally good candidates by where the front and the article's
    other places put them (see _choose), and lets a front event whose hinted readings all lie
    deep in the occupied rear be placed in a bordering oblast (see _with_neighbours).
    """
    query = normalize(place_name)
    if len(query) < 3:
        return None
    if query in NON_UKRAINE_PLACES:
        log.info("place %r is outside Ukraine — staying unplaced", place_name)
        return None

    hint = canonical_oblast(oblast_hint)
    hint_given = bool(oblast_hint and str(oblast_hint).strip())
    fell_back = False
    limit = CONTEXT_CANDIDATE_LIMIT if context is not None else 8
    rows = candidates(query, limit=limit, oblast=hint) if hint else []
    if not rows:
        # The country-wide fallback runs when there was no hint at all, when the hint didn't
        # canonicalize (often a foreign region — "Eysky District"), or when the hinted search
        # found nothing. In the latter two cases the extractor *claimed* to know the region and
        # that knowledge couldn't be used, so only a near-exact hit may place the event.
        fell_back = hint_given
        rows = candidates(query, limit=limit)
        hint = None
    if not rows:
        return None

    top_score = float(rows[0]["s"] or 0)
    if top_score < settings.gazetteer_min_similarity:
        return None
    if fell_back and top_score < FALLBACK_MIN_SIMILARITY:
        log.info(
            "place %r: no match in hinted oblast %r and country-wide best %.2f is below the "
            "fallback floor — staying unplaced",
            place_name,
            oblast_hint,
            top_score,
        )
        return None

    # word_similarity saturates at 1.0 for any exact variant hit, so several settlements routinely
    # tie. Within the tie window, _choose settles it: a decisively larger town, else the spatial
    # evidence in the context, else population — a report naming "Киев" means the capital, not a
    # like-named village that happened to sort first.
    tie_group = [r for r in rows if top_score - float(r["s"] or 0) <= SCORE_TIE_WINDOW]
    # word_similarity also saturates for a compound name that merely *contains* the query:
    # "Куп'янськ" scores 1.0 against Куп'янськ-Вузловий too. A name of the query's own length
    # comes first. (Word counts, not spellings: "Konstantinovka" must still find Костянтинівка.)
    simple = [r for r in tie_group if not _compound(r, query)]
    tie_group = simple or tie_group
    if hint and context is not None:
        tie_group = _with_neighbours(query, hint, tie_group, top_score, context) or tie_group
    best, basis, costs, evidence = _choose(tie_group, context, hint)

    # Step 3: genuine near-ties in different oblasts with no oblast context stay unplaced. A
    # decisively larger settlement is not a genuine tie, and neither is one the spatial evidence
    # prefers by DECISIVE_MARGIN_KM.
    rivals = [
        r
        for r in tie_group
        if r["id"] != best["id"]
        and (r["oblast"] or "") != (best["oblast"] or "")
        and int(best["pop"] or 0) < POPULATION_DOMINANCE * max(int(r["pop"] or 0), 1)
        and (costs is None or costs[r["id"]] - costs[best["id"]] < DECISIVE_MARGIN_KM)
    ]
    ambiguous = bool(rivals) and not hint
    if ambiguous:
        log.info(
            "ambiguous place %r: %s vs %s",
            place_name,
            best["oblast"],
            sorted({r["oblast"] for r in rivals}),
        )

    if hint:
        resolution = "hinted" if best["oblast"] == hint else "neighbour"
    else:
        resolution = "fallback" if fell_back else "countrywide"
    return Match(
        gazetteer_id=best["id"],
        name=best["name_uk"],
        oblast=best["oblast"],
        similarity=float(best["s"]),
        lat=float(best["lat"]),
        lon=float(best["lon"]),
        ambiguous=ambiguous,
        resolution=resolution,
        basis=basis,
        evidence=evidence,
    )


def geo_meta(match: Match, oblast_hint: str | None) -> dict:
    """The audit trail stored on a placed event (ExtractedEvent.geo_meta)."""
    meta = {
        "resolution": match.resolution,
        "similarity": round(match.similarity, 3),
        "hint": oblast_hint,
        "basis": match.basis,
    }
    meta.update(match.evidence)
    return meta


# --------------------------------------------------------------------------------------------
# co-mentions — which places an article names together
# --------------------------------------------------------------------------------------------
# Abbreviations whose full stop does not end a sentence ("в районі н.п. Тернове", "с. Іванівка").
_ABBREVIATION = re.compile(
    r"\b(н\.\s?п|с|м|смт|сел|обл|р-ну|р-н|напр|ім|вул|пгт|нп|г|п|д)\.", re.IGNORECASE
)
_SENTENCE_BREAK = re.compile(r"(?<=[.!?…;])\s+|\n+")

# Case endings add at most this many letters to a transliterated name: Тернове → Тернового
# ("ternove" → "ternovoho"), Калинівське → Калинівського. Wider would let "Мирне" match
# "Мирноград".
_INFLECTION_SLACK = 3


def _sentences(body: str) -> list[str]:
    body = _ABBREVIATION.sub(lambda m: m.group(1).replace(".", " "), body)
    return [s for s in _SENTENCE_BREAK.split(body) if s.strip()]


def _stem(token: str) -> str:
    if len(token) >= 6:
        return token[:-2]
    if len(token) >= 4:
        return token[:-1]
    return token


def _mentions(tokens: list[str], name_tokens: list[str]) -> bool:
    n = len(name_tokens)
    for i in range(len(tokens) - n + 1):
        if all(
            tokens[i + j].startswith(_stem(name_tokens[j]))
            and len(tokens[i + j]) <= len(name_tokens[j]) + _INFLECTION_SLACK
            for j in range(n)
        ):
            return True
    return False


def co_mentions(body: str | None, names: Iterable[str]) -> dict[str, set[str]]:
    """Each name → the other names that share at least one sentence with it in ``body``.

    War summaries go one sentence per axis ("on the Oleksandrivka direction the enemy attacked
    towards Ternove"), so a sentence is the unit within which named places are near each other;
    a digest's other sentences are a whole front away. Names match on transliterated stems,
    which absorbs case endings and the uk/ru spelling split.
    """
    keyed = {name: normalize(name).split() for name in dict.fromkeys(n for n in names if n)}
    out: dict[str, set[str]] = {name: set() for name in keyed}
    if not body:
        return out
    for sentence in _sentences(body):
        tokens = normalize(sentence).split()
        present = [name for name, toks in keyed.items() if toks and _mentions(tokens, toks)]
        for name in present:
            out[name].update(
                other for other in present if keyed[other] != keyed[name]
            )
    return out


# Readings certain enough on their own to anchor a co-mentioned place.
_ANCHOR_BASES = ("unique", "population")


def place_events(events: Sequence, front: FrontLine | None = None) -> dict[int, Match | None]:
    """Gazetteer matches for extracted events, each weighed in the context of its own article.

    Per news item, places named in the same sentence anchor each other. Only readings certain on
    their own become anchors (explicit coordinates, a manual placement, a single candidate, a
    decisively larger town), so one guess cannot pull another. Front event types also prefer
    readings near the line of contact at the event's time. Callers filter out events the
    extractor placed outside Ukraine; their siblings are skipped as anchors here.
    """
    front = front or FrontLine()
    by_item: dict[int, list] = defaultdict(list)
    for event in events:
        by_item[event.news_item_id].append(event)

    results: dict[int, Match | None] = {}
    for item_id, targets in by_item.items():
        item = targets[0].news_item
        siblings = [e for e in item.events if e.place_name_raw]
        mentions = co_mentions(
            f"{item.title or ''}\n{item.body or ''}", [e.place_name_raw for e in siblings]
        )

        # Points certain without any context: explicit coordinates and manual placements...
        anchors: dict[str, tuple[float, float]] = {}
        for row in db.session.execute(
            text(
                "SELECT place_name_raw, ST_Y(geom) AS lat, ST_X(geom) AS lon "
                "FROM extracted_events WHERE news_item_id = :nid AND geom IS NOT NULL "
                "AND place_name_raw IS NOT NULL AND (coord_source = 'explicit_coords' "
                "OR geo_meta->>'resolution' = 'manual')"
            ),
            {"nid": item_id},
        ):
            anchors.setdefault(row.place_name_raw, (float(row.lat), float(row.lon)))
        # ...and names with only one plausible reading.
        for sibling in siblings:
            raw = sibling.llm_raw or {}
            if sibling.place_name_raw in anchors or raw.get("country") not in (None, "ua"):
                continue
            match = match_place(sibling.place_name_raw, raw.get("oblast"))
            if match and not match.ambiguous and match.basis in _ANCHOR_BASES:
                anchors[sibling.place_name_raw] = (match.lat, match.lon)

        for event in targets:
            name = event.place_name_raw
            context = PlaceContext(
                front=front if event.event_type in FRONT_EVENT_TYPES else None,
                at=event.occurred_at,
                anchors=tuple(anchors[n] for n in sorted(mentions.get(name, ())) if n in anchors),
            )
            results[event.id] = match_place(name, (event.llm_raw or {}).get("oblast"), context)
    return results
