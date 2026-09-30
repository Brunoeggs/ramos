"""The analytics service: one portfolio version in, one stamped result out.

Pure. It takes a resolved portfolio, the per-security return series, and a
risk-free curve, and it returns every Phase 2 figure together with the
conventions that produced them. It performs no I/O — `pipeline.analytics` does
the fetching and hands the pieces over.

The shape is deliberate and it is the architecture's::

    portfolio version -> weights -> ONE canonical return series -> metric families

Each family is called exactly once, on the same series object. No family fetches
anything, and no family rebuilds history. That is what makes the volatility on
the screen consistent with the drawdown beside it.

Failure is specific
---------------------------------------------------------------------------
One holding without usable history does not produce a plausible-looking result
computed over the other holdings. It produces a named failure, because dropping
a 30% position and reporting the remainder as "the portfolio" is precisely the
silent corruption the data spine was built to prevent.

What survives such a failure is everything that does not depend on history:
exposure and concentration are functions of the weight vector alone, so they are
still computed and still shown. The families that need a series are blocked with
a status and a sentence naming the holding responsible.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from ramos.analytics.metrics import (
    ConcentrationMetrics,
    ContributionResult,
    DrawdownMetrics,
    ReturnMetrics,
    RiskAdjustedMetrics,
    RiskMetrics,
    concentration_metrics,
    contribution,
    drawdown_metrics,
    return_metrics,
    risk_adjusted_metrics,
    risk_metrics,
)
from ramos.analytics.series import (
    UnsupportedRebalancePolicy,
    build_portfolio_series,
    net_asset_value,
    weights_from_quantities,
)
from ramos.analytics.types import (
    AnalysisStatus,
    AnalyticsConventions,
    PortfolioSeries,
)
from ramos.marketdata.calendar import align_series
from ramos.marketdata.types import ReturnSeries
from ramos.portfolio.types import ConstructionMode, PortfolioView, RebalancePolicy
from ramos.rates.riskfree import RiskFreeCurve
from ramos.deliverables import classification

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SecurityInput:
    """Everything the engine needs about one holding.

    `problem` is set when the data spine could not produce a usable series —
    an unclassified adjustment basis, no stored bars, a ticker that is not in the
    database. It carries a machine code and a sentence, because the screen needs
    to name the holding and the caller needs to branch on the reason.
    """

    ticker: str
    series: ReturnSeries | None = None
    #: Day-indexed adjusted closes, used only to value share quantities at the
    #: start of the window. Empty for a model portfolio.
    closes: Mapping[date, float] = field(default_factory=dict)
    sector: str | None = None
    asset_type: str | None = None
    name: str | None = None
    problem: str | None = None
    problem_note: str = ""

    @property
    def usable(self) -> bool:
        return self.problem is None and self.series is not None and len(self.series) > 0


@dataclass(frozen=True, slots=True)
class Diagnostic:
    """One thing worth saying about the analysis, aimed at a reader.

    Severity uses the same vocabulary as the data-quality surface — `critical`,
    `warning`, `info` — so the screen can style it with the classes that already
    exist rather than inventing a second severity scale.
    """

    code: str
    severity: str
    message: str
    tickers: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "tickers": list(self.tickers),
        }


@dataclass(frozen=True, slots=True)
class Window:
    """The period actually analyzed, and why it is that period and not longer."""

    start: date | None = None
    end: date | None = None
    observations: int = 0
    years: float = 0.0
    #: The holding(s) whose history starts latest. A tie is reported in full:
    #: telling someone "SPY limits your window" when six holdings share that
    #: start would send them to change the wrong thing.
    constraining: tuple[str, ...] = ()
    #: Per-ticker stored coverage before alignment.
    coverage: dict[str, tuple[date, date]] = field(default_factory=dict)
    #: Sessions lost because not every holding traded on them.
    dropped_days: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "start": self.start.isoformat() if self.start else None,
            "end": self.end.isoformat() if self.end else None,
            "observations": self.observations,
            "years": self.years,
            "constraining": list(self.constraining),
            "dropped_days": self.dropped_days,
            "coverage": {
                t: {"start": a.isoformat(), "end": b.isoformat()}
                for t, (a, b) in sorted(self.coverage.items())
            },
        }


@dataclass(frozen=True, slots=True)
class HoldingAnalytics:
    """One row of the holdings table on an analytics screen."""

    ticker: str
    name: str | None
    sector: str | None
    asset_type: str | None
    target_weight: float
    average_weight: float | None = None
    final_weight: float | None = None
    own_return: float | None = None
    contribution: float | None = None
    problem: str | None = None
    problem_note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "name": self.name,
            "sector": self.sector,
            "asset_type": self.asset_type,
            "target_weight": self.target_weight,
            "average_weight": self.average_weight,
            "final_weight": self.final_weight,
            "own_return": self.own_return,
            "contribution": self.contribution,
            "problem": self.problem,
            "problem_note": self.problem_note,
        }


@dataclass(frozen=True, slots=True)
class AnalyticsResult:
    """One complete analysis of one portfolio version.

    `status` says whether the series-dependent families are real. `conventions`
    is never absent: even a failed analysis states what it would have used, so
    the reason for the failure can be read against the assumptions.
    """

    status: AnalysisStatus
    message: str
    conventions: AnalyticsConventions
    window: Window = field(default_factory=Window)
    returns: ReturnMetrics | None = None
    risk: RiskMetrics | None = None
    drawdown: DrawdownMetrics | None = None
    risk_adjusted: RiskAdjustedMetrics | None = None
    concentration: ConcentrationMetrics | None = None
    contribution: ContributionResult | None = None
    exposure: dict[str, dict[str, float]] = field(default_factory=dict)
    holdings: tuple[HoldingAnalytics, ...] = ()
    series: PortfolioSeries | None = None
    diagnostics: tuple[Diagnostic, ...] = ()
    compute_ms: int = 0

    @property
    def has_series(self) -> bool:
        return self.series is not None and len(self.series) > 0

    @property
    def has_composition(self) -> bool:
        """Weight-only analytics survive a history failure, so a screen can still
        show exposure and concentration when the return series is blocked."""
        return self.concentration is not None


# ============================================================ the service


def analyze(
    view: PortfolioView,
    securities: Mapping[str, SecurityInput],
    *,
    risk_free: RiskFreeCurve | None = None,
    trading_days_per_year: int = 252,
    return_basis: str = "total_return",
    risk_free_tenor: str = "3month",
    risk_free_interpolation: str = "step",
    window_start: date | None = None,
    window_end: date | None = None,
    window_spec: str = "max",
    portfolio_version_id: str | None = None,
    portfolio_version_no: int | None = None,
    basis: str = "simulated",
) -> AnalyticsResult:
    """Analyze one portfolio version. The only entry point callers need."""
    started = time.perf_counter()

    draft = view.draft
    policy = draft.rebalance_policy
    securities = {t.upper(): s for t, s in securities.items()}

    def stamp(**overrides: Any) -> AnalyticsConventions:
        return AnalyticsConventions(
            return_basis=return_basis,
            window_spec=window_spec,
            construction_mode=draft.construction_mode.value,
            rebalance_policy=policy.value,
            rebalance_threshold_bps=draft.rebalance_threshold_bps,
            trading_days_per_year=trading_days_per_year,
            risk_free_tenor=risk_free_tenor,
            risk_free_interpolation=risk_free_interpolation,
            portfolio_version_id=portfolio_version_id,
            portfolio_version_no=portfolio_version_no,
            basis=basis,
            **overrides,
        )

    def elapsed() -> int:
        return int((time.perf_counter() - started) * 1000)

    def failed(
        status: AnalysisStatus,
        message: str,
        diagnostics: Sequence[Diagnostic] = (),
        *,
        conventions: AnalyticsConventions | None = None,
        composition: tuple[
            ConcentrationMetrics | None,
            dict[str, dict[str, float]],
            tuple[HoldingAnalytics, ...],
        ] = (None, {}, ()),
    ) -> AnalyticsResult:
        concentration, exposure, holdings = composition
        return AnalyticsResult(
            status=status,
            message=message,
            conventions=conventions or stamp(),
            concentration=concentration,
            exposure=exposure,
            holdings=holdings,
            diagnostics=tuple(diagnostics),
            compute_ms=elapsed(),
        )

    # --- weights first, because composition survives every failure below.
    # Exposure and concentration are functions of the weight vector alone, so a
    # portfolio that cannot be given a history can still be described — and it is
    # described with the same numbers `/portfolios` shows, which is the point.
    target_weights, valuation_basis, valuation_day, weight_problem = _resolve_weights(
        view, securities, window_start
    )

    exposure = _exposure(view, target_weights)
    concentration = concentration_metrics(target_weights)
    base_holdings = tuple(
        HoldingAnalytics(
            ticker=h.ticker,
            name=h.facts.name,
            sector=h.facts.sector,
            asset_type=h.facts.asset_type,
            target_weight=target_weights.get(h.ticker, h.weight),
            problem=securities.get(h.ticker).problem if h.ticker in securities else "no_data",
            problem_note=(
                securities[h.ticker].problem_note
                if h.ticker in securities
                else "This holding was not loaded from the data spine."
            ),
        )
        for h in view.holdings
    )
    composition = (concentration, exposure, base_holdings)

    # --- the portfolio itself must be sound before its history is worth building
    if not view.validation.is_valid:
        reasons = "; ".join(i.message for i in view.validation.errors[:3])
        return failed(
            AnalysisStatus.PORTFOLIO_INVALID,
            f"This portfolio does not validate, so it has no analysable history. {reasons}",
            [
                Diagnostic(
                    "portfolio_invalid",
                    "critical",
                    i.message,
                    (i.ticker,) if i.ticker else (),
                )
                for i in view.validation.errors
            ],
            composition=composition,
        )

    if weight_problem is not None:
        return failed(
            AnalysisStatus.NO_HISTORY, weight_problem[1],
            [Diagnostic(weight_problem[0], "critical", weight_problem[1])],
            composition=composition,
        )

    # --- every holding must have a usable series, and the ones that do not are named
    blocked = [s for s in securities.values() if s.problem == "quarantined_basis"]
    missing = [
        s
        for s in securities.values()
        if not s.usable and s.problem != "quarantined_basis"
    ]
    # A holding the caller supplied no input for at all is the same failure as one
    # whose input carries a problem, and it has to be caught here: the series
    # builder ignores a ticker with no return column, so an unsupplied holding
    # would otherwise vanish into the cash residual and the analysis would report
    # a different portfolio than the one asked about, with nothing saying so.
    missing += [
        SecurityInput(
            ticker=h.ticker,
            problem="no_data",
            problem_note=(
                f"{h.ticker} was not loaded from the data spine, so it has no "
                "return series and this portfolio cannot be analysed with it."
            ),
        )
        for h in view.holdings
        if h.ticker not in securities
    ]

    if blocked:
        names = ", ".join(sorted(s.ticker for s in blocked))
        return failed(
            AnalysisStatus.DATA_QUALITY_BLOCKED,
            f"{names} could not be classified as price-only or total-return, so its "
            "history is quarantined. Analysing the rest of the portfolio without it "
            "would report a different portfolio than the one saved.",
            [
                Diagnostic("quarantined_basis", "critical", s.problem_note, (s.ticker,))
                for s in blocked
            ],
            composition=composition,
        )

    if missing:
        names = ", ".join(sorted(s.ticker for s in missing))
        return failed(
            AnalysisStatus.NO_HISTORY,
            f"{names} has no usable stored history, so this portfolio has no return "
            "series. Ingest it and the analysis becomes available.",
            [
                Diagnostic(
                    s.problem or "no_history",
                    "critical",
                    s.problem_note or f"{s.ticker} has no stored price history.",
                    (s.ticker,),
                )
                for s in missing
            ],
            composition=composition,
        )

    usable = [s.series for s in securities.values() if s.usable and s.series]
    if not usable:
        return failed(
            AnalysisStatus.NO_HISTORY,
            "None of these holdings has stored price history.",
            composition=composition,
        )

    # --- one calendar, derived once
    aligned = align_series(usable, start=window_start, end=window_end)
    if not aligned.days:
        return failed(
            AnalysisStatus.INSUFFICIENT_HISTORY,
            "These holdings have no trading days in common, so there is no window "
            "over which the portfolio can be measured.",
            [
                Diagnostic(
                    "no_common_window",
                    "critical",
                    "Stored histories do not overlap.",
                    tuple(sorted(securities)),
                )
            ],
            composition=composition,
        )

    longest = max((len(s) for s in usable), default=0)
    window = Window(
        start=aligned.start,
        end=aligned.end,
        observations=aligned.observations,
        years=aligned.observations / trading_days_per_year,
        constraining=aligned.constraining_tickers,
        coverage=dict(aligned.coverage),
        dropped_days=max(longest - aligned.observations, 0),
    )

    # --- the canonical series, and every family read off it.
    #
    # The whole computation sits inside one guard. Not to hide a failure: the
    # traceback is logged at exception level and the message reaches the caller
    # verbatim. It is here because an arithmetic bug in one metric should not turn
    # a portfolio screen into an unhandled 500 with no shell, no navigation and no
    # statement of what went wrong. `engine_error` is a real, distinguishable
    # outcome, and it is the one status a reader can act on by reporting it.
    try:
        series = build_portfolio_series(
            days=aligned.days,
            asset_returns=aligned.columns,
            target_weights=target_weights,
            policy=policy,
            threshold_bps=draft.rebalance_threshold_bps,
        )
    except UnsupportedRebalancePolicy as exc:
        return failed(
            AnalysisStatus.UNSUPPORTED_POLICY,
            str(exc),
            [Diagnostic("unsupported_rebalance_policy", "critical", str(exc))],
            composition=composition,
        )
    except Exception as exc:  # noqa: BLE001 - re-reported, never swallowed
        log.exception("building the portfolio return series failed")
        return failed(
            AnalysisStatus.ENGINE_ERROR,
            f"The portfolio return series could not be built: {exc}",
            [Diagnostic("engine_error", "critical", f"{type(exc).__name__}: {exc}")],
            composition=composition,
        )

    conventions = stamp(
        window_start=aligned.start,
        window_end=aligned.end,
        observations=aligned.observations,
        valuation_basis=valuation_basis,
        valuation_day=valuation_day,
        first_rebalance=series.rebalance_days[0] if series.rebalance_days else None,
        rebalance_count=len(series.rebalance_days),
        risk_free_extrapolated_days=_extrapolated(risk_free, aligned.days),
    )

    # --- the metric families, each called once, all on the same series
    try:
        family_returns = return_metrics(
            series, trading_days_per_year=trading_days_per_year
        )
        family_risk = risk_metrics(series, trading_days_per_year=trading_days_per_year)
        family_drawdown = drawdown_metrics(series)
        family_adjusted = risk_adjusted_metrics(
            series,
            daily_risk_free=(
                risk_free.daily_series(aligned.days, trading_days_per_year)
                if risk_free is not None and len(risk_free)
                else None
            ),
            mean_annual_risk_free=(
                risk_free.mean_annual_rate(aligned.days)
                if risk_free is not None and len(risk_free)
                else None
            ),
            annualized_return=family_returns.annualized,
            max_drawdown=family_drawdown.max_drawdown,
            trading_days_per_year=trading_days_per_year,
        )
        family_contribution = contribution(series)
    except Exception as exc:  # noqa: BLE001 - re-reported, never swallowed
        log.exception("a metric family failed on an otherwise valid series")
        return failed(
            AnalysisStatus.ENGINE_ERROR,
            f"The metrics could not be computed from this portfolio's return "
            f"series: {exc}",
            [Diagnostic("engine_error", "critical", f"{type(exc).__name__}: {exc}")],
            conventions=conventions,
            composition=composition,
        )

    # Exposure and concentration stay on the portfolio's own weights — the same
    # vector `/portfolios` renders. Recomputing them on the drifted end-of-window
    # weights would make two screens disagree about one book, which is exactly the
    # failure `portfolio.view` exists to prevent. Where the window left each
    # holding is a different fact, and it is carried per holding as `final_weight`.
    final = series.final_weights()

    contributions = {c.ticker: c for c in family_contribution.entries}
    holdings = tuple(
        HoldingAnalytics(
            ticker=h.ticker,
            name=h.facts.name,
            sector=h.facts.sector,
            asset_type=h.facts.asset_type,
            target_weight=target_weights.get(h.ticker, h.weight),
            average_weight=(
                contributions[h.ticker].average_weight if h.ticker in contributions else None
            ),
            final_weight=final.get(h.ticker),
            own_return=(
                contributions[h.ticker].own_return if h.ticker in contributions else None
            ),
            contribution=(
                contributions[h.ticker].contribution if h.ticker in contributions else None
            ),
        )
        for h in view.holdings
    )

    return AnalyticsResult(
        status=AnalysisStatus.OK,
        message="",
        conventions=conventions,
        window=window,
        returns=family_returns,
        risk=family_risk,
        drawdown=family_drawdown,
        risk_adjusted=family_adjusted,
        concentration=concentration,
        contribution=family_contribution,
        exposure=exposure,
        holdings=holdings,
        series=series,
        diagnostics=tuple(_notes(view, aligned, window, risk_free, series)),
        compute_ms=elapsed(),
    )


# ============================================================ helpers


def _resolve_weights(
    view: PortfolioView,
    securities: Mapping[str, SecurityInput],
    window_start: date | None,
) -> tuple[dict[str, float], str, date | None, tuple[str, str] | None]:
    """Turn a saved portfolio into the weight vector the engine runs on.

    A model portfolio already carries weights and uses them directly.

    A share-quantity portfolio is valued at real prices from one stated day — the
    first day on which every holding has a stored bar — and the resulting weights
    then drift and rebalance like any other. This is the only place the two modes
    differ, which is what the architecture asks for: the engine sees weights and
    a return series, and there is no second code path to keep correct.

    Shares are not treated as fixed weights. Because stored closes are
    split-adjusted onto today's share basis, today's share count against a
    historical adjusted close is the correct position value, and holding those
    weights with a `none` policy reproduces holding the shares themselves.

    The normalization is by **net asset value**, which is what the return engine
    requires and which differs from the gross basis the holdings table uses the
    moment a short exists. See `series.weights_from_quantities`.
    """
    draft = view.draft

    if draft.construction_mode is not ConstructionMode.POSITION_ACTUAL:
        weights = {
            h.ticker: h.holding.signed_weight or 0.0 for h in view.holdings
        }
        return weights, "target_weights", None, None

    priced = {
        t: s.closes for t, s in securities.items() if s.closes
    }
    if not priced:
        return (
            {},
            "share_quantities",
            None,
            (
                "no_valuation_prices",
                "This portfolio is held as share quantities, and no stored prices are "
                "available to value them.",
            ),
        )

    # The valuation day is the first session on which every holding has a bar,
    # which is also the first day the analysis window can begin.
    common = set.intersection(*(set(days) for days in priced.values()))
    if window_start is not None:
        common = {d for d in common if d >= window_start}
    if not common:
        return (
            {},
            "share_quantities",
            None,
            (
                "no_common_valuation_day",
                "These holdings share no day on which all of them have a stored price, "
                "so the share quantities cannot be valued onto one book.",
            ),
        )

    valuation_day = min(common)
    prices = {t: closes[valuation_day] for t, closes in priced.items()}
    quantities = {
        h.ticker: h.holding.signed_quantity
        for h in view.holdings
        if h.holding.signed_quantity is not None
    }

    # A book worth nothing or less has no return series: the percentage change of
    # a non-positive base is not a number to put in front of anyone. Checked
    # before dividing rather than after, so the failure is named instead of
    # arriving later as an absurd weight.
    nav = net_asset_value(quantities, prices, cash=draft.cash)
    if nav is None:
        return (
            {},
            "share_quantities",
            valuation_day,
            (
                "unvalued_positions",
                "The share quantities on this portfolio could not be valued against "
                "stored prices.",
            ),
        )
    if nav <= 0.0:
        return (
            {},
            "share_quantities",
            valuation_day,
            (
                "non_positive_net_value",
                "Valued at prices from "
                f"{valuation_day.isoformat()}, this portfolio's short positions and "
                "liabilities meet or exceed everything it holds, so its net value is "
                "not positive and it has no return to measure.",
            ),
        )

    weights = weights_from_quantities(quantities, prices, cash=draft.cash)
    if not weights:
        return (
            {},
            "share_quantities",
            valuation_day,
            (
                "unvalued_positions",
                "The share quantities on this portfolio could not be valued against "
                "stored prices.",
            ),
        )
    return weights, "share_quantities_net_asset_value", valuation_day, None


def _exposure(view: PortfolioView, weights: Mapping[str, float]) -> dict[str, dict[str, float]]:
    """Weight aggregated by sector and by asset type.

    Signed, so a short reduces its sector rather than adding to it. Unmapped
    values bucket under "Unclassified" rather than being dropped, so a gap in the
    taxonomy stays visible instead of silently shrinking the chart.

    Direct holdings only. An ETF contributes its own weight at the ETF level and
    is not decomposed: look-through is Phase 4, and approximating it here would
    change concentration and overlap numbers in a way nobody could audit.

    **The sector bucket is resolved PER SECURITY, before the sum**, through
    `deliverables.classification.bucket_for`, so a fund the firm has named is
    grouped under that name instead of joining the taxonomy's gap. It has to
    happen here rather than at the screen: a finished `Unclassified` bucket
    holds every unclassified security at once, and no amount of relabelling
    afterwards can separate a named fund's weight from a genuine gap's.
    `asset_type` is untouched -- that answers what an instrument IS.

    THIS PAYLOAD IS PERSISTED. `pipeline.analytics.result_payload` carries
    `exposure` into `AnalysisSnapshot`, so a report built from today's snapshot
    shows the resolved buckets and one built from an older snapshot shows what
    was true when it was taken. That is Phase 7 working as designed -- a
    snapshot records the reading of its own moment and is never rewritten --
    and no stored weight changes in either.
    """
    facts = {h.ticker: h.facts for h in view.holdings}
    out: dict[str, dict[str, float]] = {"sector": {}, "asset_type": {}}
    for dimension, attribute in (("sector", "sector"), ("asset_type", "asset_type")):
        bucket: dict[str, float] = {}
        for ticker, weight in weights.items():
            fact = facts.get(ticker)
            value = getattr(fact, attribute, None) if fact else None
            key = (
                classification.bucket_for(ticker, value)
                if dimension == "sector"
                else (value or classification.UNCLASSIFIED_SECTOR)
            )
            bucket[key] = bucket.get(key, 0.0) + weight
        out[dimension] = dict(sorted(bucket.items(), key=lambda kv: -abs(kv[1])))
    return out


def _extrapolated(curve: RiskFreeCurve | None, days: Sequence[date]) -> int:
    if curve is None or not len(curve):
        return 0
    return sum(1 for d in days if not curve.covers(d))


def _notes(
    view: PortfolioView,
    aligned: Any,
    window: Window,
    risk_free: RiskFreeCurve | None,
    series: PortfolioSeries,
) -> list[Diagnostic]:
    """What a reader should know about this particular run.

    Everything here is true of a successful analysis. A failure reports its
    reason through `status` and `message` instead.
    """
    notes: list[Diagnostic] = []

    if window.constraining:
        names = ", ".join(window.constraining)
        notes.append(
            Diagnostic(
                "window_constrained",
                "info",
                f"The window starts where {names} does. Every figure covers the period "
                "all holdings share, because comparing one holding's decade against "
                "another's year is not a comparison.",
                window.constraining,
            )
        )

    if window.dropped_days:
        notes.append(
            Diagnostic(
                "days_dropped",
                "warning",
                f"{window.dropped_days} sessions were excluded because not every "
                "holding traded on them. Prices are never carried forward: a filled "
                "day would add a return that did not happen.",
            )
        )

    if aligned.dropped:
        notes.append(
            Diagnostic(
                "series_dropped",
                "warning",
                "These holdings had no overlap with the common window.",
                tuple(aligned.dropped),
            )
        )

    if risk_free is None or not len(risk_free):
        notes.append(
            Diagnostic(
                "no_risk_free",
                "warning",
                "No treasury observations are stored, so the risk-adjusted ratios "
                "cannot be computed. Run an ingest with rates to enable them.",
            )
        )

    if view.validation.warnings:
        notes.append(
            Diagnostic(
                "portfolio_warnings",
                "info",
                "; ".join(i.message for i in view.validation.warnings[:4]),
            )
        )

    if series.rebalance_days:
        notes.append(
            Diagnostic(
                "rebalanced",
                "info",
                f"Weights were reset to target {len(series.rebalance_days)} times, "
                f"first on {series.rebalance_days[0].isoformat()}. Between resets they "
                "drift with the market, which is what the policy asks for.",
            )
        )
    else:
        notes.append(
            Diagnostic(
                "never_rebalanced",
                "info",
                "Weights were set once and left to drift for the whole window, which "
                "is what this portfolio's rebalance policy specifies.",
            )
        )

    return notes
