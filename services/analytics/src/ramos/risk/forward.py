"""Forward risk: what options pricing expects, against what actually happened.

Every other number in Phase 4 is backward-looking. This one is not, and that is the
point — the architecture calls it *"the differentiator versus Nitrogen"*, whose risk
number is computed entirely from historical return distributions. An options market
publishes a price for future volatility every day, and reading it is strictly more
information than reading the past.

The horizon problem, and why it is already solved here
---------------------------------------------------------------------------
Comparing a 30-day implied volatility against a five-year realized volatility is
meaningless, and §23 of the brief forbids it. Matching horizons by hand is fiddly
and easy to get subtly wrong.

The vendor removes the problem. `/api/stock/{t}/volatility/realized` returns, per
day, an `implied_volatility` **and** the `realized_volatility` of the window that
implied figure was pricing — with `unshifted_rv_date` naming where that window
ends. Measured while building this: `date: 2025-08-19` pairs with
`unshifted_rv_date: 2025-09-17`, twenty-nine days later. So the two legs are
horizon-matched at source, on one calendar, in one unit.

The trap inside that convenience
---------------------------------------------------------------------------
**That realized figure is forward-looking from its own row's date.** The realized
volatility on 19 August is computed from returns *after* 19 August. Three
consequences, each handled explicitly here:

1. It is not "today's realized volatility". Presenting it as a trailing measure
   would be a look-ahead error dressed as a data field. It is labelled as what it
   is: what the market went on to do.
2. The newest rows have no realized leg at all, because that window has not closed.
   The vendor sends `null`, and a zero substituted there would read as "the market
   was perfectly calm", which is the most dangerous possible wrong answer.
3. The *current* implied volatility is real and usable today; only the pairing is
   delayed. So the current implied reading and the historical premium are reported
   as two separate things.

There is a second realized volatility at the vendor — `volatility/stats.rv`, which
is *trailing* — and mixing the two would compare a forward window against a
backward one. Only the series endpoint is used here.

Portfolio-level implied volatility is deliberately absent
---------------------------------------------------------------------------
§25 is explicit and correct: a weighted average of constituent implied volatilities
is not a portfolio implied volatility. It ignores correlation entirely, and would
overstate the risk of any diversified book by exactly the amount diversification
helps. Doing it properly needs an implied *correlation* matrix, which no available
endpoint provides. So constituent-level comparisons are reported and the portfolio
aggregate is declared unavailable, with the reason stated on screen.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from ramos.analytics.types import finite
from ramos.risk.types import FamilyStatus

#: The vendor's implied-volatility tenor for this endpoint, in calendar days.
#: Derived from the data rather than assumed: `unshifted_rv_date - date` is ~29-30
#: days on every row observed. Stamped onto every result.
IV_TENOR_DAYS = 30

#: Beyond this, the newest stored reading is not "current" any more.
STALE_AFTER_DAYS = 5

#: Fewer completed pairs than this and no premium statistic is reported. A
#: variance risk premium averaged over a handful of overlapping windows is noise
#: with a confident name.
MIN_PAIRS = 60


@dataclass(frozen=True, slots=True)
class VolatilityPoint:
    """One day's implied reading and the realized volatility it was pricing.

    `realized` is `None` for the most recent ~30 days by construction: the window
    that reading was predicting has not finished. That is a fact about the
    measurement, not missing data, and it is never filled in.
    """

    day: date
    implied: float | None = None
    realized: float | None = None
    iv_rank: float | None = None
    implied_move: float | None = None
    variance_risk_premium: float | None = None

    @property
    def paired(self) -> bool:
        return self.implied is not None and self.realized is not None

    def as_dict(self) -> dict[str, Any]:
        return {
            "day": self.day.isoformat(),
            "implied": self.implied,
            "realized": self.realized,
            "iv_rank": self.iv_rank,
            "implied_move": self.implied_move,
            "variance_risk_premium": self.variance_risk_premium,
        }


@dataclass(frozen=True, slots=True)
class SecurityForward:
    """One security's forward-risk reading."""

    ticker: str
    weight: float
    #: The most recent implied volatility, annualized as a fraction.
    implied: float | None = None
    implied_day: date | None = None
    #: The most recent *completed* pairing, and the gap between its legs.
    last_realized: float | None = None
    last_realized_day: date | None = None
    #: Mean of `implied - realized` over completed pairs. Positive means options
    #: have on average charged more than the market went on to deliver.
    average_premium: float | None = None
    #: How many completed pairs that average is over.
    pairs: int = 0
    #: Where this security's current implied sits in its own stored range.
    iv_rank: float | None = None
    stale: bool = False
    status: FamilyStatus = FamilyStatus.UNAVAILABLE
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "weight": self.weight,
            "implied": self.implied,
            "implied_day": self.implied_day.isoformat() if self.implied_day else None,
            "last_realized": self.last_realized,
            "last_realized_day": (
                self.last_realized_day.isoformat() if self.last_realized_day else None
            ),
            "average_premium": self.average_premium,
            "pairs": self.pairs,
            "iv_rank": self.iv_rank,
            "stale": self.stale,
            "status": self.status.value,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class ForwardRisk:
    """What the options market expects of this book's constituents.

    Deliberately **not** a portfolio implied volatility. See the module note: a
    weighted average of constituent implieds ignores correlation and overstates a
    diversified book by exactly the amount its diversification is worth.
    """

    securities: tuple[SecurityForward, ...] = ()
    #: Weight of the book with a usable current implied reading. The honest
    #: denominator for everything above — a reading covering 40% of a portfolio is
    #: a different claim from one covering all of it.
    covered_weight: float = 0.0
    #: Securities with no stored volatility data at all.
    uncovered: tuple[str, ...] = ()
    stale: tuple[str, ...] = ()
    iv_tenor_days: int = IV_TENOR_DAYS
    realized_horizon_days: int = IV_TENOR_DAYS
    source: str = "unusual_whales"
    as_of: date | None = None
    status: FamilyStatus = FamilyStatus.UNAVAILABLE
    note: str = ""
    warnings: tuple[str, ...] = ()

    @property
    def available(self) -> bool:
        return self.status is FamilyStatus.AVAILABLE

    def as_dict(self) -> dict[str, Any]:
        return {
            "securities": [s.as_dict() for s in self.securities],
            "covered_weight": self.covered_weight,
            "uncovered": list(self.uncovered),
            "stale": list(self.stale),
            "iv_tenor_days": self.iv_tenor_days,
            "realized_horizon_days": self.realized_horizon_days,
            "source": self.source,
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "status": self.status.value,
            "available": self.available,
            "note": self.note,
            "warnings": list(self.warnings),
            # Stated in the payload, not only in prose, so a consumer cannot read
            # the absence of a portfolio figure as an oversight.
            "portfolio_implied": None,
            "portfolio_implied_reason": (
                "A portfolio's implied volatility is not the weighted average of "
                "its holdings' implied volatilities — that ignores how they move "
                "together and overstates any diversified book. Computing it "
                "properly needs implied correlations, which this data source does "
                "not publish, so no portfolio-level figure is offered."
            ),
        }


def _series_for(
    points: Sequence[VolatilityPoint],
) -> tuple[VolatilityPoint | None, VolatilityPoint | None, list[VolatilityPoint]]:
    """The latest reading, the latest completed pair, and every completed pair."""
    ordered = sorted(points, key=lambda p: p.day)
    latest = next(
        (p for p in reversed(ordered) if p.implied is not None), None
    )
    paired = [p for p in ordered if p.paired]
    return latest, (paired[-1] if paired else None), paired


def forward_risk(
    weights: Mapping[str, float],
    series: Mapping[str, Sequence[VolatilityPoint]],
    *,
    today: date | None = None,
    minimum_pairs: int = MIN_PAIRS,
) -> ForwardRisk:
    """Compare implied against subsequently-realized volatility, per security.

    `weights` is the portfolio's signed NAV fractions; coverage is measured on
    gross, because a short position's forward risk is just as relevant as a long
    one's and a signed denominator would let two positions cancel into a coverage
    figure that describes neither.
    """
    today = today or date.today()
    gross = math.fsum(abs(w) for w in weights.values()) or 1.0

    rows: list[SecurityForward] = []
    uncovered: list[str] = []
    stale: list[str] = []
    covered = 0.0
    as_of: date | None = None

    for ticker in sorted(weights):
        weight = weights[ticker]
        points = series.get(ticker) or ()
        if not points:
            uncovered.append(ticker)
            rows.append(
                SecurityForward(
                    ticker=ticker,
                    weight=finite(weight) or 0.0,
                    status=FamilyStatus.UNAVAILABLE,
                    note=(
                        "No implied-volatility data is stored for this security, so "
                        "no forward reading is available for it."
                    ),
                )
            )
            continue

        latest, last_pair, pairs = _series_for(points)
        if latest is None:
            uncovered.append(ticker)
            rows.append(
                SecurityForward(
                    ticker=ticker,
                    weight=finite(weight) or 0.0,
                    status=FamilyStatus.UNAVAILABLE,
                    note="Stored volatility data holds no implied reading.",
                )
            )
            continue

        is_stale = (today - latest.day).days > STALE_AFTER_DAYS
        if is_stale:
            stale.append(ticker)
        else:
            covered += abs(weight)
        as_of = max(as_of, latest.day) if as_of else latest.day

        premium = None
        if len(pairs) >= minimum_pairs:
            premium = math.fsum(p.implied - p.realized for p in pairs) / len(pairs)

        note = ""
        if len(pairs) < minimum_pairs:
            note = (
                f"Only {len(pairs)} completed implied-versus-realized pairs are "
                f"stored, below the {minimum_pairs} needed to average a premium, "
                "so the current implied reading is shown without one."
            )
        if is_stale:
            note = (
                f"The most recent reading is from {latest.day.isoformat()}, which "
                "is no longer current."
            )

        rows.append(
            SecurityForward(
                ticker=ticker,
                weight=finite(weight) or 0.0,
                implied=finite(latest.implied),
                implied_day=latest.day,
                last_realized=finite(last_pair.realized) if last_pair else None,
                last_realized_day=last_pair.day if last_pair else None,
                average_premium=finite(premium),
                pairs=len(pairs),
                iv_rank=finite(latest.iv_rank),
                stale=is_stale,
                status=FamilyStatus.AVAILABLE,
                note=note,
            )
        )

    rows.sort(key=lambda s: (-abs(s.weight), s.ticker))
    coverage = covered / gross

    warnings: list[str] = []
    if uncovered:
        warnings.append(
            f"{', '.join(uncovered)} {'has' if len(uncovered) == 1 else 'have'} no "
            "stored implied volatility, so the readings below cover only part of "
            "this book."
        )
    if stale:
        warnings.append(
            f"The most recent reading for {', '.join(stale)} is more than "
            f"{STALE_AFTER_DAYS} days old and is not treated as current."
        )

    if coverage <= 0.0:
        return ForwardRisk(
            securities=tuple(rows),
            covered_weight=0.0,
            uncovered=tuple(uncovered),
            stale=tuple(stale),
            as_of=as_of,
            status=FamilyStatus.UNAVAILABLE,
            note=(
                "No current implied-volatility reading is stored for any holding "
                "in this portfolio."
            ),
            warnings=tuple(warnings),
        )

    return ForwardRisk(
        securities=tuple(rows),
        covered_weight=finite(coverage) or 0.0,
        uncovered=tuple(uncovered),
        stale=tuple(stale),
        as_of=as_of,
        status=FamilyStatus.AVAILABLE,
        note=(
            f"Implied volatility is the {IV_TENOR_DAYS}-day figure priced by the "
            "options market on the date shown. The realized figure beside it is "
            f"what the following {IV_TENOR_DAYS} days actually delivered — so the "
            "two describe the same window and are directly comparable, and the "
            "most recent readings have no realized leg yet because that window has "
            "not closed. A positive average premium means options have charged "
            "more for this security's risk than it went on to deliver."
        ),
        warnings=tuple(warnings),
    )
