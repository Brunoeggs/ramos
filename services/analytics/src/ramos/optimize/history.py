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
    a window's return       analytics.stats.compound
    stress period dates     scenarios.registry.ALL_WINDOWS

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
from ramos.analytics.stats import compound
from ramos.scenarios.registry import ALL_WINDOWS
from ramos.scenarios.types import HistoricalWindow

#: How many monthly rows one page shows. The roadmap's figure, and a year of
#: them, so a page boundary falls where a reader already expects one.
MONTHS_PER_PAGE = 12

#: The fewest sessions a stress window must contribute before a reading is
#: offered for it. Below this the "return over the window" is a handful of days
#: wearing a crisis's name, which is worse than saying the history does not
#: reach.
MIN_STRESS_SESSIONS = 10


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
) -> tuple[StressReading, ...]:
    """Each registry window, measured over the analysis's own calendar.

    **The dates are the scenario registry's and nothing else's.** No window is
    invented here, none is looked up, and none is taken from general knowledge
    of when a crisis ran -- `scenarios.registry` is where those dates live, the
    rationale for each is recorded beside it, and two registries that disagree
    by a fortnight are two different scenarios.

    What this does NOT do is call `pipeline.scenarios.replay`. That function
    loads a portfolio and its prices from the database and would, per window
    per portfolio, re-read history the optimisation context already holds --
    and would measure it over a window of its own choosing rather than over the
    one every other figure on these pages uses. The canonical daily series is
    already in hand; a stress window is a slice of it.

    **Coverage is reported, never assumed.** A window the analysis reaches only
    part of says so with the dates it actually covers, and one it does not
    reach at all is unavailable rather than measured over whatever happens to
    overlap. A portfolio of recently-listed funds genuinely cannot be replayed
    over 2008, and saying so is the answer.
    """
    if not columns or not columns[0].days:
        return ()
    calendar = columns[0].days
    first, last = calendar[0], calendar[-1]

    out: list[StressReading] = []
    for window in windows:
        span = [i for i, d in enumerate(calendar) if window.start <= d <= window.end]
        if len(span) < MIN_STRESS_SESSIONS:
            out.append(
                StressReading(
                    window=window,
                    note=(
                        "This analysis covers "
                        f"{first.isoformat()} to {last.isoformat()}, which "
                        "does not reach this period."
                        if not span
                        else f"Only {len(span)} session(s) of this period fall "
                        "inside the analysis window, too few to measure it."
                    ),
                )
            )
            continue

        lo, hi = span[0], span[-1]
        # **Against the calendar's ENDS, not against the slice's.**
        # `calendar[lo]` is the first session at or AFTER the window opens, so
        # comparing it to `window.start` demanded a session on exactly that
        # date -- and the calendar is the intersection across every holding, so
        # one security missing one bar marked a fully-covered window partial.
        # Measured: a window wholly inside the analysis reported "covers only
        # part of this period".
        complete = first <= window.start and last >= window.end
        # **Partial coverage is partial, and the dates say so.** A window the
        # analysis enters half way through produces a real number over a real
        # sub-period; presenting it under the full period's name would be the
        # fabrication this whole section is written to avoid.
        readings: list[StressColumn] = []
        for column in columns:
            sliced = list(column.returns[lo : hi + 1])
            _w, curve = drawdown_curve(sliced)
            total = compound(sliced)
            trough = min(curve) if curve else None
            readings.append(
                StressColumn(
                    key=column.key,
                    label=column.label,
                    cumulative_return=total if total is not None and math.isfinite(total) else None,
                    max_drawdown=trough if trough is not None and math.isfinite(trough) else None,
                )
            )
        out.append(
            StressReading(
                window=window,
                complete=complete,
                available=True,
                sessions=len(span),
                effective_start=calendar[lo],
                effective_end=calendar[hi],
                columns=tuple(readings),
                note=(
                    ""
                    if complete
                    else "The analysis window covers only part of this period; "
                    "the figures are for the dates shown, not the whole period."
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
    for index, column in enumerate(comparison.columns):
        series = getattr(column, "series", None)
        wealth = tuple(getattr(column, "wealth", ()) or ())
        if series is None or not series.days or not wealth:
            # **A column with no series is skipped, never zero-filled.** A flat
            # line at the starting balance is indistinguishable from a
            # portfolio that went nowhere.
            continue
        columns.append(
            _series_history(
                "provided" if index == 0 else "optimized",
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
        stress=_stress(ALL_WINDOWS, columns),
        start_balance=float(comparison.columns[0].start_balance),
        objective_label=str(comparison.objective_label or ""),
        analysis_start=comparison.analysis_start,
        analysis_end=comparison.analysis_end,
        observations=int(comparison.observations or 0),
        context_hash=str(comparison.context_hash or ""),
    )
