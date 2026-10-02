"""Provided against optimized, over one window, through one set of definitions.

The Strategies report answers a single question -- *what would this instead have
done?* -- and the only way to answer it honestly is for both sides to be measured
by the same code over the same sample. So every row here is produced by a
function that takes a weight vector and returns a summary, called twice.

**No metric is implemented in this module.** CAGR, drawdown, Sharpe, Sortino and
the calendar-year buckets are the Phase 2 ones; the volatility is Phase 4's
`modeled_variance`; the wealth path is `analytics.series.wealth_index`; and the
return series for an arbitrary weight vector is `build_portfolio_series`, the
same function that built the portfolio's own. What this adds is the *pairing*.

Two things about that pairing are load-bearing.

**The provided side is reconstructed rather than quoted.** It would be cheaper to
read the portfolio's own series off the context. It would also be wrong: that
series was built by Phase 2 through its own path, and the optimized side cannot
be. Running both through `build_portfolio_series` over `RiskState.days` and
`RiskState.columns` means any difference between the two columns of the table is
a difference in the weights and nothing else. Measured against the real books,
the reconstruction reproduces Phase 2's own series exactly, so this costs no
fidelity -- it buys the guarantee.

**Ex-ante and ex-post are different rows on purpose.** `Expected Return` and
`Sharpe Ratio (ex-ante)` are functions of mu and Sigma -- the optimiser's own
inputs, and the only figures on the table the optimiser actually maximised.
Everything else is what the weights would have done. They are not alternative
estimates of one quantity and must never be collapsed: a reader comparing an
optimised Sharpe against a realized one is comparing a target with an outcome,
which is the whole point of showing both.

And the caveat that governs the lot: **the optimized weights were chosen by
looking at this window.** Its historical performance is therefore not evidence
that the method works. It is arithmetic about a portfolio selected with the
answers in hand.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from ramos.analytics.engine import Diagnostic
from ramos.analytics.metrics import (
    PeriodReturn,
    calendar_years,
    drawdown_metrics,
    return_metrics,
    risk_adjusted_metrics,
)
from ramos.analytics.series import build_portfolio_series, wealth_index
from ramos.analytics.types import Metric, MetricStatus, PortfolioSeries
from ramos.optimize.context import PRESENTATION_BALANCE, SEVERITY_WARNING
from ramos.portfolio.types import RebalancePolicy
from ramos.risk.decomposition import modeled_variance
from ramos.risk.types import RiskMatrix, RiskState

#: The sentence under the table. Written once so the table and any future
#: consumer of this object cannot describe the same numbers differently.
IN_SAMPLE_NOTE = (
    "Both columns are what these weights would have returned over the analysis "
    "window shown. The optimized weights were chosen by reading that same "
    "window, so its performance is not evidence the method works -- it is "
    "arithmetic about a portfolio selected with the answers already in hand. "
    "Expected Return and Sharpe Ratio (ex-ante) are the optimiser's own inputs, "
    "annualized from this window's arithmetic mean; every other row is realized."
)


def _absent(key: str, note: str, *, unit: str = "fraction") -> Metric:
    return Metric.absent(key, MetricStatus.UNAVAILABLE, note, unit=unit)


@dataclass(frozen=True, slots=True)
class YearReading:
    """One calendar year, and whether the window actually covers it."""

    label: str = ""
    value: float | None = None
    complete: bool = True

    @property
    def available(self) -> bool:
        return self.value is not None


@dataclass(frozen=True, slots=True)
class PortfolioPerformanceSummary:
    """One column of the Performance Summary.

    Every field is a `Metric`, so an absence carries its own reason rather than
    arriving as a zero or a dash the caller has to interpret.
    """

    label: str
    weights: tuple[float, ...] = ()
    cash_weight: float = 0.0

    start_balance: float = PRESENTATION_BALANCE
    end_balance: Metric = field(
        default_factory=lambda: _absent("end_balance", "No series.", unit="currency")
    )
    cagr: Metric = field(default_factory=lambda: _absent("cagr", "No series."))
    expected_return: Metric = field(
        default_factory=lambda: _absent("expected_return", "No expected returns.")
    )
    volatility: Metric = field(default_factory=lambda: _absent("volatility", "No matrix."))
    best_year: YearReading = field(default_factory=YearReading)
    worst_year: YearReading = field(default_factory=YearReading)
    maximum_drawdown: Metric = field(
        default_factory=lambda: _absent("max_drawdown", "No series.")
    )
    sharpe_ex_ante: Metric = field(
        default_factory=lambda: _absent("sharpe_ex_ante", "No expected returns.")
    )
    sharpe_ex_post: Metric = field(
        default_factory=lambda: _absent("sharpe_ex_post", "No series.")
    )
    sortino: Metric = field(default_factory=lambda: _absent("sortino", "No series."))

    #: The realized path, kept so Part 5's growth chart reads this object rather
    #: than rebuilding the series a second time.
    series: PortfolioSeries | None = None
    wealth: tuple[float, ...] = ()
    years: tuple[PeriodReturn, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        def m(metric: Metric) -> dict[str, Any]:
            return {
                "value": metric.value,
                "status": metric.status.value,
                "note": metric.note,
                "unit": metric.unit,
            }

        return {
            "label": self.label,
            "cash_weight": self.cash_weight,
            "start_balance": self.start_balance,
            "end_balance": m(self.end_balance),
            "cagr": m(self.cagr),
            "expected_return": m(self.expected_return),
            "volatility": m(self.volatility),
            "best_year": {
                "label": self.best_year.label,
                "value": self.best_year.value,
                "complete": self.best_year.complete,
            },
            "worst_year": {
                "label": self.worst_year.label,
                "value": self.worst_year.value,
                "complete": self.worst_year.complete,
            },
            "maximum_drawdown": m(self.maximum_drawdown),
            "sharpe_ex_ante": m(self.sharpe_ex_ante),
            "sharpe_ex_post": m(self.sharpe_ex_post),
            "sortino": m(self.sortino),
        }


#: The trailing windows this report offers, reusing `comparison.timeframes`
#: rather than inventing a parallel set. `MAX` is the whole analysis window and
#: is the only one that also carries an annualized figure.
TRAILING_KEYS: tuple[str, ...] = ("3m", "6m", "ytd", "1y", "3y", "5y", "max")


@dataclass(frozen=True, slots=True)
class TrailingReturn:
    """One trailing window, as a CUMULATIVE return.

    **Cumulative, and the label says so.** Annualizing a slice would be a second
    return engine -- the one thing Phase 2's central rule forbids, and the same
    refusal `pipeline.stats._trailing` already records when it reports coverage
    instead of inventing a three-year number. `compound` over the canonical
    series is a measurement of what happened; dividing it by a year count is an
    opinion about how to spread it.

    The full window is the exception and carries BOTH: its annualized figure is
    `summary.cagr`, which Phase 2 published for exactly that window, so quoting
    it introduces nothing.

    `covered` is False when the stored history does not reach back far enough.
    The row is still offered, with the reason -- a reader who cannot find 5Y
    cannot otherwise tell whether the product lacks it or their model does.
    """

    key: str
    label: str
    covered: bool = False
    cumulative: Metric = field(
        default_factory=lambda: _absent("trailing", "Not covered.")
    )
    #: Only the full window. `None` everywhere else, because no annualized
    #: figure exists for a slice without inventing one.
    annualized: Metric | None = None
    sessions: int = 0
    why: str = ""


@dataclass(frozen=True, slots=True)
class OptimizationComparison:
    """The Performance Summary: two columns, one window, one context.

    `context_hash` is carried so a consumer can prove the proposal beside it was
    computed in the same frozen analysis. Part 5 extends this object with the
    growth path and the annual bars rather than assembling a second one.
    """

    provided: PortfolioPerformanceSummary
    optimized: PortfolioPerformanceSummary | None = None
    objective_label: str = ""
    analysis_start: date | None = None
    analysis_end: date | None = None
    observations: int = 0
    context_hash: str = ""
    note: str = IN_SAMPLE_NOTE
    warnings: tuple[Diagnostic, ...] = ()
    #: One entry per column, in `columns` order. Empty when there is no series.
    trailing: tuple[tuple[TrailingReturn, ...], ...] = ()
    #: Whether an inflation-adjusted growth view can be offered, and why not.
    #: **Never a silent fallback to nominal**: a growth path labelled
    #: "inflation adjusted" that is in fact nominal is not a missing feature,
    #: it is a false claim that prices did not move.
    inflation_available: bool = False
    inflation_note: str = ""

    @property
    def columns(self) -> tuple[PortfolioPerformanceSummary, ...]:
        if self.optimized is None:
            return (self.provided,)
        return (self.provided, self.optimized)

    def as_dict(self) -> dict[str, Any]:
        return {
            "objective_label": self.objective_label,
            "analysis_start": (
                self.analysis_start.isoformat() if self.analysis_start else None
            ),
            "analysis_end": self.analysis_end.isoformat() if self.analysis_end else None,
            "observations": self.observations,
            "context_hash": self.context_hash,
            "note": self.note,
            "columns": [c.as_dict() for c in self.columns],
            "warnings": [w.as_dict() for w in self.warnings],
        }


def _best_worst(years: Sequence[PeriodReturn]) -> tuple[YearReading, YearReading]:
    """The best and worst calendar years, partial ones included and marked.

    A partial year is **kept**. Dropping it would silently change which years
    the table describes, and a reader comparing two columns would have no way to
    tell that the first year of one had been discarded. `complete` travels with
    the number so the screen can say so instead.
    """
    if not years:
        return YearReading(), YearReading()
    best = max(years, key=lambda p: p.ret)
    worst = min(years, key=lambda p: p.ret)
    return (
        YearReading(best.label, best.ret, best.complete),
        YearReading(worst.label, worst.ret, worst.complete),
    )


def summarize(
    label: str,
    weights: Sequence[float],
    *,
    state: RiskState,
    covariance: RiskMatrix | None,
    expected_vector: Sequence[float] | None,
    daily_risk_free: Sequence[float] | None,
    mean_annual_risk_free: float | None,
    policy: RebalancePolicy,
    threshold_bps: int | None = None,
    start_balance: float = PRESENTATION_BALANCE,
) -> PortfolioPerformanceSummary:
    """One column. Everything in it is a function of `weights` and the state.

    The same call produces the provided column and the optimized one, which is
    what makes the two comparable: there is no second code path for either to
    take.
    """
    tickers = tuple(state.tickers)
    cash = 1.0 - math.fsum(weights)
    periods = int(state.conventions.trading_days_per_year)

    # ---------------------------------------------------------------- ex ante
    expected_return = _absent(
        "expected_return",
        "No expected-return estimate was available for this window.",
    )
    if expected_vector is not None and len(expected_vector) == len(weights):
        expected_return = Metric.of(
            "expected_return",
            math.fsum(w * m for w, m in zip(weights, expected_vector)),
        )

    volatility = _absent(
        "volatility", "The covariance matrix for this window is not usable."
    )
    if covariance is not None:
        variance = modeled_variance(weights, covariance, annualized=True)
        if variance is not None and variance >= 0.0:
            volatility = Metric.of("volatility", math.sqrt(variance))

    sharpe_ex_ante = _absent(
        "sharpe_ex_ante",
        "An ex-ante Sharpe needs an expected return, a volatility and a "
        "risk-free rate; at least one is unavailable for this window.",
    )
    if (
        expected_return.value is not None
        and volatility.value is not None
        and volatility.value > 0.0
        and mean_annual_risk_free is not None
    ):
        sharpe_ex_ante = Metric.of(
            "sharpe_ex_ante",
            (expected_return.value - mean_annual_risk_free) / volatility.value,
            unit="ratio",
        )

    # ---------------------------------------------------------------- ex post
    if not state.days or not tickers:
        return PortfolioPerformanceSummary(
            label=label,
            weights=tuple(weights),
            cash_weight=cash,
            start_balance=start_balance,
            expected_return=expected_return,
            volatility=volatility,
            sharpe_ex_ante=sharpe_ex_ante,
        )

    series = build_portfolio_series(
        days=list(state.days),
        asset_returns={t: list(state.columns.get(t, ())) for t in tickers},
        target_weights={t: w for t, w in zip(tickers, weights)},
        policy=policy,
        threshold_bps=threshold_bps,
    )
    returns = return_metrics(series, trading_days_per_year=periods)
    drawdown = drawdown_metrics(series)
    adjusted = risk_adjusted_metrics(
        series,
        daily_risk_free=daily_risk_free,
        mean_annual_risk_free=mean_annual_risk_free,
        annualized_return=returns.annualized,
        max_drawdown=drawdown.max_drawdown,
        trading_days_per_year=periods,
    )

    path = wealth_index(series.returns, start=start_balance)
    end = (
        Metric.of("end_balance", path[-1], unit="currency")
        if path
        else _absent("end_balance", "No sessions in this window.", unit="currency")
    )
    years = tuple(calendar_years(series))
    best, worst = _best_worst(years)

    return PortfolioPerformanceSummary(
        label=label,
        weights=tuple(weights),
        cash_weight=cash,
        start_balance=start_balance,
        end_balance=end,
        cagr=returns.annualized,
        expected_return=expected_return,
        volatility=volatility,
        best_year=best,
        worst_year=worst,
        maximum_drawdown=drawdown.max_drawdown,
        sharpe_ex_ante=sharpe_ex_ante,
        sharpe_ex_post=adjusted.sharpe,
        sortino=adjusted.sortino,
        series=series,
        wealth=tuple(path),
        years=years,
    )


def trailing_for(summary: PortfolioPerformanceSummary) -> tuple[TrailingReturn, ...]:
    """Every offered window, measured on the canonical series.

    **Nothing is computed here that `analytics` does not already own.** The
    window start is `comparison.timeframes`, which the Analytics and Benchmarks
    screens already use, so this report cannot offer a period those two do not
    recognise. The figure is `analytics.stats.compound` over the slice -- the
    same product form Phase 2 compounds with, exact when a return is exactly
    -100%.

    A window the history does not reach is OFFERED AND MARKED, never silently
    dropped and never reported as zero. Zero is a real trailing return.
    """
    from ramos.analytics.stats import compound
    from ramos.comparison import timeframes

    series = summary.series
    if series is None or not series.days:
        return ()

    days = series.days
    returns = series.returns
    anchor, earliest = days[-1], days[0]
    offered = {o.key: o for o in timeframes.offers(anchor=anchor, earliest=earliest)}

    out: list[TrailingReturn] = []
    for key in TRAILING_KEYS:
        offer = offered.get(key)
        if offer is None:
            continue
        label = offer.label
        if not offer.available:
            out.append(
                TrailingReturn(
                    key=key,
                    label=label,
                    covered=False,
                    cumulative=_absent("trailing", offer.why or "Not covered."),
                    why=offer.why,
                )
            )
            continue

        start = offer.requested_start
        picked = [r for d, r in zip(days, returns) if start is None or d >= start]
        if not picked:
            out.append(
                TrailingReturn(
                    key=key,
                    label=label,
                    covered=False,
                    cumulative=_absent(
                        "trailing", "No sessions fall inside this window."
                    ),
                    why="No sessions fall inside this window.",
                )
            )
            continue

        out.append(
            TrailingReturn(
                key=key,
                label=label,
                covered=True,
                cumulative=Metric.of(
                    "trailing",
                    compound(picked),
                    unit="fraction",
                    note=(
                        "Compounded return over the window, at the weights in "
                        "this column. Cumulative, not annualized."
                    ),
                ),
                # **ONLY the full window carries an annualized figure**, and it
                # is Phase 2's own for exactly that window rather than this
                # slice re-annualized. See `TrailingReturn`.
                annualized=summary.cagr if key == "max" else None,
                sessions=len(picked),
            )
        )
    return tuple(out)


def compare(
    *,
    state: RiskState,
    provided_weights: Sequence[float],
    optimized_weights: Sequence[float] | None,
    objective_label: str,
    expected_vector: Sequence[float] | None,
    daily_risk_free: Sequence[float] | None,
    mean_annual_risk_free: float | None,
    policy: RebalancePolicy,
    threshold_bps: int | None = None,
    context_hash: str = "",
    start_balance: float = PRESENTATION_BALANCE,
    warnings: Sequence[Diagnostic] = (),
    provided_label: str = "Provided Portfolio",
    inflation_available: bool = False,
    inflation_note: str = "",
) -> OptimizationComparison:
    """Both columns, from one state, through one function.

    `optimized_weights` is `None` when the optimisation refused, and the
    comparison then carries the provided column alone -- which is honest, and is
    what stops a refusal being rendered beside the previous run's answer.
    """
    shared: Mapping[str, Any] = {
        "state": state,
        "covariance": state.covariance,
        "expected_vector": expected_vector,
        "daily_risk_free": daily_risk_free,
        "mean_annual_risk_free": mean_annual_risk_free,
        "policy": policy,
        "threshold_bps": threshold_bps,
        "start_balance": start_balance,
    }
    provided = summarize(provided_label, provided_weights, **shared)
    optimized = (
        summarize(objective_label, optimized_weights, **shared)
        if optimized_weights is not None
        else None
    )

    carried = list(warnings)
    if optimized is not None:
        carried.append(
            Diagnostic(
                code="in_sample_comparison",
                severity=SEVERITY_WARNING,
                message=IN_SAMPLE_NOTE,
            )
        )

    columns = [provided] + ([optimized] if optimized is not None else [])
    return OptimizationComparison(
        provided=provided,
        optimized=optimized,
        trailing=tuple(trailing_for(c) for c in columns),
        # **Refused, with the reason, rather than quietly nominal.** There is no
        # consumer-price index anywhere in this system -- the only figure of
        # that name is the rate somebody types into a Phase 7 goal projection,
        # which is an assumption about their own plan. The caller overrides this
        # if a real series ever exists.
        inflation_available=inflation_available,
        inflation_note=inflation_note,
        objective_label=objective_label,
        analysis_start=state.days[0] if state.days else None,
        analysis_end=state.days[-1] if state.days else None,
        observations=len(state.days),
        context_hash=context_hash,
        warnings=tuple(carried),
    )
