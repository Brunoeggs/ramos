"""The complete historical reading of one optimisation. RC16 Part 7.

**This module adds no mathematics and runs no second analysis.** Every figure
on the Performance and Risk surfaces is read off the one
`OptimizationComparison` Part 5 already builds and the one
`OptimizationAnalysisContext` Part 1 froze, through primitives that were
already canonical before Part 7 existed:

    annual returns          analytics.metrics.calendar_years_of
    monthly returns         analytics.metrics.calendar_months_of
    the wealth path         analytics.series.wealth_index
    the underwater curve    analytics.metrics.drawdown_curve
    drawdown episodes       analytics.metrics.drawdown_episodes
    stress period dates     scenarios.registry.ALL_WINDOWS
    stress period figures   scenarios.windowed.replay_over

The only thing Part 7 contributed to that list is `calendar_years_of`, which
is an *extraction* of `calendar_years` so a security's own column can be
bucketed by the rule the portfolio's own annual figures already use -- exactly
as `calendar_months_of` was extracted in Part 1, and for the same reason.

---------------------------------------------------------------------------
ONE RESULT, SIX SURFACES
---------------------------------------------------------------------------

Annual Returns, Monthly Returns, the Drawdown Chart, the two drawdown tables
and the stress periods all read ONE `PortfolioHistory`. Built independently
they would agree today and diverge the first time one of them learned to
compound differently or chose its own window -- and a drawdown table that
disagrees with the drawdown chart above it is the specific failure this
arrangement exists to make unreachable.

---------------------------------------------------------------------------
PROVIDED AND OPTIMIZED SHARE ONE HISTORY
---------------------------------------------------------------------------

Both columns are evaluated over `RiskState.days` -- the same aligned calendar,
the same observations, the same missing-data rules -- because both come from
the same context. Nothing here re-optimises: the Optimized weights are the
proposal's, fixed, and every historical figure is what *those* weights would
have done. There is no rolling backtest, no per-year re-solve, and nothing in
this module writes.
"""

from __future__ import annotations

import math
from calendar import monthrange
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from ramos.analytics.metrics import (
    DrawdownEpisode,
    PeriodReturn,
    calendar_months_of,
    calendar_years_of,
    drawdown_curve,
    drawdown_episodes,
)
from ramos.portfolio.types import ConstructionMode, RebalancePolicy
from ramos.scenarios.registry import ALL_WINDOWS
from ramos.scenarios.types import HistoricalWindow
from ramos.scenarios.windowed import replay_over

#: How many monthly rows one page shows. The roadmap's figure, and a year of
#: them, so a page boundary falls where a reader already expects one.
MONTHS_PER_PAGE = 12


@dataclass(frozen=True, slots=True)
class PeriodBalance:
    """One calendar period's return and the balance it ended on.

    The balance is read from the canonical wealth path at that period's last
    session -- never compounded from the rounded percentage beside it, which is
    how a table comes to disagree with its own chart by a few dollars a year.
    """

    period: PeriodReturn
    balance: float | None = None

    @property
    def label(self) -> str:
        return self.period.label

    @property
    def complete(self) -> bool:
        return self.period.complete


@dataclass(frozen=True, slots=True)
class SeriesHistory:
    """One portfolio's complete history: returns, wealth, drawdowns."""

    key: str
    label: str
    days: tuple[date, ...] = ()
    returns: tuple[float, ...] = ()
    #: The canonical wealth path from `start_balance`, full precision.
    wealth: tuple[float, ...] = ()
    #: Underwater curve against the running peak, one value per session.
    underwater: tuple[float, ...] = ()
    years: tuple[PeriodBalance, ...] = ()
    months: tuple[PeriodBalance, ...] = ()
    #: Deepest first, as `drawdown_episodes` returns them.
    episodes: tuple[DrawdownEpisode, ...] = ()
    #: **Whether the episode list is an ANSWER or an absence.**
    #:
    #: `drawdown_episodes` returns an empty list for two entirely different
    #: things: a portfolio that never fell below a previous peak, and a curve
    #: it could not read because a value in it is not a number. Without this
    #: flag the screen said "never fell below a previous peak -- that is a
    #: reading, not a gap" about the second case, which is the most confident
    #: possible wrong answer a drawdown table can give.
    episodes_available: bool = True

    def year(self, label: str) -> PeriodBalance | None:
        return next((p for p in self.years if p.label == label), None)

    def month(self, label: str) -> PeriodBalance | None:
        return next((p for p in self.months if p.label == label), None)


@dataclass(frozen=True, slots=True)
class AssetHistory:
    """One security's own annual and monthly returns, on the shared calendar.

    From `RiskState.columns` -- the very matrix the covariance and every
    optimisation were built on -- so an asset column in this table and the same
    asset's weight in the proposal describe one history. Nothing is fetched
    per cell and no second price query is issued.
    """

    ticker: str
    name: str | None = None
    years: Mapping[str, PeriodReturn] = field(default_factory=dict)
    months: Mapping[str, PeriodReturn] = field(default_factory=dict)
    #: False when this security's column is missing from the risk state or is
    #: not the same length as its calendar. That is a fault in the analysis
    #: rather than a gap in the security's history, and the two must not be
    #: reported with the same sentence.
    aligned: bool = True


@dataclass(frozen=True, slots=True)
class StressColumn:
    """What one portfolio did over one stress window.

    **Two readings, two names.** A window's cumulative total return and its
    worst peak-to-trough fall are different quantities and are never merged
    into one "performance" figure -- the roadmap calls that out and this
    codebase has shipped the confusion before.
    """

    key: str
    label: str
    cumulative_return: float | None = None
    max_drawdown: float | None = None
    #: Why this portfolio has no figures for this period. A column that could
    #: not be replayed keeps its POSITION in the row -- dropping it shifted
    #: every later cell one place left, so the surviving portfolio's numbers
    #: appeared under the other one's heading.
    note: str = ""


@dataclass(frozen=True, slots=True)
class StressReading:
    """One historical window, as this analysis can see it."""

    window: HistoricalWindow
    #: Does the analysis window span the whole stress window?
    complete: bool = False
    available: bool = False
    sessions: int = 0
    effective_start: date | None = None
    effective_end: date | None = None
    columns: tuple[StressColumn, ...] = ()
    note: str = ""


@dataclass(frozen=True, slots=True)
class PortfolioHistory:
    """The one Part-7 result. Six surfaces read it; none recomputes it."""

    available: bool = False
    message: str = ""
    columns: tuple[SeriesHistory, ...] = ()
    assets: tuple[AssetHistory, ...] = ()
    #: Every calendar label either column touches, ascending.
    year_labels: tuple[str, ...] = ()
    month_labels: tuple[str, ...] = ()
    stress: tuple[StressReading, ...] = ()
    start_balance: float = 0.0
    objective_label: str = ""
    analysis_start: date | None = None
    analysis_end: date | None = None
    observations: int = 0
    #: The stamp of the analysis every figure above was read from.
    context_hash: str = ""
    #: How this book expresses its position sizes.
    #:
    #: It decides one sentence on the stress table and nothing else. A replay
    #: of a SHARE-QUANTITY book re-values its quantities at the period's own
    #: first priced session, while this surface replays one weight vector --
    #: because the thing beside it is a proposal, which has no quantities to
    #: re-value. For a weight model the two are the same vector and the
    #: figures agree exactly; for shares they are answering slightly
    #: different questions, and the screen says so rather than implying an
    #: equivalence that does not hold there.
    construction_mode: str = ""

    @property
    def weights_are_canonical(self) -> bool:
        """True when a replay here and on Scenarios start from one vector."""
        return self.construction_mode == ConstructionMode.WEIGHT_MODEL.value

    def column(self, key: str) -> SeriesHistory | None:
        """By KEY, never by position.

        A column with no return series is skipped when this is built, so
        position 0 is not necessarily the provided book -- and `columns[0]`
        would then hand the optimised one back under the provided one's name
        while `drawdowns(history, "provided")` found nothing.
        """
        return next((c for c in self.columns if c.key == key), None)

    @property
    def provided(self) -> SeriesHistory | None:
        return self.column("provided")

    @property
    def optimized(self) -> SeriesHistory | None:
        return self.column("optimized")

    @property
    def pages(self) -> int:
        """How many monthly pages there are. At least one, even when empty."""
        if not self.month_labels:
            return 1
        return max(
            1,
            (len(self.month_labels) + MONTHS_PER_PAGE - 1) // MONTHS_PER_PAGE,
        )

    def month_page(self, page: int) -> tuple[str, ...]:
        """The month labels on one page, newest page last.

        **A slice of an already-built result, and nothing more.** Paging does
        not re-read a price, re-run an optimisation, rebuild a wealth path or
        change which portfolios are being compared: the months were bucketed
        once when this object was built, and a page is a window onto that list.
        """
        if not self.month_labels:
            return ()
        index = min(max(int(page), 1), self.pages)
        start = (index - 1) * MONTHS_PER_PAGE
        return self.month_labels[start : start + MONTHS_PER_PAGE]


def _policy(name: str) -> RebalancePolicy:
    """The portfolio's own rebalancing convention, or the engine's default.

    Mirrors `pipeline.optimize._rebalance`, which resolves the same string for
    the comparison this history is read from -- so a window replay and the
    series beside it cannot disagree about how often the book rebalances.
    """
    try:
        return RebalancePolicy(name)
    except ValueError:
        return RebalancePolicy.QUARTERLY


def _balances(
    periods: Sequence[PeriodReturn],
    days: Sequence[date],
    wealth: Sequence[float],
) -> tuple[PeriodBalance, ...]:
    """Pair each period with the wealth it ended on.

    Read off the canonical path at that period's last session rather than
    compounded from the percentages in the column beside it: a balance built
    from displayed figures inherits their rounding, and the error accumulates
    down the table.
    """
    at = {day: i for i, day in enumerate(days)}
    out: list[PeriodBalance] = []
    for period in periods:
        index = at.get(period.end)
        level = (
            wealth[index]
            if index is not None and index < len(wealth)
            else None
        )
        out.append(
            PeriodBalance(
                period, level if level is not None and math.isfinite(level) else None
            )
        )
    return tuple(out)


def _mark_month_edges(
    months: Sequence[PeriodReturn], days: Sequence[date]
) -> list[PeriodReturn]:
    """Mark the first and last months partial when the window starts mid-month.

    `calendar_months_of` leaves `complete` at its default, which is right for
    the Analytics screen's own monthly table and wrong here: the annual table
    one section up marks a partial year, so an unmarked "January" built from
    nine sessions reads as a full month beside it.

    The rule is `calendar_years_of`'s own, at month grain -- a full month's
    first session is within the first few days and its last within the last
    few -- and it is applied ONLY to the two edge months, because a month in
    the middle of a continuous window is complete by construction and a
    holiday-shortened one is still a whole month.
    """
    if not months or not days:
        return list(months)
    out = list(months)
    for index in (0, len(out) - 1):
        period = out[index]
        year, month = period.start.year, period.start.month
        last_day = monthrange(year, month)[1]
        complete = (
            period.start <= date(year, month, 4)
            and period.end >= date(year, month, max(1, last_day - 3))
        )
        if not complete:
            out[index] = PeriodReturn(
                period.label,
                period.start,
                period.end,
                period.ret,
                period.observations,
                False,
            )
    return out


def _series_history(
    key: str,
    label: str,
    days: Sequence[date],
    returns: Sequence[float],
    wealth: Sequence[float],
) -> SeriesHistory:
    """One column, bucketed and measured by the canonical primitives."""
    _path, curve = drawdown_curve(list(returns))
    readable = all(math.isfinite(value) for value in curve)
    years = calendar_years_of(days, returns)
    months = _mark_month_edges(calendar_months_of(days, returns), days)
    return SeriesHistory(
        key=key,
        label=label,
        days=tuple(days),
        returns=tuple(returns),
        wealth=tuple(wealth),
        underwater=tuple(curve),
        years=_balances(years, days, wealth),
        months=_balances(months, days, wealth),
        episodes=(
            tuple(drawdown_episodes(list(days), curve)) if readable else ()
        ),
        episodes_available=readable,
    )


def _stress(
    windows: Sequence[HistoricalWindow],
    columns: Sequence[SeriesHistory],
    days: Sequence[date],
    asset_returns: Mapping[str, Sequence[float]],
    weights: Mapping[str, Mapping[str, float]],
    policy: RebalancePolicy,
) -> tuple[StressReading, ...]:
    """Each registry window, through the SAME replay the Scenarios screen uses.

    **Not a slice of this analysis's own path, which is what this used to be.**
    That produced plausible numbers that disagreed with the Scenarios screen
    for a period of the same name, for two reasons now fixed in one place --
    `scenarios.windowed.replay_over` holds both:

      - the opening session is the base every later return is measured
        against, not a return, so the move INTO the period is excluded;
      - the weights entering the period are the portfolio's stated weights
        drifting from the window's own start, not whatever drift had
        accumulated since the analysis began.

    The dates are the scenario registry's and nothing else's. No window is
    invented here, none is looked up, and none comes from general knowledge of
    when a crisis ran -- the rationale for each is recorded beside it, and two
    registries that disagree by a fortnight are two different scenarios.

    What this still does NOT do is call `pipeline.scenarios.replay`: that
    function takes a connection and a portfolio id, and the Optimized column
    is a PROPOSAL that exists only inside the request, on a surface whose
    database session is already closed. The two surfaces share the arithmetic
    instead, which is the thing that has to agree.
    """
    if not columns or not days:
        return ()
    first, last = days[0], days[-1]

    out: list[StressReading] = []
    for window in windows:
        # **ONE READING PER PORTFOLIO, ALWAYS.** The header carries two
        # columns per portfolio; emitting a row with fewer put the surviving
        # portfolio's figures under the missing one's heading. A column that
        # could not be replayed takes its place with its own reason instead.
        readings: list[StressColumn] = []
        note = ""
        available = False
        sessions = 0
        effective_start: date | None = None
        effective_end: date | None = None
        for column in columns:
            reading = replay_over(
                window,
                days,
                asset_returns,
                weights.get(column.key) or {},
                policy=policy,
            )
            readings.append(
                StressColumn(
                    key=column.key,
                    label=column.label,
                    cumulative_return=reading.cumulative_return,
                    max_drawdown=reading.max_drawdown,
                    note="" if reading.available else reading.note,
                )
            )
            if not reading.available:
                note = note or reading.note
                continue
            available = True
            sessions = max(sessions, reading.sessions)
            effective_start = reading.effective_start
            effective_end = reading.effective_end

        if not available:
            out.append(
                StressReading(
                    window=window,
                    note=note
                    or (
                        f"This analysis covers {first.isoformat()} to "
                        f"{last.isoformat()}, which does not reach this "
                        "period."
                    ),
                )
            )
            continue

        # **Coverage is judged against the analysis calendar's ENDS.**
        # Comparing the slice's own first and last sessions would demand a
        # session on exactly the window's boundary dates, so one security
        # missing one bar marked a fully covered window partial.
        complete = first <= window.start and last >= window.end
        out.append(
            StressReading(
                window=window,
                complete=complete,
                available=True,
                sessions=sessions,
                effective_start=effective_start,
                effective_end=effective_end,
                columns=tuple(readings),
                note=(
                    ""
                    if complete
                    else "The analysis window covers only part of this "
                    "period; the figures are for the dates shown, not the "
                    "whole period."
                ),
            )
        )
    return tuple(out)


def build(run: Any) -> PortfolioHistory:
    """The complete historical reading of one `StrategyRun`.

    Takes the run rather than a context plus a proposal, because the run is
    what guarantees the two agree: `pipeline.optimize.complete` has already
    checked that the comparison, the proposal and the context carry one stamp,
    and this reads what that check passed.
    """
    comparison = getattr(run, "comparison", None)
    context = getattr(run, "context", None)
    if comparison is None or context is None or not comparison.columns:
        return PortfolioHistory(
            message=(
                "There is no completed analysis to report history for. An "
                "optimisation has to succeed before its history can be read."
            )
        )

    columns: list[SeriesHistory] = []
    # The stated weight vector behind each column, which is what a window
    # replay starts from. `PortfolioPerformanceSummary.weights` is the vector
    # the comparison measured that column with, so this cannot drift from the
    # history drawn beside it.
    weights: dict[str, dict[str, float]] = {}
    for index, column in enumerate(comparison.columns):
        series = getattr(column, "series", None)
        wealth = tuple(getattr(column, "wealth", ()) or ())
        if series is None or not series.days or not wealth:
            # **A column with no series is skipped, never zero-filled.** A flat
            # line at the starting balance is indistinguishable from a
            # portfolio that went nowhere.
            continue
        key = "provided" if index == 0 else "optimized"
        held = tuple(getattr(column, "weights", ()) or ())
        if len(held) == len(context.tickers):
            weights[key] = {
                ticker: float(value)
                for ticker, value in zip(context.tickers, held)
            }
        columns.append(
            _series_history(
                key,
                str(getattr(column, "label", "") or ""),
                series.days,
                series.returns,
                wealth,
            )
        )

    if not columns:
        return PortfolioHistory(
            message=(
                "No portfolio in this analysis has a return series to read a "
                "history from."
            )
        )

    # Asset columns off the context's own aligned matrix. One pass per
    # security, not one query per cell.
    names = {a.ticker: a.name for a in context.assets if getattr(a, "name", None)}
    days = context.days
    assets: list[AssetHistory] = []
    for ticker in context.tickers:
        column = context.asset_returns.get(ticker)
        if not column or len(column) != len(days):
            # **Not "no history for this window".** Every column on a
            # `RiskState` is aligned to the same `days` by construction, so a
            # missing or short one is an integrity fault in the context rather
            # than a fact about the security -- and a cell that blames the
            # security for it sends a reader to look at the wrong thing.
            assets.append(
                AssetHistory(
                    ticker=ticker,
                    name=names.get(ticker),
                    aligned=False,
                )
            )
            continue
        assets.append(
            AssetHistory(
                ticker=ticker,
                name=names.get(ticker),
                years={p.label: p for p in calendar_years_of(days, column)},
                months={p.label: p for p in calendar_months_of(days, column)},
            )
        )

    year_labels: list[str] = []
    month_labels: list[str] = []
    for column in columns:
        for period in column.years:
            if period.label not in year_labels:
                year_labels.append(period.label)
        for period in column.months:
            if period.label not in month_labels:
                month_labels.append(period.label)

    return PortfolioHistory(
        available=True,
        columns=tuple(columns),
        assets=tuple(assets),
        year_labels=tuple(sorted(year_labels)),
        month_labels=tuple(sorted(month_labels)),
        stress=_stress(
            ALL_WINDOWS,
            columns,
            days,
            context.asset_returns,
            weights,
            # The portfolio's OWN policy, which is what
            # `pipeline.scenarios.replay` uses for the same book. A different
            # policy here would be a different replay wearing the same name.
            _policy(context.identity.rebalance_policy),
        ),
        start_balance=float(comparison.columns[0].start_balance),
        objective_label=str(comparison.objective_label or ""),
        analysis_start=comparison.analysis_start,
        analysis_end=comparison.analysis_end,
        observations=int(comparison.observations or 0),
        context_hash=str(comparison.context_hash or ""),
        construction_mode=str(context.identity.construction_mode or ""),
    )
