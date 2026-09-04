"""Country of risk: one vocabulary, and what counts as a breakdown.

Pure and I/O-free, like the rest of `marketdata`. Two sources answer the question
"where is this exposure" and they do not speak the same language:

- a company's own profile says `country`, and every value in this database is
  `USA`;
- a fund's published weights say `country` too, and the same place is
  `United States`.

Left alone that puts one country in two rows of the same table -- the `BRK.B` /
`BRKB` defect one column over, which this codebase reports rather than repairs
because reconciling ticker symbologies needs a mapping nobody has. Country names
are different: the two value sets are small, closed and observed, and `USA` and
`United States` are the same country by inspection rather than by guess. So the
aliasing is done, explicitly, in `_ALIASES`, and `test_geography_pure` fails if a
value appears in both vocabularies without one.

**What is not aliased is not renamed.** An unrecognised country keeps the name the
vendor gave it and is reported under it.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

#: Values a fund's country list carries that are not countries. The vendor mixes
#: aggregates and placeholders into the same array as real countries -- NVDY's
#: list reads `Other 100%, Cash 1.81%, United States 1.37%, N/A 0%` -- so these
#: are recognised as "somewhere unstated" and never apportioned to a place.
#: `Other` is the important one: it is a real published answer for a fund whose
#: holdings are options and cash, and CLIP's entire list is that single row.
UNPLACED = frozenset({"OTHER", "CASH", "N/A", "NA", "", "UNKNOWN", "-"})

#: The one alias this data needs, and the reason it is safe to make: both values
#: are present in this database, they name the same country, and nothing else in
#: either vocabulary collides. Keyed on the upper-cased source value.
_ALIASES: Mapping[str, str] = {
    "USA": "United States",
    "US": "United States",
    "UNITED STATES OF AMERICA": "United States",
    "UK": "United Kingdom",
}

#: How far a fund's published country weights may miss 1.0 and still be treated
#: as a breakdown of that fund.
#:
#: **A published breakdown that does not sum to one is not a breakdown**, and this
#: is the constant that says so. Measured live: SPY 100.26% and IWM 99.71% are
#: rounding over ten and sixteen rows quoted to four decimals; QQQ 104.12% and
#: NVDY 103.18% are not rounding -- they are aggregate rows sitting in the same
#: array as the countries, so the list double-counts and cannot apportion
#: anything. Apportioning a book by a breakdown that overshoots by four points
#: would put weight in places the fund does not hold, which is worse than saying
#: the fund's geography is unavailable.
RECONCILE_TOLERANCE = 0.01


def canonical_country(value: object) -> str | None:
    """One country name, or `None` for anything that does not name a place."""
    if value is None:
        return None
    text = " ".join(str(value).split())
    if not text or text.upper() in UNPLACED:
        return None
    return _ALIASES.get(text.upper(), text)


@dataclass(frozen=True, slots=True)
class CountryMix:
    """A fund's published geography, as published.

    `placed` holds the named countries; `unplaced` is the weight the fund itself
    reports as somewhere it does not name. `total` is what the whole published
    list summed to before anything was judged, which is the number
    `reconciles` is about -- kept so a caller can say by how much a refused list
    missed rather than only that it did.
    """

    placed: Mapping[str, float]
    unplaced: float
    total: float
    reconciles: bool

    @property
    def placed_weight(self) -> float:
        return math.fsum(self.placed.values())


def parse_country_weights(rows: Sequence[Mapping[str, object]] | None) -> CountryMix:
    """A fund's country array, canonicalised and checked against itself.

    Nothing is renormalised. The weights are used as the fund published them, and
    a list that does not add up is marked as not reconciling rather than scaled to
    fit -- the same rule `risk.lookthrough` applies to a fund's constituent
    weights, for the same reason: scaling asserts the undisclosed part resembles
    the disclosed part, and nobody said that.
    """
    placed: dict[str, float] = {}
    unplaced = 0.0
    total = 0.0
    for row in rows or ():
        if not isinstance(row, Mapping):
            continue
        try:
            weight = float(row.get("weight"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if not math.isfinite(weight) or weight <= 0.0:
            continue
        total += weight
        name = canonical_country(row.get("country"))
        if name is None:
            unplaced += weight
        else:
            placed[name] = placed.get(name, 0.0) + weight
    return CountryMix(
        placed=placed,
        unplaced=unplaced,
        total=total,
        reconciles=bool(rows) and abs(total - 1.0) <= RECONCILE_TOLERANCE,
    )


@dataclass(frozen=True, slots=True)
class Geography:
    """Where a book's gross weight sits, and how much of it is placed at all.

    `by_country` sums to `placed`, and `placed + unplaced + unknown` comes to
    `1 + published_rounding` **for any book with weight in it**. Every one of the
    four is reported.

    The exception, stated because a blanket claim would be wrong: a book with no
    holdings, or one whose weights are all zero, returns four zeros. There is no
    whole for the parts to sum to, and reporting `unknown = 1.0` for a book that
    holds nothing would invent a position.

    `unplaced` is weight a source explicitly declined to place -- a fund's own
    `Other` row. `unknown` is weight nothing was asked about or nothing answered
    for. They are different facts and reporting them as one would hide which of
    the two is fixable: the first needs a better disclosure from the fund, the
    second needs an ingest.

    **`published_rounding` is why the three do not total exactly one, and it is
    carried rather than absorbed.** A fund's country list is used at the weights
    the fund published, and those do not sum to one either -- SPY's comes to
    100.26% and IWM's to 99.71%. Scaling each list to one would make this book
    total exactly 1 and would be a quiet assertion that the fund's rounding
    belongs somewhere in particular. Folding the difference into `unknown`
    instead would misreport a fund's rounding as a Ramos coverage gap. So it is
    its own number, it is signed, and it is bounded by `RECONCILE_TOLERANCE`
    times the weight held in funds -- at most ten basis points on a book wholly
    invested in them.
    """

    by_country: Mapping[str, float]
    placed: float
    unplaced: float
    unknown: float
    #: The two provenances of `placed`, and they sum to it. Deliberately *placed*
    #: weight rather than weight routed down each path: a fund can be looked
    #: through successfully and still place nothing, because its own answer is
    #: that it does not name where its assets sit. CLIP is that fund -- its
    #: published geography is the single row `Other 100%` -- and counting its
    #: whole weight as "seen through a fund" made a note claim a coverage the
    #: table underneath it did not show.
    placed_direct: float
    placed_via_funds: float
    published_rounding: float
    #: Funds whose published breakdown was read successfully, whether or not it
    #: placed anything. Not a coverage figure; a count of what was consulted.
    funds_read: tuple[str, ...]
    uncovered: tuple[str, ...]
    refused: tuple[str, ...]


def build_geography(
    weights: Mapping[str, float],
    *,
    countries: Mapping[str, str],
    fund_mixes: Mapping[str, CountryMix],
) -> Geography:
    """Combine a company's own country with a fund's published breakdown.

    Every holding takes exactly one of three routes and the routes cannot overlap,
    because a security is either a fund with a usable published breakdown or it is
    not:

    1. a fund whose country list reconciles -- its weight is apportioned across
       that list, and the part the fund itself does not place stays unplaced;
    2. anything with a stored country of its own -- its whole weight goes there;
    3. everything else -- carried as `unknown` and named in `uncovered`, never
       assigned to a country because a neighbouring fact suggested one.

    Gross weight, not net: a short position's geography is exposure to that place
    whichever way it points, and a signed sum would net two holdings in the same
    country into a number that describes neither. Phase 4's look-through makes the
    same choice for the same reason.
    """
    gross = math.fsum(abs(w) for w in weights.values())
    if gross <= 0.0:
        return Geography({}, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, (), (), ())

    by_country: dict[str, float] = {}
    unplaced = 0.0
    unknown = 0.0
    placed_direct = 0.0
    placed_via_funds = 0.0
    rounding = 0.0
    funds_read: list[str] = []
    uncovered: list[str] = []
    refused: list[str] = []

    for ticker, weight in weights.items():
        share = abs(weight) / gross
        symbol = ticker.upper()
        mix = fund_mixes.get(symbol)
        if mix is not None and mix.reconciles:
            for country, fraction in mix.placed.items():
                by_country[country] = by_country.get(country, 0.0) + share * fraction
            placed_via_funds += share * mix.placed_weight
            unplaced += share * mix.unplaced
            rounding += share * (mix.total - 1.0)
            funds_read.append(symbol)
            continue
        if mix is not None:
            # The fund answered and the answer does not add up. Recorded by name,
            # because "we did not ask" and "the reply was unusable" call for
            # different next actions and only one of them is a Ramos problem.
            refused.append(symbol)
        country = canonical_country(countries.get(symbol))
        if country is not None:
            by_country[country] = by_country.get(country, 0.0) + share
            placed_direct += share
            continue
        unknown += share
        uncovered.append(symbol)

    return Geography(
        by_country=dict(sorted(by_country.items(), key=lambda kv: -kv[1])),
        placed=math.fsum(by_country.values()),
        unplaced=unplaced,
        unknown=unknown,
        placed_direct=placed_direct,
        placed_via_funds=placed_via_funds,
        published_rounding=rounding,
        funds_read=tuple(sorted(funds_read)),
        uncovered=tuple(sorted(uncovered)),
        refused=tuple(sorted(refused)),
    )
