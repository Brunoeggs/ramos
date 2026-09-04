"""Systematic against idiosyncratic: how much of the risk is just the market.

The architecture specifies the model — *"systematic vs idiosyncratic split:
β²σ²ₘ vs residual variance, inputs: series ×2"* — which is a **single-factor
market model**, with the benchmark as the factor:

    rᵢ − r_f = αᵢ + βᵢ(r_m − r_f) + εᵢ

There is deliberately no Fama-French, no size or value factor, and no proprietary
factor set. Those need factor return series the data spine does not hold, and
inventing them from ETF proxies would produce a decomposition whose inputs nobody
could audit. One factor, named, with its identity stamped on the result.

Why the portfolio split is a regression, not a sum of the security splits
---------------------------------------------------------------------------
The obvious construction — take each security's β and residual variance, weight
them up, add — does **not** reconcile. It assumes residuals are mutually
uncorrelated, which is exactly the assumption a single-factor model makes and
reality does not honour: two semiconductor names have residual co-movement the
market factor never captured. The shortfall then shows up as a decomposition whose
parts do not total the whole, and the usual response is to normalize it away.

So the portfolio split is computed by regressing the **fixed-weight portfolio
return series** on the factor directly. Ordinary least squares decomposes variance
exactly:

    var(r_p) = β_p² var(r_m) + var(ε_p)

with no residual term and no assumption about how the securities' own residuals
relate, because the portfolio residual is measured rather than assembled. And
`var(r_p)` is `wᵀΣw` exactly — the same modeled variance `decomposition.py`
reports — so the split reconciles to the headline figure rather than to a second
opinion about it.

Per-security betas are still reported, because "which holdings bring the market
in" is a real question. They are presented as what they are: individual
regressions, not components of the portfolio number.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from ramos.analytics.stats import correlation, mean, variance
from ramos.analytics.types import Metric, MetricStatus, finite
from ramos.comparison.relative import beta as ols_beta
from ramos.risk.types import FamilyStatus, RiskState

#: Below this many paired sessions a regression slope is not reported. Matches
#: Phase 3's `MIN_DAYS_FOR_RELATIVE`, and for the same reason rather than by
#: inheritance: this *is* the same calculation — one OLS slope against one
#: benchmark — so it earns the same floor.
MIN_DAYS_FOR_FACTOR = 60

def _absent(key: str, note: str, *, unit: str = "fraction") -> Metric:
    return Metric(
        key=key, value=None, status=MetricStatus.UNAVAILABLE, note=note, unit=unit
    )


#: Below this annualized volatility a book has essentially no risk to attribute,
#: and splitting nothing into market and specific halves produces a confident
#: sentence about an economically meaningless quantity. Matches the spirit of
#: `decomposition.MIN_VOLATILITY`, at a threshold a reader would recognise as
#: "this book does not really move" rather than at floating-point noise.
MIN_VOLATILITY_FOR_SPLIT = 0.005


@dataclass(frozen=True, slots=True)
class SecurityFactor:
    """One holding's exposure to the factor, and what it does on its own."""

    ticker: str
    weight: float
    beta: float | None
    #: Share of this security's own variance the factor explains. Correlation
    #: squared — exact for a single predictor, and *only* for a single predictor.
    r_squared: float | None
    #: Annualized, from the factor.
    systematic_volatility: float | None
    #: Annualized, what is left.
    idiosyncratic_volatility: float | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "weight": self.weight,
            "beta": self.beta,
            "r_squared": self.r_squared,
            "systematic_volatility": self.systematic_volatility,
            "idiosyncratic_volatility": self.idiosyncratic_volatility,
        }


@dataclass(frozen=True, slots=True)
class FactorSplit:
    """The portfolio's modeled risk, split into market and everything else."""

    #: Every metric field is **always** a `Metric`, never `None`.
    #:
    #: This used to default to `None`, which serialized as a bare JSON `null` on
    #: every early-exit path — a consumer reading `factor["beta"]["value"]`
    #: crashed, and one reading `(factor["beta"] or {}).get("value") or 0.0`
    #: silently recorded "no systematic risk" for a book where none had been
    #: *computed*. `decomposition` always emits the full object via `_absent()`;
    #: this now matches, so a reader can rely on one shape.
    beta: Metric = field(default_factory=lambda: _absent("beta", "", unit="ratio"))
    #: Annualized variances. The split reconciles in variance, not in volatility —
    #: volatilities do not add, and presenting them as though they do is how a
    #: 60/40 split of variance becomes an 80/20 claim about volatility.
    total_variance: Metric = field(
        default_factory=lambda: _absent("total_variance", "")
    )
    systematic_variance: Metric = field(
        default_factory=lambda: _absent("systematic_variance", "")
    )
    idiosyncratic_variance: Metric = field(
        default_factory=lambda: _absent("idiosyncratic_variance", "")
    )
    #: The same quantities as volatilities, for reading rather than for adding.
    systematic_volatility: Metric = field(
        default_factory=lambda: _absent("systematic_volatility", "")
    )
    idiosyncratic_volatility: Metric = field(
        default_factory=lambda: _absent("idiosyncratic_volatility", "")
    )
    #: `systematic / total`. The headline: how much of this book is just the market.
    systematic_share: Metric = field(
        default_factory=lambda: _absent("systematic_share", "", unit="ratio")
    )
    r_squared: Metric = field(
        default_factory=lambda: _absent("r_squared", "", unit="ratio")
    )
    securities: tuple[SecurityFactor, ...] = ()
    benchmark: str | None = None
    #: `systematic + idiosyncratic - total`. Zero to floating-point precision.
    residual: float = 0.0
    reconciled: bool = False
    observations: int = 0
    status: FamilyStatus = FamilyStatus.UNAVAILABLE
    note: str = ""

    @property
    def available(self) -> bool:
        return self.status is FamilyStatus.AVAILABLE

    def as_dict(self) -> dict[str, Any]:
        from ramos.risk.decomposition import _metric_dict

        return {
            "beta": _metric_dict(self.beta),
            "total_variance": _metric_dict(self.total_variance),
            "systematic_variance": _metric_dict(self.systematic_variance),
            "idiosyncratic_variance": _metric_dict(self.idiosyncratic_variance),
            "systematic_volatility": _metric_dict(self.systematic_volatility),
            "idiosyncratic_volatility": _metric_dict(self.idiosyncratic_volatility),
            "systematic_share": _metric_dict(self.systematic_share),
            "r_squared": _metric_dict(self.r_squared),
            "securities": [s.as_dict() for s in self.securities],
            "benchmark": self.benchmark,
            "residual": self.residual,
            "reconciled": self.reconciled,
            "observations": self.observations,
            "status": self.status.value,
            "available": self.available,
            "note": self.note,
        }


def portfolio_series(state: RiskState) -> list[float]:
    """The fixed-weight return series this state's weights would have produced.

    `r_p(t) = Σ wᵢ rᵢ(t)`. Not a Phase 2 portfolio path — there is no compounding,
    no drift and no rebalancing here, deliberately. This is the series whose
    sample variance equals `wᵀΣw` identically, which is what lets the factor split
    reconcile to the modeled volatility rather than to something near it.
    """
    return [
        math.fsum(state.weights[i] * state.columns[state.tickers[i]][t]
                  for i in range(state.order))
        for t in range(state.observations)
    ]


def factor_split(
    state: RiskState,
    factor_returns: Sequence[float],
    *,
    benchmark_label: str | None = None,
    trading_days_per_year: int = 252,
    minimum_days: int = MIN_DAYS_FOR_FACTOR,
) -> FactorSplit:
    """Split the book's modeled variance into market-driven and security-specific.

    `factor_returns` must sit on the state's calendar; the length is checked here
    rather than assumed, because a length-only match across two calendars is how
    a regression ends up describing days that never lined up.
    """
    n = state.observations
    if len(factor_returns) != n:
        return FactorSplit(
            benchmark=benchmark_label,
            observations=n,
            status=FamilyStatus.UNAVAILABLE,
            note=(
                "The reference series and this portfolio are not on the same "
                "calendar, so the regression is withheld rather than run across "
                "mismatched dates."
            ),
        )
    if n < minimum_days:
        return FactorSplit(
            benchmark=benchmark_label,
            observations=n,
            status=FamilyStatus.INSUFFICIENT_HISTORY,
            note=(
                f"A market-model regression needs at least {minimum_days} shared "
                f"sessions; this window has {n}."
            ),
        )
    if state.order == 0:
        return FactorSplit(
            benchmark=benchmark_label,
            observations=n,
            status=FamilyStatus.NOT_APPLICABLE,
            note="There are no holdings to regress.",
        )

    factor = list(factor_returns)
    factor_variance = variance(factor)
    if not factor_variance:
        return FactorSplit(
            benchmark=benchmark_label,
            observations=n,
            status=FamilyStatus.NOT_APPLICABLE,
            note=(
                "The reference never moved over this window, so there is no market "
                "factor to attribute anything to."
            ),
        )

    # --- portfolio level, by regression. See the module note on why not by sum.
    port = portfolio_series(state)
    total_daily = variance(port)
    if total_daily is None:
        return FactorSplit(
            benchmark=benchmark_label,
            observations=n,
            status=FamilyStatus.UNAVAILABLE,
            note="The portfolio series has no variance to decompose.",
        )

    if math.sqrt(max(0.0, total_daily * trading_days_per_year)) < MIN_VOLATILITY_FOR_SPLIT:
        return FactorSplit(
            benchmark=benchmark_label,
            observations=n,
            status=FamilyStatus.NOT_APPLICABLE,
            note=(
                "These positions offset each other almost entirely, so the book "
                "has essentially no modeled risk over this window. Splitting that "
                "into market and holding-specific halves would put a confident "
                "sentence on an amount too small to act on."
            ),
        )

    slope = ols_beta(port, factor)
    if slope is None:
        return FactorSplit(
            benchmark=benchmark_label,
            observations=n,
            status=FamilyStatus.UNAVAILABLE,
            note="The regression slope could not be computed over this window.",
        )

    # Residual series measured, not inferred. `var(y) = b^2 var(x) + var(resid)`
    # holds exactly for the OLS slope, which is what makes the split reconcile.
    intercept = mean(port) - slope * mean(factor)
    residuals = [port[t] - intercept - slope * factor[t] for t in range(n)]
    idiosyncratic_daily = variance(residuals) or 0.0
    systematic_daily = slope * slope * factor_variance

    scale = trading_days_per_year
    total = total_daily * scale
    systematic = systematic_daily * scale
    idiosyncratic = idiosyncratic_daily * scale

    residual_gap = systematic + idiosyncratic - total
    reconciled = abs(residual_gap) <= 1e-12 * max(1.0, abs(total))

    share = (systematic / total) if total > 0.0 else None
    r2 = correlation(port, factor)
    r2 = (r2 * r2) if r2 is not None else None

    # --- per security, individually regressed
    securities: list[SecurityFactor] = []
    for i, ticker in enumerate(state.tickers):
        column = list(state.columns[ticker])
        own_beta = ols_beta(column, factor)
        own_r = correlation(column, factor)
        own_variance = variance(column)
        if own_beta is None or own_variance is None:
            securities.append(
                SecurityFactor(
                    ticker=ticker,
                    weight=state.weights[i],
                    beta=None,
                    r_squared=None,
                    systematic_volatility=None,
                    idiosyncratic_volatility=None,
                )
            )
            continue
        own_systematic = own_beta * own_beta * factor_variance * scale
        own_total = own_variance * scale
        own_idiosyncratic = max(0.0, own_total - own_systematic)
        securities.append(
            SecurityFactor(
                ticker=ticker,
                weight=finite(state.weights[i]) or 0.0,
                beta=finite(own_beta),
                r_squared=finite(own_r * own_r) if own_r is not None else None,
                systematic_volatility=finite(math.sqrt(max(0.0, own_systematic))),
                idiosyncratic_volatility=finite(math.sqrt(own_idiosyncratic)),
            )
        )
    securities.sort(key=lambda s: (-abs(s.weight), s.ticker))

    if share is not None and share >= 0.8:
        summary = (
            "Most of this book's modeled risk is the market itself, so "
            "diversifying further among similar holdings would change little."
        )
    elif share is not None and share <= 0.4:
        summary = (
            "Most of this book's modeled risk is specific to the holdings rather "
            "than to the market, so it is the individual positions that decide the "
            "outcome."
        )
    else:
        summary = ""

    return FactorSplit(
        beta=Metric.of("beta", slope, unit="ratio"),
        total_variance=Metric.of("total_variance", total),
        systematic_variance=Metric.of("systematic_variance", systematic),
        idiosyncratic_variance=Metric.of("idiosyncratic_variance", idiosyncratic),
        systematic_volatility=Metric.of(
            "systematic_volatility", math.sqrt(max(0.0, systematic))
        ),
        idiosyncratic_volatility=Metric.of(
            "idiosyncratic_volatility", math.sqrt(max(0.0, idiosyncratic))
        ),
        systematic_share=Metric.of("systematic_share", share, unit="ratio"),
        r_squared=Metric.of("r_squared", r2, unit="ratio"),
        securities=tuple(securities),
        benchmark=benchmark_label,
        residual=finite(residual_gap) or 0.0,
        reconciled=reconciled,
        observations=n,
        status=FamilyStatus.AVAILABLE if reconciled else FamilyStatus.UNAVAILABLE,
        note=(
            f"A single-factor market model against {benchmark_label or 'the reference'}. "
            "The two parts are variances and they add to the book's modeled "
            f"variance exactly. {summary} Only one factor is modeled: what is left "
            "is everything the market did not explain, which includes real shared "
            "exposures — a sector, a theme — that a one-factor model has no way to "
            "name."
        ),
    )
