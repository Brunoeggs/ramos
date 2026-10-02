"""Asset analytics and decomposition, from one analysis. RC16 Part 8.

**Six surfaces, one result, and not one new definition of anything.**

Part 8 draws six tables and charts off the Strategies run. Every figure on
all six is a canonical Ramos primitive applied to the canonical
`OptimizationAnalysisContext` Part 1 established -- the same calendar, the
same aligned columns, the same covariance, the same risk-free curve and the
same weight vectors the proposal was solved against.

    asset CAGR / stdev / drawdown      analytics.metrics, over a one-holding
    asset Sharpe / Sortino             PortfolioSeries built by the canonical
                                       analytics.series.build_portfolio_series
    best and worst year                analytics.metrics.calendar_years_of
    annual asset returns               analytics.metrics.calendar_years_of
    3M / YTD / 1Y                      comparison.timeframes + stats.compound
    monthly observations               optimize.context.monthly_matrix
    correlation                        risk.matrix.covariance_matrix ->
                                       risk.matrix.correlation_matrix
    return contribution                analytics.metrics.contribution
    risk contribution                  risk.decomposition.decompose
    colour identity                    ramos.palette

**An asset is measured as a one-holding portfolio.** That is not a trick: it
is how this codebase has always made a non-portfolio measurable -- Phase 3
turns a benchmark into a draft through `as_draft()` precisely so there is no
second return engine for it. A security at a weight of 1.0 through
`build_portfolio_series` is a `PortfolioSeries`, and every Phase 2 metric of
that series is then the Phase 2 metric of the same name. A standalone CAGR
written here would be a second definition of CAGR, and the first time one of
them changed the Assets table and the Performance table would disagree about
one security with nothing on either screen to say which was right.

`RebalancePolicy.NONE` for those series, and the choice cannot matter: a book
holding one security at 100% has nothing to rebalance against and no cash to
drift into. Stating it is better than inheriting the portfolio's policy and
leaving a reader to wonder whether a quarterly reset moved a single asset's
own history.

---------------------------------------------------------------------------
THE TWO DECOMPOSITIONS, AND WHAT THEY ARE NOT
---------------------------------------------------------------------------

**Return.** `analytics.metrics.contribution` -- Carino-linked, so the
contributions sum to the compounded portfolio return exactly rather than
approximately. `weight x return` is the single-period arithmetic and this
window is not a single period; using it would leave a residual that grows
with the window and that nothing on the screen could explain. The result
carries its own `linked`, `residual` and `portfolio_return`, so the
reconciliation is reported rather than asserted.

**Risk.** `risk.decomposition.decompose`, which takes a `RiskState` and
nothing else -- deliberately, because a signature accepting a matrix and a
weight vector separately is what lets a caller pair one portfolio's weights
with another's covariance. The Optimized decomposition therefore goes through
`state.with_weights(...)`, which **shares** the covariance object rather than
rebuilding it. So Provided and Optimized differ in their weight vector and in
nothing else, by construction.

`weight x standalone volatility` is not a risk contribution and is not
computed here. It ignores every covariance term, which is the entire content
of a risk decomposition; `decompose` publishes `undiversified_volatility`
separately for readers who want the undiversified total, and the difference
between the two is the diversification the book actually has.

---------------------------------------------------------------------------
MISSING IS MISSING
---------------------------------------------------------------------------

Every figure here is `float | None`. Nothing is defaulted to zero -- not a
CAGR, not a drawdown, not a Sharpe, not a correlation, not an expense ratio,
not an annual return, not a contribution share. A zero is a measurement
somebody can act on and every one of these quantities has a real zero, so a
zero standing in for an absence is indistinguishable from a finding.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from types import MappingProxyType
from typing import Any

from ramos import palette
from ramos.analytics.metrics import (
    PeriodReturn,
    calendar_years_of,
    contribution as contribution_of,
    drawdown_metrics,
    return_metrics,
    risk_adjusted_metrics,
    risk_metrics,
)
from ramos.analytics.series import build_portfolio_series
from ramos.analytics.stats import compound
from ramos.comparison.timeframes import offers as timeframe_offers
from ramos.optimize.context import MonthlyReturns, monthly_matrix
from ramos.portfolio.types import RebalancePolicy
from ramos.risk import matrix as risk_matrix
from ramos.risk import pairs as risk_pairs
from ramos.risk.decomposition import decompose

#: The three horizons Asset Performance reports, by their canonical keys in
#: `comparison.timeframes.TIMEFRAMES`. Named rather than re-derived so a 3M
#: column here and a 3M tab on Benchmarks cannot come to mean different spans.
TRAILING_KEYS: tuple[str, ...] = ("3m", "ytd", "1y")

PROVIDED_KEY = "provided"
OPTIMIZED_KEY = "optimized"

#: **The years the Annual Asset Returns selector offers, and only these.**
#:
#: A product decision rather than a data one: the roadmap asks this control for
#: 2024, 2025 and 2026. `_annual` below still builds every calendar year the
#: analysis reaches -- that is the canonical annual-return engine and it is not
#: narrowed -- and the SELECTOR shows these three.
#:
#: A year with no measured return for any security keeps its chip and renders
#: an honest unavailable state. Dropping it would make a product requirement
#: look like a product that does not have it, and would leave a reader unable
#: to tell a year nobody asked for from one nothing could be measured in.
SELECTOR_YEARS: tuple[str, ...] = ("2024", "2025", "2026")

#: Monthly observations are the unit here, so the covariance built from them
#: annualizes by twelve and not by two hundred and fifty-two.
MONTHS_PER_YEAR = 12

#: Below this, a portfolio return is too near zero to be a denominator.
#:
#: The guard used to be `total != 0.0`, which the comment beside it already
#: described as covering a near-zero total -- it did not. A book that returned
#: a basis point over the window divides a contribution by 0.0001 and prints
#: shares in the thousands of percent, which say nothing about the holding and
#: everything about the divisor.
#:
#: It is a cut rather than a principled bound, and an inclusive one: a total of
#: exactly 1e-4 still produces shares, and one a shade above it still produces
#: large ones. A bound that scaled with the gross contribution would be better
#: and is not what this is.
MIN_SHARE_DENOMINATOR = 1e-4

#: **THERE IS NO PART-8 SAMPLE FLOOR. THERE WAS ONE AND IT WAS MINE.**
#:
#: An earlier pass shipped `MIN_CORRELATION_MONTHS = 24`, which refused a
#: monthly correlation below two years. Nothing in Ramos asks for that. The
#: canonical minimum-observation policy is `risk.matrix.minimum_observations`,
#: `max(MIN_OBSERVATIONS, 2 * order)`, and it is enforced by
#: `pipeline.risk.build_state` over *shared SESSIONS* -- its own message says
#: "needs at least N shared sessions". It is a daily rule for the daily
#: covariance the whole risk engine is built on, and there is no monthly
#: counterpart anywhere.
#:
#: So a Part-8 invention was standing between a reader and a number that is
#: perfectly well defined. **Statistical uncertainty is not mathematical
#: unavailability**: a correlation over seventeen paired months exists, and
#: the honest treatment is to compute it and say how many observations are
#: behind it -- which is what `minimum_observations` is used for below, as the
#: canonical statement of when a sample is THIN rather than as a gate.
#:
#: Availability is decided by mathematics alone, through the canonical helpers:
#: `covariance_matrix` returns nothing below two paired observations (a
#: Bessel-corrected variance is undefined at one), `matrix.validity` measures
#: whether the result may be reported from at all, and `risk.pairs.measurable`
#: excludes a series with no variance to correlate.

#: **Which stored expense-ratio field is specifically NET, and which GROSS.**
#:
#: Deliberately empty, and that is the finding rather than an omission. Ramos
#: stores exactly one fee, `security.expense_ratio`, written from Bloomberg's
#: `FUND_EXPENSE_RATIO` by `db.funds.record_expense_ratio` -- a single
#: published figure that the fields this system has actually tested do not
#: distinguish as net or gross. The architecture notes say so in as many
#: words: "It is not labelled gross or net, because the tested fields do not
#: distinguish them."
#:
#: So `FUND_EXPENSE_RATIO` appears in neither set. Putting the one figure in
#: both columns would state twice, as fact, something nobody measured once --
#: and net and gross differ exactly where a fund has a fee waiver, which is
#: the case a reader consults these two columns to find. Inferring one from
#: the other is the same error with an extra step.
#:
#: A deployment that later stores a field genuinely known to be one or the
#: other adds it here, and that column starts reporting. Nothing else changes.
EXPENSE_BASIS: Mapping[str, str] = MappingProxyType({})

EXPENSE_UNDISTINGUISHED = (
    "Ramos stores one published expense ratio per fund and the source field "
    "does not state whether it is net or gross of fee waivers, so neither "
    "column is reported rather than printing one figure under both."
)


@dataclass(frozen=True, slots=True)
class FundReference:
    """One security's stored fee and where it came from.

    Read in `pipeline.optimize.prepare`, with the connection, because every
    other read on this path is -- the solve that follows runs with the
    session closed.
    """

    ticker: str
    #: The one published figure, as a fraction. Never rendered as net or as
    #: gross; see `EXPENSE_BASIS`.
    published: float | None = None
    source: str = ""
    field_name: str = ""
    as_of: date | None = None

    @property
    def net(self) -> float | None:
        return self.published if EXPENSE_BASIS.get(self.field_name) == "net" else None

    @property
    def gross(self) -> float | None:
        return self.published if EXPENSE_BASIS.get(self.field_name) == "gross" else None


@dataclass(frozen=True, slots=True)
class AssetRow:
    """One constituent, measured as its own one-holding portfolio."""

    ticker: str
    name: str | None = None
    tone: str = palette.NEUTRAL_TONE
    cagr: float | None = None
    stdev: float | None = None
    best_year: PeriodReturn | None = None
    worst_year: PeriodReturn | None = None
    max_drawdown: float | None = None
    sharpe: float | None = None
    sortino: float | None = None
    observations: int = 0
    #: Why a figure above is absent, read off the METRIC that withheld it and
    #: keyed by column. A Sharpe with no risk-free curve and a CAGR with four
    #: months of history are different absences and say so.
    reasons: Mapping[str, str] = field(default_factory=dict)
    #: Why this asset has nothing at all, where that is the case.
    note: str = ""


@dataclass(frozen=True, slots=True)
class TrailingRow:
    """One constituent's trailing returns and its stored fee."""

    ticker: str
    name: str | None = None
    #: Keyed by `TRAILING_KEYS`. A horizon the window cannot reach is absent
    #: with its own reason rather than compounded over whatever is there.
    returns: Mapping[str, float | None] = field(default_factory=dict)
    expense_net: float | None = None
    expense_gross: float | None = None
    #: The one published figure, carried so the section can disclose it
    #: honestly without claiming it is either column.
    expense_published: float | None = None
    expense_source: str = ""
    expense_field: str = ""


@dataclass(frozen=True, slots=True)
class CorrelationGrid:
    """Monthly correlations over Provided, Optimized and every constituent."""

    available: bool = False
    message: str = ""
    #: Stable order: Provided, Optimized, then the assets in context order.
    keys: tuple[str, ...] = ()
    labels: tuple[str, ...] = ()
    #: `portfolio` or `asset`, so the two portfolios are distinguishable
    #: without reading a colour.
    kinds: tuple[str, ...] = ()
    cells: tuple[tuple[float | None, ...], ...] = ()
    #: Paired monthly observations behind EVERY cell. One number, because every
    #: series is masked by the same complete-month list, so no pair is measured
    #: over a different sample from any other.
    months: int = 0
    #: **The sample cannot support a full-rank matrix.**
    #:
    #: Arithmetic, not a policy: `m` paired observations give a sample
    #: covariance of rank at most `m - 1`, so with `m <= len(keys)` the
    #: coefficients are partly determined by the sample size rather than by
    #: what the securities did -- at two months every off-diagonal is exactly
    #: +/-1 whatever happened. That is worth a stronger sentence than "this is
    #: a short history", and it is the only threshold here that is a fact
    #: rather than a judgement.
    #:
    #: It does NOT gate anything. The figures are real and are shown.
    rank_limited: bool = False
    #: Series offered to the grid and left out, as `(label, reason)`. A row
    #: that simply vanishes is indistinguishable from one nobody asked for.
    omitted: tuple[tuple[str, str], ...] = ()
    first_month: str = ""
    last_month: str = ""


@dataclass(frozen=True, slots=True)
class ReturnRow:
    ticker: str
    name: str | None = None
    weight: float | None = None
    asset_return: float | None = None
    contribution: float | None = None
    #: `contribution / portfolio_return`, and `None` when that quotient is
    #: not defined. Never a zero and never an absolute value.
    share: float | None = None


@dataclass(frozen=True, slots=True)
class ReturnDecomposition:
    key: str
    label: str
    available: bool = False
    message: str = ""
    rows: tuple[ReturnRow, ...] = ()
    portfolio_return: float | None = None
    total: float | None = None
    residual: float | None = None
    linked: bool = True
    note: str = ""
    #: The period every figure above covers, spelled for the screen.
    period: str = ""


@dataclass(frozen=True, slots=True)
class RiskRow:
    ticker: str
    name: str | None = None
    weight: float | None = None
    marginal: float | None = None
    component: float | None = None
    share: float | None = None


@dataclass(frozen=True, slots=True)
class RiskBreakdown:
    key: str
    label: str
    available: bool = False
    message: str = ""
    rows: tuple[RiskRow, ...] = ()
    volatility: float | None = None
    undiversified: float | None = None
    #: `None` rather than 0.0 on an unavailable breakdown: a zero residual is
    #: a claim that the split reconciled perfectly, which is the opposite of
    #: what an absent decomposition means.
    residual: float | None = None
    reconciled: bool = False
    #: `decompose`'s own warning that the SPLIT should not be relied on even
    #: though the total can be -- it sets this on a heavily offsetting book,
    #: where shares of 800% are arithmetically right and individually
    #: meaningless. Dropped by the first version, which is how a caveat the
    #: engine took trouble to produce fails to reach the one screen that
    #: prints the numbers it is about.
    fragile: bool = False
    note: str = ""


@dataclass(frozen=True, slots=True)
class AnnualYear:
    """One calendar year of asset returns, for the grouped bars."""

    label: str
    complete: bool = True
    #: Ticker -> that year's return. A ticker absent from this mapping has no
    #: measured return for the year and must not be drawn as a zero bar.
    returns: Mapping[str, float] = field(default_factory=dict)
    #: Ticker -> why its return is missing, where there is a reason to give.
    missing: Mapping[str, str] = field(default_factory=dict)
    observations: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AssetAnalytics:
    """**One Part-8 result. Six renderings.**

    Built once per request from the `StrategyRun`, so the asset table, the
    performance table, the correlation grid, both decompositions and the
    annual chart all describe one analysis.

    **Within one request.** A year chip is an ordinary GET, so the request
    serving it runs `prepare` and `complete` -- the read and the solve -- like
    any other link on the screen. Nothing here is computed twice; across two
    requests everything is.
    """

    available: bool = False
    message: str = ""
    assets: tuple[AssetRow, ...] = ()
    performance: tuple[TrailingRow, ...] = ()
    trailing_labels: Mapping[str, str] = field(default_factory=dict)
    trailing_absent: Mapping[str, str] = field(default_factory=dict)
    correlations: CorrelationGrid = field(default_factory=CorrelationGrid)
    returns: tuple[ReturnDecomposition, ...] = ()
    risk: tuple[RiskBreakdown, ...] = ()
    annual: tuple[AnnualYear, ...] = ()
    tones: Mapping[str, str] = field(default_factory=dict)
    colours_repeat: bool = False
    expense_note: str = ""
    #: The stored-fee read failed, which is not the same statement as a book
    #: whose funds publish no fee. Both leave every cell N/A and only one of
    #: them is about Ramos.
    expense_unreadable: bool = False
    #: Identity, so nothing here can be rendered beside a different analysis.
    context_hash: str = ""
    window_start: date | None = None
    window_end: date | None = None
    observations: int = 0
    objective_label: str = ""

    @property
    def years(self) -> tuple[str, ...]:
        """Every calendar year the analysis reaches. Not the selector's list."""
        return tuple(y.label for y in self.annual)

    @property
    def selector_years(self) -> tuple[str, ...]:
        """The three the Part-8 control offers, whatever the engine holds."""
        return SELECTOR_YEARS

    @property
    def default_year(self) -> str:
        """The latest offered year this analysis actually measured something in.

        Falling back to the last of the three rather than to a year outside
        them: a selector that opens on a year it does not list cannot show the
        reader which chip they are on.
        """
        measured = {y.label for y in self.annual if y.returns}
        for label in reversed(SELECTOR_YEARS):
            if label in measured:
                return label
        return SELECTOR_YEARS[-1]

    def year(self, label: str) -> AnnualYear | None:
        for item in self.annual:
            if item.label == label:
                return item
        return None


def _finite(value: Any) -> float | None:
    """A real number, or nothing. Never a zero standing in for an absence."""
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _metric(metric: Any) -> float | None:
    """One `Metric`'s value, if it has one.

    A `Metric` that refused -- insufficient history, not applicable -- carries
    `None`, and that absence travels rather than being replaced.
    """
    if metric is None:
        return None
    return _finite(getattr(metric, "value", None))


def _why(metric: Any) -> str:
    """**A metric's OWN reason for having no value.**

    Without this the screen attributed every absence to short history, which
    is false for most of them: a Sharpe is withheld when no risk-free curve
    covers the window, a Sortino when the series has no downside observation
    at all, an annualized return when the book lost its entire value. Each of
    those is a different thing to go and fix, and a true absence under a false
    cause is the defect class this project keeps re-finding.
    """
    if metric is None:
        return ""
    return str(getattr(metric, "note", "") or "")


def _asset_series(days: Sequence[date], ticker: str, column: Sequence[float]):
    """One security as a one-holding portfolio, through the canonical builder.

    `NONE` because a single holding at 1.0 has nothing to rebalance against.
    """
    return build_portfolio_series(
        days=list(days),
        asset_returns={ticker: list(column)},
        target_weights={ticker: 1.0},
        policy=RebalancePolicy.NONE,
    )


def _best_worst(
    years: Sequence[PeriodReturn],
) -> tuple[PeriodReturn | None, PeriodReturn | None]:
    """The best and worst CALENDAR YEARS, never the best and worst months.

    A year is the unit the column names, and a best month quoted under a
    heading reading `Best Year` overstates by whatever the rest of the year
    gave back. Incomplete years are excluded: a part-year return is a real
    number and not a year's.
    """
    complete = [y for y in years if y.complete and math.isfinite(y.ret)]
    if not complete:
        return None, None
    return max(complete, key=lambda y: y.ret), min(complete, key=lambda y: y.ret)


def _calendar_years(context: Any) -> dict[str, dict[str, PeriodReturn]]:
    """Each security's calendar years, bucketed ONCE per request.

    `calendar_years_of` was being run twice over every asset column in one
    render -- once for Portfolio Assets' best and worst year, once for the
    annual bars -- which is the same canonical primitive over the same data
    arriving at the same answer twice. Sharing the result also makes the two
    surfaces identical by construction rather than by both calling the same
    function correctly.
    """
    days = list(context.days)
    out: dict[str, dict[str, PeriodReturn]] = {}
    for ticker in context.tickers:
        column = context.asset_returns.get(ticker)
        if not column:
            continue
        out[ticker] = {
            period.label: period for period in calendar_years_of(days, list(column))
        }
    return out


def _assets(
    context: Any,
    tones: Mapping[str, str],
    years_by_asset: Mapping[str, Mapping[str, PeriodReturn]],
) -> tuple[AssetRow, ...]:
    """Portfolio Assets: every constituent, every metric canonical."""
    days = context.days
    columns = context.asset_returns
    # Read off the state, as every other consumer of it does. A local default
    # here would be a second place the annualization factor is decided, and a
    # deployment that overrides it would move some figures and not others.
    per_year = int(context.state.conventions.trading_days_per_year)
    rate_daily = list(context.risk_free.daily) if context.risk_free.available else None
    mean_rate = context.risk_free.mean_annual_rate if context.risk_free.available else None

    rows: list[AssetRow] = []
    for asset in context.assets:
        column = columns.get(asset.ticker)
        if not column:
            rows.append(
                AssetRow(
                    ticker=asset.ticker,
                    name=asset.name,
                    tone=tones.get(asset.ticker, palette.NEUTRAL_TONE),
                    note=asset.note
                    or "This security has no aligned return column in this analysis.",
                )
            )
            continue

        series = _asset_series(days, asset.ticker, column)
        returns = return_metrics(series, trading_days_per_year=per_year)
        risk = risk_metrics(series, trading_days_per_year=per_year)
        drawdown = drawdown_metrics(series)
        adjusted = risk_adjusted_metrics(
            series,
            daily_risk_free=rate_daily,
            mean_annual_risk_free=mean_rate,
            annualized_return=returns.annualized,
            max_drawdown=drawdown.max_drawdown,
            trading_days_per_year=per_year,
        )
        best, worst = _best_worst(
            tuple(years_by_asset.get(asset.ticker, {}).values())
        )
        rows.append(
            AssetRow(
                ticker=asset.ticker,
                name=asset.name,
                tone=tones.get(asset.ticker, palette.NEUTRAL_TONE),
                cagr=_metric(returns.annualized),
                stdev=_metric(risk.volatility),
                best_year=best,
                worst_year=worst,
                max_drawdown=_metric(drawdown.max_drawdown),
                sharpe=_metric(adjusted.sharpe),
                sortino=_metric(adjusted.sortino),
                observations=len(series.returns),
                reasons={
                    "cagr": _why(returns.annualized),
                    "stdev": _why(risk.volatility),
                    "max_drawdown": _why(drawdown.max_drawdown),
                    "sharpe": _why(adjusted.sharpe),
                    "sortino": _why(adjusted.sortino),
                },
                note=asset.note,
            )
        )
    return tuple(rows)


def _performance(
    context: Any, reference: Mapping[str, FundReference]
) -> tuple[tuple[TrailingRow, ...], dict[str, str], dict[str, str]]:
    """Asset Performance: canonical horizons, and the fee exactly as stored."""
    days = list(context.days)
    columns = context.asset_returns
    labels: dict[str, str] = {}
    absent: dict[str, str] = {}
    starts: dict[str, date | None] = {}

    wanted = set(TRAILING_KEYS)
    for offer in timeframe_offers(
        anchor=days[-1] if days else None, earliest=days[0] if days else None
    ):
        if offer.key not in wanted:
            continue
        labels[offer.key] = offer.label
        if not offer.available:
            # Offered and refused with the reason, never hidden and never
            # compounded over whatever history happens to be there.
            absent[offer.key] = offer.why or "This analysis does not reach that far back."
            starts[offer.key] = None
            continue
        starts[offer.key] = offer.requested_start

    rows: list[TrailingRow] = []
    for asset in context.assets:
        column = columns.get(asset.ticker) or ()
        measured: dict[str, float | None] = {}
        for key in TRAILING_KEYS:
            if key in absent or not column:
                measured[key] = None
                continue
            start = starts.get(key)
            if start is None:
                sliced = list(column)
            else:
                sliced = [r for day, r in zip(days, column) if day >= start]
            measured[key] = _finite(compound(sliced)) if sliced else None

        fee = reference.get(asset.ticker)
        rows.append(
            TrailingRow(
                ticker=asset.ticker,
                name=asset.name,
                returns=measured,
                expense_net=fee.net if fee else None,
                expense_gross=fee.gross if fee else None,
                expense_published=fee.published if fee else None,
                expense_source=fee.source if fee else "",
                expense_field=fee.field_name if fee else "",
            )
        )
    return tuple(rows), labels, absent


def _monthly(
    context: Any, comparison: Any
) -> tuple[MonthlyReturns, tuple[str, ...], tuple[tuple[str, str], ...]]:
    """**ONE monthly matrix for every series the correlation grid draws.**

    The portfolios and the assets used to go through `monthly_matrix`
    separately and were then paired across the two results. Both calls were
    over `context.days`, so the two month indexes agreed -- but nothing
    *checked* that. What the code checked was LENGTH: that a daily portfolio
    series was as long as the day vector, and that a monthly portfolio column
    was as long as the asset index. Equal length is not the same months. A
    series on another calendar of the same length would have been bucketed
    under these dates and correlated against the assets month by position, and
    every coefficient would have looked entirely reasonable.

    Building one matrix removes the pairing rather than guarding it. Every
    column here is bucketed by `calendar_months_of` over one `days` vector
    inside a single `monthly_matrix` call, so the month identity of column i
    is the same fact for all of them -- not an invariant two call sites have
    to keep agreeing about. It also drops one `calendar_months_of` pass per
    asset, since the assets are no longer bucketed twice per request.

    A daily series is admitted by its OWN dates, not by its length. One whose
    calendar differs is left out and the grid simply does not offer that row,
    which is the honest outcome: it is a series this analysis cannot place.
    """
    days = tuple(context.days)
    if not days:
        return MonthlyReturns(), (), ()

    daily: dict[str, Sequence[float]] = {}
    ordered: list[str] = []
    withheld: list[tuple[str, str]] = []

    def offer(key: str, series: Any) -> None:
        """Admit a daily portfolio series iff it is on THIS calendar."""
        if series is None or not getattr(series, "returns", None):
            return
        # **Date identity, not length.** This is the whole point of the
        # function. `tuple(...)` because a `PortfolioSeries` carries its days
        # as a tuple and a comparison against a list is False for every
        # calendar, including the right one.
        if tuple(getattr(series, "days", ())) != days:
            # **Said, not swallowed.** A row that simply disappears is
            # indistinguishable from one nobody asked for, and "this book has
            # no Optimized proposal" is a different statement from "its
            # history is on another calendar".
            withheld.append(
                (
                    key,
                    (
                        "its return series is on a different calendar from "
                        "this analysis, so its months cannot be paired with "
                        "the securities'."
                    ),
                )
            )
            return
        daily[key] = list(series.returns)
        ordered.append(key)

    provided = getattr(getattr(comparison, "provided", None), "series", None)
    offer(PROVIDED_KEY, provided)
    offer(OPTIMIZED_KEY, getattr(getattr(comparison, "optimized", None), "series", None))

    # **THE PROVIDED ROW SURVIVES A REFUSED OBJECTIVE.**
    #
    # `comparison` is None whenever the objective refuses, and Assets is
    # deliberately still drawn then -- the securities in this book and what
    # they did are not the objective's to withhold. Reading the Provided row
    # only from the comparison dropped it in exactly that case, while the
    # return decomposition below still fell back to the context's own series:
    # the same page would have disagreed with itself about whether a Provided
    # portfolio exists.
    #
    # `context.portfolio_returns` and NOT `context.series`: the pipeline
    # builds the former by looking each of THESE days up in the Phase 2
    # series, one value per day, and records a fatal diagnostic if any day is
    # missing -- so it is a column on this calendar by construction, and the
    # context refuses to exist if its length disagrees. The Phase 2 series
    # itself may sit on a wider calendar, which is why the remapping exists at
    # all and why offering it here would simply be refused by the guard above.
    if PROVIDED_KEY not in daily and context.portfolio_returns:
        daily[PROVIDED_KEY] = list(context.portfolio_returns)
        ordered.insert(0, PROVIDED_KEY)
        withheld[:] = [w for w in withheld if w[0] != PROVIDED_KEY]

    # **A ticker cannot be shadowed by a portfolio key.** Tickers are upper
    # case and these keys are not, so this cannot happen -- and if it ever
    # does, one series would overwrite the other in the column map and a
    # portfolio's returns would be drawn under a security's name. Compared
    # against the keys actually being merged rather than `context.tickers`,
    # because it is the merge that would collide.
    held = {t for t, column in context.asset_returns.items() if column}
    for key in [k for k in ordered if k in held]:
        withheld.append(
            (key, "a security in this analysis carries the same identifier.")
        )
    ordered = [k for k in ordered if k not in held]
    daily = {k: v for k, v in daily.items() if k not in held}

    for ticker, column in context.asset_returns.items():
        if column:
            daily[ticker] = list(column)

    if not daily:
        return MonthlyReturns(), (), tuple(withheld)
    return monthly_matrix(days, daily), tuple(ordered), tuple(withheld)


def _correlations(
    context: Any,
    monthly: MonthlyReturns,
    portfolio_keys: Sequence[str],
    names: Mapping[str, str],
    withheld: Sequence[tuple[str, str]] = (),
) -> CorrelationGrid:
    """Monthly correlations. Correlation, never covariance, never zero.

    **Every column comes from the one `MonthlyReturns` built by `_monthly`**,
    so column i of each is the same calendar month as a matter of how the
    object was constructed. There is no second index to reconcile against and
    no length comparison standing in for one.
    """
    spoken = {PROVIDED_KEY: "Provided Portfolio", OPTIMIZED_KEY: "Optimized Portfolio"}
    omitted = tuple(
        (spoken.get(key, names.get(key) or key), why) for key, why in withheld
    )
    if len(monthly) == 0:
        return CorrelationGrid(
            message=(
                "This analysis holds no month it can measure, so no monthly "
                "correlation is reported."
            ),
            omitted=omitted,
        )
    # **COMPLETE months only, which is what the caption claims.**
    #
    # `monthly_matrix` keeps the first and last buckets even when the window
    # opens mid-month, so a three-session edge month was being correlated
    # against a full one and counted in a total described as "complete". One
    # mask over one index, so every series keeps the same months as every
    # other -- by selection from a shared index rather than by agreement
    # between two of them.
    keep = [i for i, done in enumerate(monthly.complete) if done]
    if not keep:
        return CorrelationGrid(
            message="This analysis holds no complete month, so no monthly "
            "correlation can be measured.",
            omitted=omitted,
        )

    keys: list[str] = []
    labels: list[str] = []
    kinds: list[str] = []
    columns: dict[str, Sequence[float]] = {}

    for key in portfolio_keys:
        column = monthly.column(key)
        if not column:
            continue
        keys.append(key)
        labels.append(spoken.get(key, key))
        kinds.append("portfolio")
        columns[key] = [column[i] for i in keep]

    for ticker in context.tickers:
        column = monthly.column(ticker)
        if not column:
            continue
        keys.append(ticker)
        labels.append(names.get(ticker) or ticker)
        kinds.append("asset")
        columns[ticker] = [column[i] for i in keep]

    if len(keys) < 2:
        return CorrelationGrid(
            message="A correlation needs two series on one monthly calendar, "
            "and this analysis offers one.",
            omitted=omitted,
        )

    months = len(keep)
    # Mathematical availability only. `covariance_matrix` yields nothing below
    # two paired observations, which is where a Bessel-corrected variance stops
    # being defined -- not a policy, an arithmetic fact.
    covariance = risk_matrix.covariance_matrix(
        columns, keys, periods_per_year=MONTHS_PER_YEAR
    )
    if covariance is None:
        return CorrelationGrid(
            message=(
                f"A correlation needs at least two paired monthly "
                f"observations; this analysis holds {months}."
            ),
            omitted=omitted,
        )

    correlation = risk_matrix.correlation_matrix(covariance)
    # **Validity is measured on the CORRELATION, which is what this screen
    # shows.** `MatrixValidity.usable` is the same predicate `RiskState.usable`
    # asks -- symmetry, the spectrum, conditioning -- so the determination is
    # canonical. Running it on the covariance instead would judge a matrix
    # nobody is shown, and conditioning is scale-dependent: a Treasury-bill
    # sleeve beside equities spans enough orders of magnitude to trip the
    # condition limit on the covariance while the correlation it produces is
    # perfectly well behaved. Correlation is dimensionless, so that cannot
    # happen here.
    #
    # **Its NOTE is deliberately not forwarded.** `validity`'s wording is the
    # daily risk engine's: it names the most-collinear pair through
    # `_collided`, which at a short sample is an arbitrary choice among pairs
    # that are all near +/-1; it says that pair "moved almost identically"
    # even when the correlation is -1; it uses raw keys rather than the labels
    # this grid shows; and it closes on how risk is SPLIT between holdings,
    # which is a sentence about a decomposition this screen does not draw. A
    # true cause stated in the wrong words is still a wrong cause, so the
    # rank-deficiency case gets its own sentence from `rank_limited` below.
    checked = risk_matrix.validity(correlation)
    if not checked.usable:
        return CorrelationGrid(
            message=(
                "The monthly correlations over these series do not form a "
                "matrix that can be reported from -- its spectrum is not that "
                "of a correlation matrix -- so none is shown rather than one "
                "that would look settled."
            ),
            omitted=omitted,
        )

    # **`risk.pairs.measurable` is the one detector, and it is reused.**
    # A security that never moved carries a zero diagonal rather than a one,
    # and its whole row is meaningless -- drawn without a guard it becomes the
    # best diversifier in the book. The Stats screen already owns that rule;
    # a local copy of the threshold here would be a second definition of
    # "measurable" inside one product.
    # Indexed off the MATRIX'S OWN ticker tuple, not off `keys`. The two are
    # identical today -- `covariance_matrix` sets `names = tuple(tickers)` and
    # reorders nothing -- but `measurable` returns tickers from this matrix,
    # so resolving them against this matrix is correct whatever a future
    # builder does with the order. Reading `keys[i]` would make a reordering
    # mark the wrong series unmeasurable, silently and plausibly.
    ok = set(risk_pairs.measurable(correlation))
    named = correlation.tickers
    order = correlation.order
    cells: list[tuple[float | None, ...]] = []
    for i in range(order):
        row: list[float | None] = []
        for j in range(order):
            if named[i] not in ok or named[j] not in ok:
                row.append(None)
                continue
            row.append(_finite(correlation.cells[i][j]))
        cells.append(tuple(row))

    return CorrelationGrid(
        available=True,
        keys=tuple(keys),
        labels=tuple(labels),
        kinds=tuple(kinds),
        cells=tuple(cells),
        months=months,
        rank_limited=months <= len(keys),
        omitted=omitted,
        first_month=monthly.labels[keep[0]],
        last_month=monthly.labels[keep[-1]],
    )


def _return_decomposition(
    key: str,
    label: str,
    series: Any,
    names: Mapping[str, str],
    period: str,
) -> ReturnDecomposition:
    """One portfolio's return, split by the canonical linked contribution."""
    if series is None or not series.returns:
        return ReturnDecomposition(
            key=key,
            label=label,
            message="This portfolio has no return series in this analysis.",
            period=period,
        )
    result = contribution_of(series)
    total = _finite(result.portfolio_return)

    rows: list[ReturnRow] = []
    for entry in result.entries:
        value = _finite(entry.contribution)
        # **The share is a quotient, and a quotient by zero is not a zero.**
        # A portfolio that returned nothing over the window has no total for
        # a contribution to be a share OF, and a book whose return is a hair
        # either side of zero produces shares in the thousands of percent
        # that say nothing about the holding and everything about the
        # divisor. `MIN_SHARE_DENOMINATOR` covers both; the earlier
        # `total != 0.0` covered only the first while this comment claimed
        # both.
        share: float | None = None
        if (
            value is not None
            and total is not None
            and abs(total) >= MIN_SHARE_DENOMINATOR
        ):
            share = _finite(value / total)
        rows.append(
            ReturnRow(
                ticker=entry.ticker,
                name=names.get(entry.ticker),
                weight=_finite(entry.average_weight),
                asset_return=_finite(entry.own_return),
                contribution=value,
                share=share,
            )
        )
    return ReturnDecomposition(
        key=key,
        label=label,
        available=True,
        rows=tuple(rows),
        portfolio_return=total,
        total=_finite(result.total),
        residual=_finite(result.residual),
        linked=bool(result.linked),
        note=result.note,
        period=period,
    )


def _risk_decomposition(
    key: str, label: str, state: Any, names: Mapping[str, str]
) -> RiskBreakdown:
    """One portfolio's volatility, split by the canonical covariance-aware primitive."""
    if state is None:
        return RiskBreakdown(
            key=key, label=label, message="This analysis carries no risk model."
        )
    result = decompose(state)
    volatility = _metric(result.volatility)
    if volatility is None or not result.contributions:
        # Fails closed. No fallback to weight x volatility, no diagonal
        # substitute, no zero correlation: each of those answers a different
        # question confidently.
        return RiskBreakdown(
            key=key,
            label=label,
            message=result.note
            or "No covariance-aware risk decomposition is available for this "
            "portfolio.",
        )

    rows = tuple(
        RiskRow(
            ticker=item.ticker,
            name=names.get(item.ticker),
            weight=_finite(item.weight),
            marginal=_finite(item.marginal),
            component=_finite(item.component),
            share=_finite(item.share),
        )
        for item in result.contributions
    )
    return RiskBreakdown(
        key=key,
        label=label,
        available=True,
        rows=rows,
        volatility=volatility,
        undiversified=_metric(result.undiversified_volatility),
        residual=_finite(result.residual),
        reconciled=bool(result.reconciled),
        fragile=bool(getattr(result, "fragile", False)),
        note=str(getattr(result, "note", "") or ""),
    )


def _annual(
    context: Any, per_asset: Mapping[str, Mapping[str, PeriodReturn]]
) -> tuple[AnnualYear, ...]:
    """Annual asset returns, from the canonical calendar-year primitive.

    Built once, for every year the analysis reaches, so the selector picks
    between years this object already holds rather than asking for one. That
    is a statement about this function and not about the request: the chip is
    a link, and the request it issues re-runs the whole screen.
    """
    labels: list[str] = sorted({label for years in per_asset.values() for label in years})
    out: list[AnnualYear] = []
    for label in labels:
        values: dict[str, float] = {}
        missing: dict[str, str] = {}
        counts: dict[str, int] = {}
        complete = True
        for ticker in context.tickers:
            period = per_asset.get(ticker, {}).get(label)
            if period is None:
                # **No entry at all, rather than a zero.** A ticker absent
                # from `returns` draws no bar; a zero would draw a flat one
                # at the axis, which reads as a year this security went
                # nowhere rather than one it has no history for.
                missing[ticker] = f"No stored history for {label}."
                continue
            value = _finite(period.ret)
            if value is None:
                missing[ticker] = f"{label} could not be measured for this security."
                continue
            values[ticker] = value
            counts[ticker] = period.observations
            if not period.complete:
                complete = False
        out.append(
            AnnualYear(
                label=label,
                complete=complete,
                returns=values,
                missing=missing,
                observations=counts,
            )
        )
    return tuple(out)


def build(run: Any) -> AssetAnalytics:
    """The one Part-8 result, from one Strategies run.

    Everything is measured against `run.context` -- the analysis the proposal
    was solved in -- so nothing here can describe a different window, a
    different universe or a different covariance from the figures on the
    other four tabs.
    """
    context = getattr(run, "context", None)
    if context is None:
        return AssetAnalytics(message="This run carries no analysis to measure.")
    if not context.usable or not context.days or not context.assets:
        refusals = [d.message for d in context.refusals if d.message]
        return AssetAnalytics(
            message=refusals[0]
            if refusals
            else "This analysis has no usable asset history to report on.",
            context_hash=context.context_hash(),
        )

    names: dict[str, str] = {a.ticker: a.name for a in context.assets if a.name}
    comparison = getattr(run, "comparison", None)
    proposal = getattr(run, "proposal", None)

    # **Colour follows the security, decided from the PROVIDED book alone.**
    # Part 6's rule, and for its reason: ranking by a vector that changes when
    # the objective changes repaints every holding the moment somebody picks a
    # different method, and a reader comparing two renderings would be
    # comparing colours that mean different things on each.
    ranked = palette.rank(
        {a.ticker: abs(float(a.provided_weight or 0.0)) for a in context.assets}
    )
    tones = palette.security_tones(ranked)

    optimized_weights: list[float] | None = None
    if proposal is not None and getattr(proposal, "is_ok", False):
        held = {a.ticker: a.proposed_weight for a in proposal.allocations}
        optimized_weights = [float(held.get(t, 0.0)) for t in context.tickers]

    # **A MIS-SIZED COLUMN REFUSES THE WHOLE SURFACE, AND NAMES ITSELF.**
    #
    # The first version of this caught `monthly_matrix`'s length refusal and
    # rendered the correlation grid as unavailable, on the reasoning that one
    # section's fault should not cost the other five. That reasoning was
    # right and the code did not implement it: a column that is not the
    # length of the day vector goes on to reach `_assets`, `_calendar_years`
    # and `_annual`, every one of which pairs it with the calendar through
    # `zip` -- which truncates in silence. The catch would have replaced a
    # loud failure with a tidy sentence about correlations while the
    # per-security CAGRs, drawdowns and annual bars were quietly computed
    # against the wrong days.
    #
    # A column that does not match the calendar is not a correlation problem.
    # It makes every figure on this surface wrong, so the surface refuses, and
    # it says which security so somebody can go and look.
    ragged = sorted(
        ticker
        for ticker, column in context.asset_returns.items()
        if column and len(column) != len(context.days)
    )
    if ragged:
        return AssetAnalytics(
            message=(
                "These securities carry a different number of observations "
                "from this analysis's calendar, so nothing can be measured "
                "against it without pairing days that did not happen: "
                + ", ".join(ragged)
                + "."
            ),
            context_hash=context.context_hash(),
        )
    monthly, portfolio_keys, withheld = _monthly(context, comparison)
    # One calendar-year pass per security, read by Portfolio Assets and by the
    # annual bars. Both surfaces then quote the same `PeriodReturn` objects.
    years_by_asset = _calendar_years(context)
    performance, trailing_labels, trailing_absent = _performance(
        context, getattr(run, "reference", None) or {}
    )
    unreadable = bool(getattr(run, "reference_failed", False))

    # **The period every return contribution covers, named on the screen.**
    # It is the analysis window itself -- the one basis already established by
    # this context, and the only one under which the linked contributions
    # reconcile to a portfolio return the other tabs also report.
    window = ""
    if context.identity.window_start and context.identity.window_end:
        window = (
            f"{context.identity.window_start.isoformat()} to "
            f"{context.identity.window_end.isoformat()}"
        )
    period = f"the full analysis window, {window}" if window else "the full analysis window"

    decompositions: list[ReturnDecomposition] = []
    breakdowns: list[RiskBreakdown] = []

    provided_series = getattr(getattr(comparison, "provided", None), "series", None)
    if provided_series is None:
        provided_series = context.series
    decompositions.append(
        _return_decomposition(
            PROVIDED_KEY, "Provided Portfolio", provided_series, names, period
        )
    )
    breakdowns.append(
        _risk_decomposition(PROVIDED_KEY, "Provided Portfolio", context.state, names)
    )

    label = getattr(comparison, "objective_label", "") or "Optimized Portfolio"
    optimized_summary = getattr(comparison, "optimized", None)
    if optimized_summary is not None and optimized_weights is not None:
        decompositions.append(
            _return_decomposition(
                OPTIMIZED_KEY,
                optimized_summary.label or label,
                optimized_summary.series,
                names,
                period,
            )
        )
        # **The same covariance, by construction.** `with_weights` shares the
        # matrix rather than rebuilding it, so Provided and Optimized differ
        # in their weight vector and in nothing else.
        child = (
            context.state.with_weights(
                optimized_weights,
                cash_weight=float(getattr(proposal, "cash_weight", 0.0) or 0.0),
                derived_from="rc16_part8_optimized",
            )
            if context.state is not None
            else None
        )
        breakdowns.append(
            _risk_decomposition(
                OPTIMIZED_KEY, optimized_summary.label or label, child, names
            )
        )

    return AssetAnalytics(
        available=True,
        assets=_assets(context, tones, years_by_asset),
        performance=performance,
        trailing_labels=trailing_labels,
        trailing_absent=trailing_absent,
        correlations=_correlations(
            context, monthly, portfolio_keys, names, withheld
        ),
        returns=tuple(decompositions),
        risk=tuple(breakdowns),
        annual=_annual(context, years_by_asset),
        tones=tones,
        colours_repeat=palette.repeats(len(context.assets)),
        expense_note=EXPENSE_UNDISTINGUISHED,
        expense_unreadable=unreadable,
        context_hash=context.context_hash(),
        window_start=context.identity.window_start,
        window_end=context.identity.window_end,
        observations=context.identity.observations,
        objective_label=label,
    )
