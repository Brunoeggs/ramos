"""Company size: bands, stated, and what a fund is not.

Pure and I/O-free. This replaces a bare `large = 1e10` that sat inside a
`pipeline.stats` helper with no name, no version and no reason written down. The
threshold itself is unchanged for the large band -- what changes is that it is now
declared, versioned, testable, and accompanied by the three bands below it instead
of a single large/not-large split that reported a mid-cap and a micro-cap as the
same thing.

**The bands are a convention, not a measurement, so they are dated.** The figures
below are the ordinary United States market-capitalisation bands as index
providers and consultants use them; nothing about them is derived from this
database and nothing in them was chosen by looking at the portfolios in it. That
last point is the one worth protecting: a band edge fitted to make the current
book look tidy would move the moment the book did.

**A fund is never sorted by these**, and that is the whole reason this module is
careful. The vendor answers `marketcap` for an ETF as readily as for a company,
and what it returns is assets under management -- 808bn for SPY, 620m for CLIP.
Both are real numbers and neither is a company's size. SPY holds five hundred
large companies and is not itself a large company; CLIP holds Treasury bills and
is not a small one. `db.analytics.market_caps` excludes funds at the query, and
`classify` refuses a security it is told is a fund even if a capitalisation is
handed to it, because two guards on the error that matters is not one too many.

**Seeing through a fund to the size of what it holds is not implemented, and the
reason is data rather than method.** The method is obvious -- weight each
constituent's own capitalisation by its weight in the fund. The data is not there:
`etf_holding` carries constituent tickers and weights, but a constituent's
capitalisation lives in `security.market_cap`, and this database holds thirty
securities against SPY's five hundred and three. The look-through would resolve a
handful of constituents and report the rest as unknown, which is a worse answer
than declining. What it would take is written in the lineage doc.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass

#: The size methodology, versioned like every other convention in this codebase
#: that a number depends on. Bumped when a band edge moves, so a stored or quoted
#: split can be read against the boundaries that produced it.
SIZE_POLICY = "2026.1"

#: Band floors in units of currency, largest first. Read as "at or above".
#:
#: 200bn  mega      the largest companies; kept separate from large because a
#:                  book of megacaps and a book of 12bn names are not the same
#:                  book, and a single large band calls them both large.
#:  10bn  large
#:   2bn  mid
#: 300m   small
#:      0 micro     everything positive below small.
BANDS: tuple[tuple[str, float], ...] = (
    ("Mega cap", 200e9),
    ("Large cap", 10e9),
    ("Mid cap", 2e9),
    ("Small cap", 300e6),
    ("Micro cap", 0.0),
)

#: The band a `Split` reports as its headline, so one figure can stand for the
#: book. Mega is a subdivision of large rather than a rival to it: a reader asking
#: "how large-cap is this book" means 10bn and up, and answering with only the
#: 200bn-and-up share would understate it.
LARGE_FLOOR = 10e9

#: Share of gross weight that must carry a usable capitalisation before a split is
#: published. The same floor Phase 7's income engine applies, for the same reason:
#: a percentage of a fifth of a book, printed without qualification, describes
#: nothing. Below it the coverage is reported and the split withheld.
MINIMUM_COVERAGE = 0.50


def band_for(market_cap: float) -> str | None:
    """The band a capitalisation falls in, or `None` if it is not one."""
    if market_cap is None or not math.isfinite(market_cap) or market_cap <= 0.0:
        return None
    for name, floor in BANDS:
        if market_cap >= floor:
            return name
    return None


@dataclass(frozen=True, slots=True)
class Split:
    """How a book's gross weight divides across the size bands.

    `by_band` sums to `covered`, never to one: the uncovered part is a real part of
    the book and normalising it away would report a split over a third of a book
    as the book's. On a book with no weight in it every field is zero, for the
    reason `geography.Geography` gives: there is no whole to divide.

    `large_share` is the fraction *of the measured part* at or above `LARGE_FLOOR`,
    which is the only base under which it is comparable between two books with
    different coverage -- and it is why `covered` must be quoted beside it every
    time.
    """

    by_band: Mapping[str, float]
    covered: float
    large_share: float | None
    uncovered: tuple[str, ...]
    funds: tuple[str, ...]
    publishable: bool


def classify(
    weights: Mapping[str, float],
    *,
    market_caps: Mapping[str, float],
    funds: frozenset[str] = frozenset(),
) -> Split:
    """Split a book by company size, over the part of it that has one.

    Gross weight, as everywhere else geography and exposure are measured: a short
    in a megacap is exposure to a megacap, and signing it would net two positions
    in the same band into a number describing neither.
    """
    gross = math.fsum(abs(w) for w in weights.values())
    if gross <= 0.0:
        return Split({}, 0.0, None, tuple(sorted(weights)), (), False)

    by_band: dict[str, float] = {}
    covered = 0.0
    large = 0.0
    uncovered: list[str] = []
    seen_funds: list[str] = []
    for ticker, weight in weights.items():
        symbol = ticker.upper()
        share = abs(weight) / gross
        if symbol in funds:
            # Refused even when a capitalisation is available for it. See the
            # module docstring: what the vendor reports for a fund is its assets.
            seen_funds.append(symbol)
            uncovered.append(symbol)
            continue
        cap = market_caps.get(symbol)
        band = band_for(cap) if cap is not None else None
        if band is None:
            uncovered.append(symbol)
            continue
        by_band[band] = by_band.get(band, 0.0) + share
        covered += share
        if cap is not None and cap >= LARGE_FLOOR:
            large += share

    order = {name: i for i, (name, _) in enumerate(BANDS)}
    return Split(
        by_band=dict(sorted(by_band.items(), key=lambda kv: order.get(kv[0], 99))),
        covered=covered,
        large_share=(large / covered) if covered > 0 else None,
        uncovered=tuple(sorted(uncovered)),
        funds=tuple(sorted(seen_funds)),
        publishable=covered >= MINIMUM_COVERAGE,
    )
