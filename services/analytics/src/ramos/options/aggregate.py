"""Portfolio Greeks: scaling, summing, and saying what was left out.

The arithmetic is trivial and the bookkeeping is not. Every total here is
`Σ (per-share Greek × contracts × multiplier)` over the positions that have that
Greek — and the set of positions that have it differs Greek by Greek, because a
vendor row can carry a delta and no vega. So each total reports its own coverage
rather than the portfolio's, and a total computed from six of eight positions says
six of eight (§47).

Nothing here substitutes a zero for an absent Greek, forward-fills a stale quote,
or drops the sign on a short. Each of those would make the totals look complete,
which is exactly the failure worth preventing: a portfolio delta is checked against
intuition, and a slightly-wrong one passes that check.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import date

from ramos.options.types import (
    VENDOR_UNITS,
    GreekSet,
    GreekTotal,
    OptionPosition,
    OptionStatus,
    PortfolioGreeks,
)

#: A quote older than this is reported stale rather than used silently. Options
#: decay daily, so yesterday's mark on a weekly contract is a materially different
#: number, and a stale Greek is worse than an absent one because it looks current.
STALE_AFTER_DAYS = 3

#: The five aggregated, with the unit each total is expressed in.
_GREEKS = (
    ("delta", "shares of the underlying"),
    ("gamma", "delta per $1 move in the underlying"),
    ("theta", "currency per calendar day"),
    ("vega", "currency per 1 percentage point of implied volatility"),
    ("rho", "currency per 1 percentage point of rates"),
)


def classify(position: OptionPosition, as_of: date) -> OptionStatus:
    """What state a position is in, before anything is added up.

    Order matters: expiry beats a missing quote, because "this contract expired"
    is a more useful thing to be told than "no price available", and a stale quote
    beats missing Greeks for the same reason.
    """
    if position.contract.is_expired(as_of):
        return OptionStatus.EXPIRED
    if position.mark is None:
        return OptionStatus.NO_QUOTE
    if position.quote_age_days is not None and position.quote_age_days > STALE_AFTER_DAYS:
        return OptionStatus.STALE
    if not position.greeks.has_any:
        return OptionStatus.NO_GREEKS
    return OptionStatus.OK


def aggregate(
    positions: Sequence[OptionPosition], *, as_of: date
) -> PortfolioGreeks:
    """Total the book's option exposure, and account for what could not be totalled."""
    graded = tuple(
        OptionPosition(
            contract=p.contract,
            contracts=p.contracts,
            mark=p.mark,
            greeks=p.greeks,
            underlying_price=p.underlying_price,
            status=classify(p, as_of),
            quote_age_days=p.quote_age_days,
        )
        for p in positions
    )

    # An expired contract is not part of a current exposure. It is reported, so it
    # does not vanish, but it is not summed into a figure describing today.
    live = tuple(p for p in graded if p.status is not OptionStatus.EXPIRED)
    excluded = tuple(
        {"symbol": p.contract.symbol, "reason": p.status.label}
        for p in graded
        if p.status is not OptionStatus.OK
    )

    totals: list[GreekTotal] = []
    for name, unit in _GREEKS:
        contributions = [
            p.scaled(name)
            for p in live
            if p.status in (OptionStatus.OK, OptionStatus.STALE)
        ]
        present = [c for c in contributions if c is not None]
        totals.append(
            GreekTotal(
                name=name,
                # No positions with this Greek means no total — not zero. Zero is a
                # claim that the book has no exposure, which is the opposite of
                # "we do not know".
                value=math.fsum(present) if present else None,
                covered=len(present),
                total=len(live),
                unit=unit,
            )
        )

    values = [p.market_value for p in live if p.market_value is not None]
    notionals = [p.delta_notional for p in live if p.delta_notional is not None]

    return PortfolioGreeks(
        totals=tuple(totals),
        positions=graded,
        market_value=math.fsum(values) if values else None,
        delta_notional=math.fsum(notionals) if notionals else None,
        underlyings=tuple(sorted({p.contract.underlying for p in graded})),
        excluded=excluded,
        findings=_findings(graded, live, totals, as_of),
        as_of=as_of,
    )


def _findings(
    graded: Sequence[OptionPosition],
    live: Sequence[OptionPosition],
    totals: Sequence[GreekTotal],
    as_of: date,
) -> tuple[dict[str, str], ...]:
    """Deterministic observations about the book. Codes and fixed sentences."""
    out: list[dict[str, str]] = []

    expired = [p for p in graded if p.status is OptionStatus.EXPIRED]
    if expired:
        out.append(
            {
                "code": "expired_contracts",
                "text": (
                    f"{len(expired)} contract(s) have expired and are excluded from "
                    "every total: "
                    + ", ".join(p.contract.symbol for p in expired[:5])
                    + ("…" if len(expired) > 5 else "")
                    + "."
                ),
            }
        )

    stale = [p for p in graded if p.status is OptionStatus.STALE]
    if stale:
        out.append(
            {
                "code": "stale_quotes",
                "text": (
                    f"{len(stale)} contract(s) were last quoted more than "
                    f"{STALE_AFTER_DAYS} days ago. Their figures are included and "
                    "marked, because an option's value moves every day it is alive."
                ),
            }
        )

    incomplete = [t for t in totals if not t.is_complete and t.total]
    if incomplete:
        out.append(
            {
                "code": "partial_coverage",
                "text": (
                    "Not every position has every Greek published: "
                    + ", ".join(f"{t.name} {t.covered}/{t.total}" for t in incomplete)
                    + ". Each total covers only the positions behind it — a missing "
                    "Greek contributes nothing rather than zero."
                ),
            }
        )

    shorts = [p for p in live if p.is_short]
    if shorts:
        out.append(
            {
                "code": "written_options",
                "text": (
                    f"{len(shorts)} position(s) are written rather than held. Their "
                    "delta and gamma are negative and their theta is positive, which "
                    "is what writing an option is for."
                ),
            }
        )

    soon = [
        p
        for p in live
        if 0 <= p.contract.days_to_expiry(as_of) <= 7
    ]
    if soon:
        out.append(
            {
                "code": "near_expiry",
                "text": (
                    f"{len(soon)} position(s) expire within a week. Gamma and theta "
                    "are largest and least stable there, so today's figures describe "
                    "a shorter future than usual."
                ),
            }
        )

    return tuple(out)


#: The disclosure every screen showing option risk must carry (§61).
#:
#: Phase 4's covariance model is linear in the weights: it multiplies a position's
#: NAV fraction by a covariance estimated from *underlying* returns. That is a
#: correct description of a share and an approximation of an option that holds
#: only for moves small enough that delta is constant — which is the regime gamma
#: exists to measure the failure of. The model has no term for convexity and no
#: term for volatility as a risk factor, so a book whose risk is mostly gamma or
#: vega is not described by its modeled volatility.
#:
#: Stated rather than corrected. Building a nonlinear risk model is a phase of its
#: own; presenting a linear one as though it covered options is a wrong number that
#: looks like a right one.
RISK_LIMITATION = (
    "The modeled volatility on the Risk screen treats every holding as linear in "
    "its underlying. That is exact for shares and an approximation for options — "
    "good for small moves, and wrong by exactly the amount gamma measures for "
    "large ones. It also carries no volatility factor, so vega risk is absent from "
    "it entirely. Read the Greeks here beside that number, not inside it."
)
