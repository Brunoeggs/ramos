"""ETF look-through: what a portfolio really owns, and what it cannot see.

The architecture's finding 04 is the whole design brief for this module:

    /api/etfs/SPY/info reports holdings_count: 503; the holdings endpoint returns
    250 rows, and the OpenAPI spec exposes no pagination parameter. Look-through
    weights will not sum to 1.0. A visible residual bucket is mandatory — a
    look-through chart that quietly sums to 84% is worse than no chart.

Measured against the live vendor while building this: SPY discloses 250 of 503
holdings, totalling **91.24%** of the fund. The missing 8.76% is not small, it is
not roundable, and it is not renormalizable. Every function here carries it.

**The residual is a position, not an error.** The temptation is to scale the 250
disclosed weights up by 1/0.9124 so they total one and the chart looks clean. That
would silently inflate every disclosed holding by 9.6% and state, falsely, that the
fund's undisclosed tail resembles its disclosed head. It does not: the tail is by
construction the *smallest* 253 positions. So the disclosed weights are used as
they come, and the shortfall is carried as an explicit bucket that appears in every
total, every table and every chart.

What this module does not claim
---------------------------------------------------------------------------
**Look-through is current-composition only.** The vendor's holdings endpoint takes
no as-of parameter and returns one snapshot, so there is no honest way to know what
SPY held in 2011. Applying today's constituents to a decade of history would
produce a confidently wrong sector attribution, and §16 of the brief forbids it
directly. The as-of date is stamped on every result and the screen shows it.

**Look-through does not feed the covariance matrix.** Exposure and risk
decomposition are separate questions. Building a constituent-level covariance would
need point-in-time holdings *and* constituent histories, and it has neither, so
Phase 4 looks through for composition while the risk matrix keeps using ETF-level
return series. That is a real limitation and is documented rather than papered over.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from ramos.analytics.types import finite

#: How deep to expand. One level in v1: a constituent that is itself a fund is
#: left opaque and counted as its own exposure rather than expanded further.
#: Recursion is guarded regardless (see `expand`), because a fund holding a fund
#: holding the first is a cycle and an unguarded walk is an infinite loop.
MAX_DEPTH = 1

#: Below this, a residual is arithmetic rather than a fact worth a sentence.
MATERIAL_RESIDUAL = 0.005

#: Holdings data older than this is reported as stale. A fund's composition drifts
#: slowly, so this is generous; the point is that a snapshot from last year should
#: not be presented as current without saying so.
STALE_AFTER_DAYS = 45


@dataclass(frozen=True, slots=True)
class Constituent:
    """One security inside a fund, as the vendor disclosed it."""

    ticker: str
    #: Fraction of the fund, not a percentage. The vendor sends percent; the
    #: conversion happens at the ingest boundary so nothing downstream has to
    #: remember which units it is holding.
    weight: float
    name: str = ""
    sector_raw: str = ""
    #: `stock`, `etf`, … as the vendor reports it. An `etf` constituent is what
    #: makes nesting possible and is why `expand` carries a visited set.
    kind: str = "stock"

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "weight": self.weight,
            "name": self.name,
            "sector_raw": self.sector_raw,
            "kind": self.kind,
        }


@dataclass(frozen=True, slots=True)
class FundHoldings:
    """One fund's disclosed composition, with the part it did not disclose.

    `disclosed_weight + residual_weight == 1` by construction. The residual is
    computed at ingest from what the vendor actually sent rather than assumed from
    the row count, because a fund whose rows total 99.8% has a different residual
    from one truncated at 250 rows totalling 91.2%, and only one of those is about
    truncation.
    """

    ticker: str
    as_of: date | None = None
    constituents: tuple[Constituent, ...] = ()
    disclosed_weight: float = 0.0
    residual_weight: float = 0.0
    #: What the fund says it holds in total, against how many rows came back.
    reported_count: int | None = None
    disclosed_count: int = 0
    available: bool = False
    note: str = ""

    @property
    def truncated(self) -> bool:
        """Whether rows are missing, as opposed to weights merely not totalling."""
        return bool(
            self.reported_count is not None
            and self.disclosed_count < self.reported_count
        )

    def stale_on(self, today: date) -> bool:
        if self.as_of is None:
            return True
        return (today - self.as_of).days > STALE_AFTER_DAYS

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "constituents": [c.as_dict() for c in self.constituents],
            "disclosed_weight": self.disclosed_weight,
            "residual_weight": self.residual_weight,
            "reported_count": self.reported_count,
            "disclosed_count": self.disclosed_count,
            "truncated": self.truncated,
            "available": self.available,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class Exposure:
    """One security's effective weight once funds are seen through."""

    ticker: str
    #: Held directly in the portfolio.
    direct: float = 0.0
    #: Reached through one or more funds.
    indirect: float = 0.0
    #: Which funds contributed the indirect part, and how much each did.
    via: tuple[tuple[str, float], ...] = ()
    name: str = ""
    sector: str = ""

    @property
    def effective(self) -> float:
        return self.direct + self.indirect

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "direct": self.direct,
            "indirect": self.indirect,
            "effective": self.effective,
            "via": [{"fund": f, "weight": w} for f, w in self.via],
            "name": self.name,
            "sector": self.sector,
        }


@dataclass(frozen=True, slots=True)
class LookThrough:
    """A portfolio's effective composition, and everything it could not resolve."""

    exposures: tuple[Exposure, ...] = ()
    #: Fund weight that could not be seen inside, keyed by fund. This is the
    #: residual bucket the architecture calls mandatory.
    residuals: tuple[tuple[str, float], ...] = ()
    #: Their total, as a fraction of the portfolio.
    residual_weight: float = 0.0
    #: Funds held but not resolvable at all — no stored holdings.
    opaque: tuple[str, ...] = ()
    #: Funds whose stored composition is older than `STALE_AFTER_DAYS`.
    stale: tuple[str, ...] = ()
    #: Funds that were expanded, with their as-of dates.
    sources: tuple[tuple[str, str], ...] = ()
    #: `Σ effective + residual + opaque` against the portfolio's own gross weight.
    #: Zero to floating-point precision, and shown as the proof nothing was lost.
    reconciliation: float = 0.0
    reconciled: bool = False
    #: Names whose effective weight materially exceeds their direct weight.
    #: The finding: a book that looks diversified holds more of one name than it
    #: thinks, because a fund holds it too.
    amplified: tuple[Exposure, ...] = ()
    available: bool = False
    note: str = ""
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def as_dict(self) -> dict[str, Any]:
        return {
            "exposures": [e.as_dict() for e in self.exposures],
            "residuals": [{"fund": f, "weight": w} for f, w in self.residuals],
            "residual_weight": self.residual_weight,
            "opaque": list(self.opaque),
            "stale": list(self.stale),
            "sources": [{"fund": f, "as_of": d} for f, d in self.sources],
            "reconciliation": self.reconciliation,
            "reconciled": self.reconciled,
            "amplified": [e.as_dict() for e in self.amplified],
            "available": self.available,
            "note": self.note,
            "warnings": list(self.warnings),
        }


def expand(
    weights: Mapping[str, float],
    funds: Mapping[str, FundHoldings],
    *,
    sectors: Mapping[str, str] | None = None,
    names: Mapping[str, str] | None = None,
    today: date | None = None,
    max_depth: int = MAX_DEPTH,
    fund_tickers: Iterable[str] | None = None,
) -> LookThrough:
    """See through the funds in `weights` to what they hold.

    `weights` are the portfolio's signed NAV fractions. `funds` maps a ticker to
    its stored composition; a ticker absent from it keeps its own weight, which is
    the honest answer when nothing is known about the inside.

    `fund_tickers` is what the security master says is a fund, and it is not
    optional in practice. Without it, a fund nobody has fetched and an ordinary
    equity are indistinguishable here — both are simply missing from `funds` — so
    an unfetched ETF renders as a fully-transparent stock with no warning at all.
    That is the difference between "this is a share of one company" and "this is
    five hundred companies and we cannot see any of them".

    **Signs propagate.** A short in an ETF is a short in everything it holds, so a
    constituent's contribution is `fund_weight × constituent_weight` with the
    fund's sign intact. Taking absolute values would report a short index position
    as ownership of five hundred companies.
    """
    today = today or date.today()
    sectors = sectors or {}
    names = names or {}
    known_funds = {t.upper() for t in (fund_tickers or ())} | {
        t.upper() for t in funds
    }

    direct: dict[str, float] = {}
    indirect: dict[str, float] = {}
    via: dict[str, list[tuple[str, float]]] = {}
    residuals: list[tuple[str, float]] = []
    opaque: list[str] = []
    stale: list[str] = []
    sources: list[tuple[str, str]] = []
    warnings: list[str] = []

    # A fund is expanded at most once per portfolio, and a fund that appears
    # inside itself — directly or through another fund — is not expanded a second
    # time. Without this, a fund-of-funds that circles back is an infinite loop,
    # and a fund reached by two paths is counted twice.
    expanded: set[str] = set()

    def resolve(ticker: str, weight: float, depth: int, path: tuple[str, ...]) -> None:
        holdings = funds.get(ticker)

        if holdings is None or not holdings.available:
            # Not a fund, or a fund nothing is known about. Either way it is held
            # as itself — but those two facts are opposite and must not read the
            # same. A fund the security master knows about is marked opaque
            # whether it was fetched and came back empty, or was never fetched at
            # all; only a genuine non-fund passes through silently.
            direct[ticker] = direct.get(ticker, 0.0) + weight
            if ticker.upper() in known_funds:
                opaque.append(ticker)
            return

        if depth >= max_depth or ticker in path:
            # Depth reached, or a cycle. The whole position becomes residual
            # rather than being dropped or expanded again.
            residuals.append((ticker, weight))
            if ticker in path:
                warnings.append(
                    f"{ticker} appears inside itself through "
                    f"{' → '.join(path)}, so it is left unexpanded rather than "
                    "followed round."
                )
            return

        if ticker in expanded:
            residuals.append((ticker, weight))
            return
        expanded.add(ticker)

        if holdings.as_of is not None:
            sources.append((ticker, holdings.as_of.isoformat()))
        if holdings.stale_on(today):
            stale.append(ticker)

        for constituent in holdings.constituents:
            contribution = weight * constituent.weight
            if constituent.kind == "etf" and depth + 1 < max_depth:
                resolve(constituent.ticker, contribution, depth + 1, path + (ticker,))
            else:
                indirect[constituent.ticker] = (
                    indirect.get(constituent.ticker, 0.0) + contribution
                )
                via.setdefault(constituent.ticker, []).append((ticker, contribution))

        # The part the fund did not disclose. Never renormalized away.
        if holdings.residual_weight > 0.0:
            residuals.append((ticker, weight * holdings.residual_weight))

    for ticker, weight in sorted(weights.items()):
        resolve(ticker, weight, 0, ())

    every = sorted(set(direct) | set(indirect))
    exposures = [
        Exposure(
            ticker=ticker,
            direct=finite(direct.get(ticker, 0.0)) or 0.0,
            indirect=finite(indirect.get(ticker, 0.0)) or 0.0,
            via=tuple(sorted(via.get(ticker, []), key=lambda p: (-abs(p[1]), p[0]))),
            name=names.get(ticker, ""),
            sector=sectors.get(ticker, ""),
        )
        for ticker in every
    ]
    exposures.sort(key=lambda e: (-abs(e.effective), e.ticker))

    residual_total = math.fsum(w for _, w in residuals)

    # The proof nothing was lost: every weight that went in comes out either as an
    # effective exposure or as a named residual.
    incoming = math.fsum(weights.values())
    outgoing = math.fsum(e.effective for e in exposures) + residual_total
    gap = outgoing - incoming
    reconciled = abs(gap) <= 1e-9 * max(1.0, abs(incoming))

    # The finding worth surfacing: names the portfolio holds more of than it
    # realises, because a fund holds them too.
    amplified = tuple(
        e
        for e in exposures
        if e.indirect != 0.0
        and e.direct != 0.0
        and abs(e.effective) > abs(e.direct) * 1.05
    )

    if not reconciled:
        warnings.append(
            "These effective exposures do not add up to the portfolio they came "
            f"from — they are out by {abs(gap) * 100:.4f} percentage points. The "
            "table below should not be relied on until that is resolved."
        )
    if residual_total > MATERIAL_RESIDUAL:
        warnings.append(
            f"{residual_total * 100:.2f}% of this portfolio sits inside funds "
            "whose full composition is not published. It is carried as a residual "
            "rather than spread across the holdings that are known, because the "
            "undisclosed part of a fund is its smallest positions and does not "
            "resemble the rest."
        )
    if stale:
        warnings.append(
            f"Composition for {', '.join(sorted(set(stale)))} is older than "
            f"{STALE_AFTER_DAYS} days and may no longer be current."
        )
    if opaque:
        warnings.append(
            f"{', '.join(sorted(set(opaque)))} could not be looked through at all, "
            "so {} counted at fund level.".format(
                "it is" if len(set(opaque)) == 1 else "they are"
            )
        )

    return LookThrough(
        exposures=tuple(exposures),
        residuals=tuple(sorted(residuals, key=lambda p: (-abs(p[1]), p[0]))),
        residual_weight=finite(residual_total) or 0.0,
        opaque=tuple(sorted(set(opaque))),
        stale=tuple(sorted(set(stale))),
        sources=tuple(sorted(set(sources))),
        reconciliation=finite(gap) or 0.0,
        reconciled=reconciled,
        amplified=amplified,
        # Gated on the reconciliation, matching `decompose` and `factor_split`.
        # Reporting an exposure table that does not add up to the book it came
        # from is reporting a composition for a portfolio nobody holds.
        available=reconciled,
        note=(
            "Effective exposure is what this portfolio owns once its funds are "
            "seen through, at each fund's most recent published composition. "
            "Composition is current rather than historical — the data source "
            "publishes one snapshot and no history — so this describes the book as "
            "it stands today and is not applied to the return history above."
        ),
        warnings=tuple(warnings),
    )


def concentration_shift(
    look: LookThrough, weights: Mapping[str, float], *, top: int = 5
) -> dict[str, Any]:
    """How much of the book's apparent diversification survives look-through.

    The architecture's example: a portfolio holding AAPL directly *and* SPY owns
    more AAPL than its holdings table says. This quantifies that — the top-N
    concentration before and after — which is the number that makes the case for
    look-through existing at all.
    """
    gross = math.fsum(abs(w) for w in weights.values()) or 1.0
    direct_ranked = sorted((abs(w) for w in weights.values()), reverse=True)
    direct_top = math.fsum(direct_ranked[:top]) / gross

    effective_gross = math.fsum(abs(e.effective) for e in look.exposures) + abs(
        look.residual_weight
    )
    effective_ranked = sorted(
        (abs(e.effective) for e in look.exposures), reverse=True
    )
    effective_top = (
        math.fsum(effective_ranked[:top]) / effective_gross
        if effective_gross
        else None
    )

    return {
        "top": top,
        "direct": finite(direct_top),
        "effective": finite(effective_top),
        "shift": finite(effective_top - direct_top)
        if effective_top is not None
        else None,
        "names_direct": len(weights),
        "names_effective": len(look.exposures),
    }
