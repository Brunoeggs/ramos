"""The metric families, every one a pure function of the canonical series.

Return, risk, drawdown, risk-adjusted, concentration and contribution all take
the same `PortfolioSeries` and read it. None of them rebuilds portfolio history,
which is the property that makes the numbers on one screen consistent with the
numbers on another.

Insufficient history is a first-class answer here, not an exception and not a
zero. The thresholds are stated once, at the top, because a metric that quietly
annualizes three weeks of data into a CAGR is worse than one that declines to.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from ramos.analytics.series import wealth_index
from ramos.analytics.stats import (
    annualize_return,
    annualize_volatility,
    compound,
    downside_deviation,
    excess_kurtosis,
    mean,
    percentile,
    skewness,
    stdev,
)
from ramos.analytics.types import Metric, MetricStatus, PortfolioSeries, finite

#: A compounded growth rate needs at least a year of history before annualizing
#: it says anything. Below this the cumulative return is still reported — it is a
#: fact — but the CAGR is withheld rather than extrapolated from a few weeks.
MIN_DAYS_FOR_ANNUALIZED_RETURN = 252

#: A standard deviation of fewer than about a month of observations is dominated
#: by whichever few days happened to be in it.
MIN_DAYS_FOR_VOLATILITY = 20

#: A ratio is a quotient of two noisy estimates, so it needs more than either.
MIN_DAYS_FOR_RATIO = 60

#: A tail percentile cannot be read off fewer observations than the tail itself.
MIN_DAYS_FOR_TAIL = 100


def _short(key: str, have: int, need: int, what: str, unit: str = "fraction") -> Metric:
    return Metric.absent(
        key,
        MetricStatus.INSUFFICIENT_HISTORY,
        f"Needs at least {need} trading days to be meaningful; this window has "
        f"{have}. {what}",
        unit=unit,
    )


# ============================================================ period grouping


@dataclass(frozen=True, slots=True)
class PeriodReturn:
    """One calendar period's compounded return.

    `complete` marks a period the window only partly covers. A 2026 return read
    off eight months is a real number and a misleading one to put in a
    calendar-year column without saying so.
    """

    label: str
    start: date
    end: date
    ret: float
    observations: int
    complete: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "return": self.ret,
            "observations": self.observations,
            "complete": self.complete,
        }


def _group(
    days: Sequence[date], returns: Sequence[float], key, label
) -> list[PeriodReturn]:
    if not days:
        return []
    out: list[PeriodReturn] = []
    bucket: list[float] = []
    first = days[0]
    last = days[0]
    current = key(days[0])
    for d, r in zip(days, returns):
        if key(d) != current:
            out.append(
                PeriodReturn(label(current), first, last, compound(bucket), len(bucket))
            )
            bucket, first, current = [], d, key(d)
        bucket.append(r)
        last = d
    out.append(PeriodReturn(label(current), first, last, compound(bucket), len(bucket)))
    return out


def calendar_years_of(
    days: Sequence[date], returns: Sequence[float]
) -> list[PeriodReturn]:
    """The calendar-year convention, over any aligned day/return pair.

    Extracted from `calendar_years` for exactly the reason `calendar_months_of`
    was extracted from `calendar_months`: a *column* -- one security's own
    returns, a proposed portfolio's -- must be bucketed and marked complete by
    the rule the portfolio's own annual figures already use. A second grouping
    written somewhere else is how an annual table and the summary above it come
    to disagree about whether 2026 is a full year.
    """
    grouped = _group(days, returns, lambda d: d.year, lambda y: str(y))
    if not grouped:
        return []
    out = []
    for period in grouped:
        year = int(period.label)
        # A full year's first session is 2 or 3 January and its last is 30 or 31
        # December; the exchange is never shut for weeks. The old grace of a whole
        # month let a window starting on 22 January — missing about fifteen
        # sessions, six percent of the year — report as a complete calendar year.
        complete = period.start <= date(year, 1, 8) and period.end >= date(year, 12, 24)
        out.append(
            PeriodReturn(
                period.label,
                period.start,
                period.end,
                period.ret,
                period.observations,
                complete,
            )
        )
    return out


def calendar_years(series: PortfolioSeries) -> list[PeriodReturn]:
    """Per-year compounded returns, with partial years marked as partial.

    A year is complete when the window covers both its first and its last day —
    which for the first and last year of an analysis it usually does not.
    """
    return calendar_years_of(series.days, series.returns)


def calendar_months_of(
    days: Sequence[date], returns: Sequence[float]
) -> list[PeriodReturn]:
    """The calendar-month convention, over any aligned day/return pair.

    Extracted from `calendar_months` so that a *column* -- one security's own
    returns, a benchmark's, a proposed portfolio's -- is bucketed by exactly the
    rule the portfolio's own monthly figures already use. A second grouping
    written somewhere else is how a monthly table and a monthly chart come to
    disagree about which return belongs to March.

    A month's return is the compounded product of the daily returns falling in
    that calendar month: a calendar-month total return read off the canonical
    daily series, not a month-end-to-month-end price change, which would be a
    different number for any holding that did not trade on both ends.
    """
    return _group(
        days,
        returns,
        lambda d: (d.year, d.month),
        lambda k: f"{k[0]}-{k[1]:02d}",
    )


def calendar_months(series: PortfolioSeries) -> list[PeriodReturn]:
    return calendar_months_of(series.days, series.returns)


# ============================================================ return family


@dataclass(frozen=True, slots=True)
class ReturnMetrics:
    cumulative: Metric
    annualized: Metric
    best_day: Metric
    worst_day: Metric
    best_month: Metric
    worst_month: Metric
    positive_days: Metric
    best_day_on: date | None = None
    worst_day_on: date | None = None
    best_month_label: str = ""
    worst_month_label: str = ""
    years: list[PeriodReturn] = field(default_factory=list)
    months: list[PeriodReturn] = field(default_factory=list)

    def all(self) -> tuple[Metric, ...]:
        return (
            self.cumulative,
            self.annualized,
            self.best_day,
            self.worst_day,
            self.best_month,
            self.worst_month,
            self.positive_days,
        )


def return_metrics(
    series: PortfolioSeries, *, trading_days_per_year: int = 252
) -> ReturnMetrics:
    """Growth, and the shape of the days that produced it."""
    n = len(series)
    returns = series.returns

    if n == 0:
        blank = lambda key, unit="fraction": Metric.absent(  # noqa: E731
            key, MetricStatus.INSUFFICIENT_HISTORY, "No overlapping history.", unit=unit
        )
        return ReturnMetrics(
            blank("cumulative_return"),
            blank("annualized_return"),
            blank("best_day"),
            blank("worst_day"),
            blank("best_month"),
            blank("worst_month"),
            blank("positive_days", "fraction"),
        )

    total = compound(returns)
    cumulative = Metric.of(
        "cumulative_return",
        total,
        note="Compounded daily returns over the whole window.",
    )

    if n < MIN_DAYS_FOR_ANNUALIZED_RETURN:
        annualized = _short(
            "annualized_return",
            n,
            MIN_DAYS_FOR_ANNUALIZED_RETURN,
            "Annualizing a shorter window projects a few weeks onto a year.",
        )
    elif 1.0 + total <= 0.0:
        annualized = Metric.absent(
            "annualized_return",
            MetricStatus.NOT_APPLICABLE,
            "The portfolio lost its entire value, so there is no growth rate to state.",
        )
    else:
        annualized = Metric.of(
            "annualized_return",
            (1.0 + total) ** (trading_days_per_year / n) - 1.0,
            note=(
                f"Compound annual growth over {n} trading days, at "
                f"{trading_days_per_year} days per year."
            ),
        )

    best_i = max(range(n), key=lambda i: returns[i])
    worst_i = min(range(n), key=lambda i: returns[i])

    months = calendar_months(series)
    best_m = max(months, key=lambda p: p.ret) if months else None
    worst_m = min(months, key=lambda p: p.ret) if months else None

    positive = sum(1 for r in returns if r > 0.0)

    return ReturnMetrics(
        cumulative=cumulative,
        annualized=annualized,
        best_day=Metric.of(
            "best_day", returns[best_i], note=f"On {series.days[best_i].isoformat()}."
        ),
        worst_day=Metric.of(
            "worst_day", returns[worst_i], note=f"On {series.days[worst_i].isoformat()}."
        ),
        best_month=(
            Metric.of("best_month", best_m.ret, note=f"{best_m.label}.")
            if best_m
            else Metric.absent(
                "best_month", MetricStatus.INSUFFICIENT_HISTORY, "No complete month."
            )
        ),
        worst_month=(
            Metric.of("worst_month", worst_m.ret, note=f"{worst_m.label}.")
            if worst_m
            else Metric.absent(
                "worst_month", MetricStatus.INSUFFICIENT_HISTORY, "No complete month."
            )
        ),
        positive_days=Metric.of(
            "positive_days",
            positive / n,
            note=f"{positive} of {n} trading days closed above zero.",
        ),
        best_day_on=series.days[best_i],
        worst_day_on=series.days[worst_i],
        best_month_label=best_m.label if best_m else "",
        worst_month_label=worst_m.label if worst_m else "",
        years=calendar_years(series),
        months=months,
    )


# ============================================================ risk family


@dataclass(frozen=True, slots=True)
class RiskMetrics:
    volatility: Metric
    downside: Metric
    var_95: Metric
    var_99: Metric
    cvar_95: Metric
    cvar_99: Metric
    skew: Metric
    kurtosis: Metric

    def all(self) -> tuple[Metric, ...]:
        return (
            self.volatility,
            self.downside,
            self.var_95,
            self.var_99,
            self.cvar_95,
            self.cvar_99,
            self.skew,
            self.kurtosis,
        )


def _historical_var(returns: Sequence[float], confidence: float) -> float | None:
    """Loss at the given confidence, as a positive number.

    Reported positive because "value at risk is 2.1%" means a loss of 2.1%, and a
    risk table full of negative numbers next to a negative drawdown reads as
    arithmetic rather than as danger.
    """
    cut = percentile(returns, 1.0 - confidence)
    return None if cut is None else -cut


def cvar_tail(
    returns: Sequence[float], confidence: float
) -> tuple[float, ...] | None:
    """The losing tail itself, at one confidence level.

    **THE ONE TAIL SELECTOR.** Split out of `historical_cvar` in RC16 Part 3
    because the CVaR *objective* needs the tail's membership and not only its
    mean: the subgradient of a historical CVaR at `w` is the negative mean of
    each asset's returns over exactly these days. A solver that re-derived
    them with its own percentile and its own comparison would be a second
    definition of expected shortfall, and the first time the two disagreed the
    Risk screen and the optimiser would be describing different tails under
    one word.

    `percentile` interpolates, so the cut is at or above the sample minimum
    and the tail is never empty for a non-empty sample. The comparison is
    `<=`, which is what makes a tie widen the tail rather than split it.
    """
    if not returns:
        return None
    cut = percentile(returns, 1.0 - confidence)
    if cut is None:
        return None
    tail = tuple(r for r in returns if r <= cut)
    return tail or None


def historical_cvar(returns: Sequence[float], confidence: float) -> float | None:
    """Mean of the losses beyond VaR. Positive, for the same reason.

    Periodic, in whatever period the returns are in -- **never annualized**.
    An expected shortfall does not scale by the square root of time the way a
    standard deviation does, and the Risk screen reports this figure daily.
    """
    tail = cvar_tail(returns, confidence)
    if tail is None:
        return None
    average = mean(tail)
    return None if average is None else -average


#: Kept because this module's own two call sites and any reader's grep know it
#: by this name. It is the public function, not a second implementation.
_historical_cvar = historical_cvar


def risk_metrics(
    series: PortfolioSeries, *, trading_days_per_year: int = 252
) -> RiskMetrics:
    """Dispersion and tail shape of the canonical series."""
    returns = series.returns
    n = len(returns)

    if n < MIN_DAYS_FOR_VOLATILITY:
        vol = _short(
            "volatility",
            n,
            MIN_DAYS_FOR_VOLATILITY,
            "A standard deviation of fewer observations is dominated by which days "
            "happened to fall inside the window.",
        )
        down = _short(
            "downside_deviation",
            n,
            MIN_DAYS_FOR_VOLATILITY,
            "Too few observations to describe the shape of the losses.",
        )
    else:
        sigma = stdev(returns)
        vol = Metric.of(
            "volatility",
            None if sigma is None else annualize_volatility(sigma, trading_days_per_year),
            note=(
                f"Sample standard deviation of {n} daily returns, scaled by the "
                f"square root of {trading_days_per_year}."
            ),
        )
        semi = downside_deviation(returns, 0.0)
        down = Metric.of(
            "downside_deviation",
            None if semi is None else annualize_volatility(semi, trading_days_per_year),
            note="Volatility of returns below zero, annualized. Gains are not risk.",
        )

    if n < MIN_DAYS_FOR_TAIL:
        tail_note = (
            "A tail percentile cannot be read off fewer observations than the tail."
        )
        var_95 = _short("var_95", n, MIN_DAYS_FOR_TAIL, tail_note)
        var_99 = _short("var_99", n, MIN_DAYS_FOR_TAIL, tail_note)
        cvar_95 = _short("cvar_95", n, MIN_DAYS_FOR_TAIL, tail_note)
        cvar_99 = _short("cvar_99", n, MIN_DAYS_FOR_TAIL, tail_note)
    else:
        var_95 = Metric.of(
            "var_95",
            _historical_var(returns, 0.95),
            note="Historical: 5% of days were worse than this. Shown as a loss.",
        )
        var_99 = Metric.of(
            "var_99",
            _historical_var(returns, 0.99),
            note="Historical: 1% of days were worse than this. Shown as a loss.",
        )
        cvar_95 = Metric.of(
            "cvar_95",
            _historical_cvar(returns, 0.95),
            note="Average loss on the worst 5% of days.",
        )
        cvar_99 = Metric.of(
            "cvar_99",
            _historical_cvar(returns, 0.99),
            note="Average loss on the worst 1% of days.",
        )

    return RiskMetrics(
        volatility=vol,
        downside=down,
        var_95=var_95,
        var_99=var_99,
        cvar_95=cvar_95,
        cvar_99=cvar_99,
        skew=_moment(
            "skewness",
            skewness(returns),
            n,
            "Negative means the large moves are more often losses.",
        ),
        kurtosis=_moment(
            "excess_kurtosis",
            excess_kurtosis(returns),
            n,
            "Excess over a normal distribution. Positive means fatter tails.",
        ),
    )


def _moment(key: str, value: float | None, n: int, note: str) -> Metric:
    """A third or fourth sample moment, gated like the rest of the risk panel.

    Skew and kurtosis are noisier estimators than a standard deviation, not less
    noisy ones, so withholding volatility at twenty observations while publishing
    a kurtosis from three would be internally contradictory on the same panel.
    They take the ratio threshold, which is the stricter of the two.
    """
    if n < MIN_DAYS_FOR_RATIO:
        return _short(
            key,
            n,
            MIN_DAYS_FOR_RATIO,
            "A third or fourth moment needs more observations than a standard "
            "deviation, not fewer.",
            unit="ratio",
        )
    return Metric.of(
        key,
        value,
        unit="ratio",
        note=note,
        absent_status=MetricStatus.NOT_APPLICABLE,
        absent_note="This series has no dispersion, so it has no shape to describe.",
    )


# ============================================================ drawdown family


@dataclass(frozen=True, slots=True)
class DrawdownEpisode:
    """One peak-to-trough-to-recovery excursion.

    `recovered_on` is `None` for an episode still underwater at the end of the
    window, which is the case that matters most and the one a naive
    peak-minus-trough scan reports as finished.
    """

    depth: float
    peak_on: date
    trough_on: date
    recovered_on: date | None
    #: Sessions from the peak to the trough.
    decline_days: int
    #: Sessions from the trough back to the old peak; `None` while underwater.
    recovery_days: int | None
    #: Peak to recovery, or peak to the end of the window if still underwater.
    total_days: int

    @property
    def recovered(self) -> bool:
        return self.recovered_on is not None

    def as_dict(self) -> dict[str, Any]:
        return {
            "depth": self.depth,
            "peak_on": self.peak_on.isoformat(),
            "trough_on": self.trough_on.isoformat(),
            "recovered_on": self.recovered_on.isoformat() if self.recovered_on else None,
            "decline_days": self.decline_days,
            "recovery_days": self.recovery_days,
            "total_days": self.total_days,
            "recovered": self.recovered,
        }


@dataclass(frozen=True, slots=True)
class DrawdownMetrics:
    max_drawdown: Metric
    current_drawdown: Metric
    time_underwater: Metric
    ulcer_index: Metric
    pain_index: Metric
    worst: DrawdownEpisode | None = None
    episodes: list[DrawdownEpisode] = field(default_factory=list)
    #: The underwater curve, one value per day, for charting. Never positive.
    curve: tuple[float, ...] = ()
    wealth: tuple[float, ...] = ()

    def all(self) -> tuple[Metric, ...]:
        return (
            self.max_drawdown,
            self.current_drawdown,
            self.time_underwater,
            self.ulcer_index,
            self.pain_index,
        )

    def notable(self, limit: int = 10) -> list[DrawdownEpisode]:
        """The deepest episodes, and always the one still open.

        Episodes are ranked by depth, so a portfolio with several deeper historical
        falls can rank its *current*, unrecovered drawdown off the end of a
        truncated table — hiding the one episode a reader most needs, and the only
        one with no recovery date to reassure them. It is appended if ranking
        alone would have dropped it.
        """
        shown = self.episodes[:limit]
        open_episode = next((e for e in self.episodes if not e.recovered), None)
        if open_episode is not None and open_episode not in shown:
            shown = shown[: max(limit - 1, 0)] + [open_episode]
        return shown


def drawdown_curve(returns: Sequence[float]) -> tuple[list[float], list[float]]:
    """The wealth path and the underwater curve read off it.

    Drawdown is measured against the **running maximum of compounded wealth**,
    not against a neighbouring return. That distinction is the whole reason this
    is computed from a wealth index: a series of small consecutive losses is a
    large drawdown, and no single-day comparison finds it.
    """
    wealth = wealth_index(returns)
    curve: list[float] = []
    peak = 1.0
    for level in wealth:
        peak = max(peak, level)
        curve.append(level / peak - 1.0 if peak > 0 else 0.0)
    return wealth, curve


def drawdown_episodes(
    days: Sequence[date], curve: Sequence[float]
) -> list[DrawdownEpisode]:
    """Every excursion below a previous peak, deepest first.

    An episode opens on the last day at the peak, bottoms at its worst point, and
    closes on the first day back at the old high. One that never closes is
    returned with `recovered_on=None` rather than being ended at the window edge,
    because "still underwater after four years" is the fact and "recovered on the
    last day we have data for" is a fabrication.

    A drawdown that begins on the very first session is the one case where the
    peak has no day of its own: the high was the portfolio's opening value, which
    sits before any return in the window. That peak is indexed at -1 so the
    durations still count the sessions that actually elapsed — a portfolio that
    falls on day one declined over one session, not zero — while the reported
    `peak_on` falls back to the first day, the only date there is to name.
    """
    # A NaN in the curve would not merely be skipped: every IEEE comparison
    # against it is False, so `value < 0.0` reads it as "at the peak" and the scan
    # reports a portfolio that never fell. That is a confidently wrong answer,
    # which is worse than no answer, so an unusable curve produces no episodes and
    # `drawdown_metrics` reports the metrics as not computable.
    if not all(math.isfinite(v) for v in curve):
        return []

    episodes: list[DrawdownEpisode] = []
    peak_at: int | None = None
    trough_at = 0

    def close(peak: int, trough: int, end: int, recovered: bool) -> DrawdownEpisode:
        return DrawdownEpisode(
            depth=curve[trough],
            peak_on=days[max(peak, 0)],
            trough_on=days[trough],
            recovered_on=days[end] if recovered else None,
            decline_days=trough - peak,
            recovery_days=end - trough if recovered else None,
            total_days=end - peak,
        )

    for i, value in enumerate(curve):
        if value < 0.0:
            if peak_at is None:
                # The peak is the day before the first day underwater, which is
                # -1 — the opening value — when that day is the window's first.
                peak_at = i - 1
                trough_at = i
            elif value < curve[trough_at]:
                trough_at = i
        elif peak_at is not None:
            episodes.append(close(peak_at, trough_at, i, True))
            peak_at = None

    if peak_at is not None:
        episodes.append(close(peak_at, trough_at, len(curve) - 1, False))

    return sorted(episodes, key=lambda e: (e.depth, e.peak_on))


def drawdown_metrics(series: PortfolioSeries) -> DrawdownMetrics:
    """Depth, duration and recovery, all read off one wealth path."""
    if not series.returns:
        blank = lambda key, unit="fraction": Metric.absent(  # noqa: E731
            key, MetricStatus.INSUFFICIENT_HISTORY, "No overlapping history.", unit=unit
        )
        return DrawdownMetrics(
            blank("max_drawdown"),
            blank("current_drawdown"),
            blank("time_underwater", "fraction"),
            blank("ulcer_index"),
            blank("pain_index"),
        )

    wealth, curve = drawdown_curve(series.returns)

    # Every figure below is read off this curve, so an unusable curve makes all of
    # them unusable together. Reporting "no drawdown" from a curve full of NaN
    # would be the one failure mode worse than reporting nothing.
    if not all(math.isfinite(v) for v in curve):
        why = (
            "The portfolio's wealth path contains a value that is not a real "
            "number, so no drawdown can be measured from it. This means a return "
            "in the series overflowed rather than that the portfolio was flat."
        )
        blank = lambda key, unit="fraction": Metric.absent(  # noqa: E731
            key, MetricStatus.NOT_APPLICABLE, why, unit=unit
        )
        return DrawdownMetrics(
            blank("max_drawdown"),
            blank("current_drawdown"),
            blank("time_underwater"),
            blank("ulcer_index"),
            blank("pain_index"),
            wealth=tuple(wealth),
        )

    episodes = drawdown_episodes(series.days, curve)
    worst = episodes[0] if episodes else None

    underwater = sum(1 for v in curve if v < 0.0)

    if worst is None:
        max_dd = Metric.of(
            "max_drawdown",
            0.0,
            note="The portfolio never closed below a previous peak in this window.",
        )
    else:
        recovery = (
            f"Recovered by {worst.recovered_on.isoformat()}."
            if worst.recovered_on
            else "Still below that peak at the end of the window."
        )
        max_dd = Metric.of(
            "max_drawdown",
            worst.depth,
            note=(
                f"Peak {worst.peak_on.isoformat()} to trough "
                f"{worst.trough_on.isoformat()}. {recovery}"
            ),
        )

    return DrawdownMetrics(
        max_drawdown=max_dd,
        current_drawdown=Metric.of(
            "current_drawdown",
            curve[-1],
            note=(
                "At the end of the window, against the highest value reached."
                if curve[-1] < 0
                else "The portfolio ended the window at a new high."
            ),
        ),
        time_underwater=Metric.of(
            "time_underwater",
            underwater / len(curve),
            note=f"{underwater} of {len(curve)} trading days spent below a prior peak.",
        ),
        ulcer_index=Metric.of(
            "ulcer_index",
            math.sqrt(math.fsum(v * v for v in curve) / len(curve)),
            note="Root mean square of the underwater curve: depth and duration together.",
        ),
        pain_index=Metric.of(
            "pain_index",
            -math.fsum(curve) / len(curve),
            note="Average depth below the previous peak across every day in the window.",
        ),
        worst=worst,
        episodes=episodes,
        curve=tuple(curve),
        wealth=tuple(wealth),
    )


# ============================================================ risk-adjusted


@dataclass(frozen=True, slots=True)
class RiskAdjustedMetrics:
    sharpe: Metric
    sortino: Metric
    calmar: Metric
    mean_risk_free: Metric
    #: Sortino's own denominator, exposed rather than hidden inside the ratio: it
    #: is the downside deviation of *excess* returns, which is not the same number
    #: as the downside deviation reported in the risk family.
    sortino_downside: Metric

    def all(self) -> tuple[Metric, ...]:
        return (self.sharpe, self.sortino, self.calmar, self.mean_risk_free)


def risk_adjusted_metrics(
    series: PortfolioSeries,
    *,
    daily_risk_free: Sequence[float] | None,
    mean_annual_risk_free: float | None = None,
    annualized_return: Metric,
    max_drawdown: Metric,
    trading_days_per_year: int = 252,
) -> RiskAdjustedMetrics:
    """Sharpe, Sortino and Calmar, each with its convention stated.

    Excess return is computed **per day** against the rate in force that day, so a
    window spanning 5% rates and 0% rates is discounted by what was actually
    available at the time rather than by an average that existed on no day.

    Sharpe and Sortino share a numerator (annualized mean daily excess return) and
    differ in denominator: total dispersion of the excess series for Sharpe, the
    downside half of it for Sortino. Using the excess series for both halves keeps
    the ratio internally consistent.
    """
    returns = series.returns
    n = len(returns)

    def unavailable(key: str, why: str) -> Metric:
        return Metric.absent(key, MetricStatus.UNAVAILABLE, why, unit="ratio")

    if daily_risk_free is None or len(daily_risk_free) != n or n == 0:
        why = (
            "No risk-free observations cover this window, and a ratio measured "
            "against an assumed zero rate would overstate every result."
        )
        blank = Metric.absent(
            "sortino_downside", MetricStatus.UNAVAILABLE, why, unit="fraction"
        )
        return RiskAdjustedMetrics(
            unavailable("sharpe", why),
            unavailable("sortino", why),
            _calmar(annualized_return, max_drawdown),
            Metric.absent("mean_risk_free", MetricStatus.UNAVAILABLE, why),
            blank,
        )

    excess = [r - f for r, f in zip(returns, daily_risk_free)]

    rate_note = Metric.of(
        "mean_risk_free",
        mean_annual_risk_free,
        note="Average annualized treasury yield in force across the window.",
        absent_status=MetricStatus.UNAVAILABLE,
        absent_note="No rate observations for this window.",
    )

    if n < MIN_DAYS_FOR_RATIO:
        why = (
            f"Needs at least {MIN_DAYS_FOR_RATIO} trading days; this window has {n}. "
            "A ratio of two estimates from a short sample is mostly noise."
        )
        return RiskAdjustedMetrics(
            Metric.absent("sharpe", MetricStatus.INSUFFICIENT_HISTORY, why, unit="ratio"),
            Metric.absent("sortino", MetricStatus.INSUFFICIENT_HISTORY, why, unit="ratio"),
            _calmar(annualized_return, max_drawdown),
            rate_note,
            Metric.absent(
                "sortino_downside", MetricStatus.INSUFFICIENT_HISTORY, why
            ),
        )

    mean_excess = mean(excess)
    numerator = (
        None if mean_excess is None else annualize_return(mean_excess, trading_days_per_year)
    )

    sigma = stdev(excess)
    sharpe_denominator = (
        None if sigma is None else annualize_volatility(sigma, trading_days_per_year)
    )
    if not sharpe_denominator:
        sharpe = Metric.absent(
            "sharpe",
            MetricStatus.NOT_APPLICABLE,
            "Excess returns never varied, so there is no risk to divide by.",
            unit="ratio",
        )
    else:
        sharpe = Metric.of(
            "sharpe",
            None if numerator is None else numerator / sharpe_denominator,
            unit="ratio",
            note=(
                "Annualized mean daily excess return over the annualized standard "
                "deviation of that same excess series."
            ),
        )

    semi = downside_deviation(excess, 0.0)
    sortino_denominator = (
        None if semi is None else annualize_volatility(semi, trading_days_per_year)
    )
    downside_metric = Metric.of(
        "sortino_downside",
        sortino_denominator,
        note="Downside deviation of excess returns below zero, annualized.",
    )
    if not sortino_denominator:
        sortino = Metric.absent(
            "sortino",
            MetricStatus.NOT_APPLICABLE,
            "The portfolio never returned less than the risk-free rate, so it has "
            "no downside deviation to divide by.",
            unit="ratio",
        )
    else:
        sortino = Metric.of(
            "sortino",
            None if numerator is None else numerator / sortino_denominator,
            unit="ratio",
            note=(
                "Same numerator as Sharpe, divided by the downside half of the "
                "excess series only. The target is the risk-free rate."
            ),
        )

    return RiskAdjustedMetrics(
        sharpe=sharpe,
        sortino=sortino,
        calmar=_calmar(annualized_return, max_drawdown),
        mean_risk_free=rate_note,
        sortino_downside=downside_metric,
    )


def _calmar(annualized_return: Metric, max_drawdown: Metric) -> Metric:
    """Annualized return over the deepest drawdown of the same window.

    Both inputs come from the families that already computed them, so Calmar
    cannot disagree with the CAGR and the max drawdown shown beside it.
    """
    if not annualized_return.is_available:
        return Metric.absent(
            "calmar",
            annualized_return.status,
            f"Needs an annualized return, which is not available: "
            f"{annualized_return.note}",
            unit="ratio",
        )
    if not max_drawdown.is_available:
        return Metric.absent(
            "calmar", max_drawdown.status, max_drawdown.note, unit="ratio"
        )
    depth = abs(max_drawdown.value or 0.0)
    if depth == 0.0:
        return Metric.absent(
            "calmar",
            MetricStatus.NOT_APPLICABLE,
            "The portfolio never fell below a previous peak, so there is no "
            "drawdown to divide by.",
            unit="ratio",
        )
    return Metric.of(
        "calmar",
        (annualized_return.value or 0.0) / depth,
        unit="ratio",
        note="Annualized return divided by the deepest drawdown of the same window.",
    )


# ============================================================ concentration


@dataclass(frozen=True, slots=True)
class ConcentrationMetrics:
    largest: Metric
    top_5: Metric
    top_10: Metric
    hhi: Metric
    effective_holdings: Metric
    largest_ticker: str = ""

    def all(self) -> tuple[Metric, ...]:
        return (
            self.largest,
            self.top_5,
            self.top_10,
            self.hhi,
            self.effective_holdings,
        )


def concentration_metrics(weights: dict[str, float]) -> ConcentrationMetrics:
    """Concentration over a weight vector.

    Measured on **gross** weights, so a long/short book cannot report itself as
    perfectly diversified by cancellation. `effective_holdings` is 1/HHI, which
    reads as "this behaves like N equally weighted positions" — a sentence an
    advisor can say out loud, unlike the index itself.
    """
    gross = {t: abs(w) for t, w in weights.items()}
    total = math.fsum(gross.values())

    if total <= 0.0 or not gross:
        why = "The portfolio has no weight to measure."
        return ConcentrationMetrics(
            Metric.absent("largest_position", MetricStatus.NOT_APPLICABLE, why),
            Metric.absent("top_5", MetricStatus.NOT_APPLICABLE, why),
            Metric.absent("top_10", MetricStatus.NOT_APPLICABLE, why),
            Metric.absent("hhi", MetricStatus.NOT_APPLICABLE, why, unit="ratio"),
            Metric.absent(
                "effective_holdings", MetricStatus.NOT_APPLICABLE, why, unit="count"
            ),
        )

    shares = sorted(
        ((t, w / total) for t, w in gross.items()), key=lambda kv: -kv[1]
    )
    hhi = math.fsum(s * s for _, s in shares)
    biggest_ticker, biggest = shares[0]

    return ConcentrationMetrics(
        largest=Metric.of(
            "largest_position", biggest, note=f"{biggest_ticker} is the biggest holding."
        ),
        top_5=Metric.of(
            "top_5",
            math.fsum(s for _, s in shares[:5]),
            note=f"The five largest of {len(shares)} holdings.",
        ),
        top_10=Metric.of(
            "top_10",
            math.fsum(s for _, s in shares[:10]),
            note=f"The ten largest of {len(shares)} holdings.",
        ),
        hhi=Metric.of(
            "hhi",
            hhi,
            unit="ratio",
            note="Sum of squared weights. 1.0 is a single position; lower is more spread.",
        ),
        effective_holdings=Metric.of(
            "effective_holdings",
            1.0 / hhi if hhi else None,
            unit="count",
            note="This book behaves like this many equally weighted positions.",
        ),
        largest_ticker=biggest_ticker,
    )


# ============================================================ contribution


@dataclass(frozen=True, slots=True)
class Contribution:
    """One holding's share of the portfolio's return.

    Every number is optional because every one of them is a plain float on its way
    to JSON with no `Metric` to refuse a bad value. `None` renders as a dash;
    NaN would render as `nan` and break the encoder.
    """

    ticker: str
    #: Carino-linked contribution to the compounded portfolio return.
    contribution: float | None
    #: The security's own compounded return over the same window.
    own_return: float | None
    average_weight: float | None
    final_weight: float | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "contribution": self.contribution,
            "own_return": self.own_return,
            "average_weight": self.average_weight,
            "final_weight": self.final_weight,
        }


@dataclass(frozen=True, slots=True)
class ContributionResult:
    entries: list[Contribution] = field(default_factory=list)
    #: Sum of the contributions. Equals the compounded portfolio return exactly
    #: when linking succeeded; the residual below says by how much it does not.
    total: float = 0.0
    portfolio_return: float = 0.0
    residual: float = 0.0
    linked: bool = True
    note: str = ""

    @property
    def contributors(self) -> list[Contribution]:
        return [e for e in self.entries if (e.contribution or 0.0) > 0][:10]

    @property
    def detractors(self) -> list[Contribution]:
        return [e for e in reversed(self.entries) if (e.contribution or 0.0) < 0][:10]


def contribution(series: PortfolioSeries) -> ContributionResult:
    """Per-security contribution, linked so it reconciles to the portfolio return.

    The daily identity is exact by construction of the series::

        r_p(t) = sum_i w_i(t) * r_i(t)

    but summing those daily pieces across a window does **not** give the
    compounded portfolio return, because compounding is not addition. The gap is
    small over a month and embarrassing over nineteen years.

    Carino linking closes it. With ``R`` the compounded portfolio return and
    ``r_t`` each daily return::

        k    = ln(1 + R) / R
        k_t  = ln(1 + r_t) / r_t
        C_i  = sum_t (k_t / k) * w_i(t) * r_i(t)

    Then ``sum_i C_i == R`` exactly, because ``sum_i`` of the daily pieces is
    ``r_t`` and ``sum_t k_t * r_t == ln(1 + R) == k * R``. Both ``k`` terms take
    their limiting value of 1 at a zero return.

    This is a choice — the architecture does not name a contribution convention —
    so it is stamped on the result as `carino_linked_arithmetic` and lives behind
    this one function, which is what makes it replaceable later without touching
    a metric or a screen.
    """
    returns = series.returns
    n = len(returns)
    if n == 0 or not series.tickers:
        return ContributionResult(note="No overlapping history to attribute.")

    total_return = compound(returns)

    # Linking needs the logarithm of each daily wealth relative, and it needs that
    # logarithm to be a real number. Two ways it is not:
    #
    #   * a day that wipes the book out entirely — log(0) has no value;
    #   * a return large enough to overflow — log1p(inf)/inf is NaN, which would
    #     poison every contribution while still reporting `linked=True`.
    #
    # Both are refused rather than approximated. `linked=False` is the honest
    # answer and it is what the screen badges as not reconciling.
    unlinkable = (
        not all(math.isfinite(r) for r in returns)
        or not math.isfinite(total_return)
        or any(1.0 + r <= 0.0 for r in returns)
        or 1.0 + total_return <= 0.0
    )
    if unlinkable:
        entries = _entries(series, [1.0] * n)
        summed = _sum_contributions(entries)
        collapsed = any(1.0 + r <= 0.0 for r in returns if math.isfinite(r))
        return ContributionResult(
            entries=entries,
            total=summed if math.isfinite(summed) else 0.0,
            portfolio_return=total_return if math.isfinite(total_return) else 0.0,
            residual=0.0,
            linked=False,
            note=(
                "The portfolio lost all of its value on at least one day, so daily "
                "contributions cannot be linked to the compounded return. The "
                "figures below are the unlinked daily sum."
                if collapsed
                else "This series contains a return too large to compound, so "
                "contributions cannot be linked to it. The figures below are the "
                "unlinked daily sum and the series itself should be investigated."
            ),
        )

    k = math.log1p(total_return) / total_return if total_return != 0.0 else 1.0
    factors = [
        (math.log1p(r) / r if r != 0.0 else 1.0) / k for r in returns
    ]

    entries = _entries(series, factors)
    summed = _sum_contributions(entries)

    return ContributionResult(
        entries=entries,
        total=summed,
        portfolio_return=total_return,
        residual=total_return - summed,
        linked=True,
        note=(
            "Carino-linked: each day's contributions are scaled so that the "
            "per-security figures add up to the compounded portfolio return."
        ),
    )


def _sum_contributions(entries: Sequence[Contribution]) -> float:
    """Total the contributions, skipping any that sanitized to `None`.

    A `None` only appears when the underlying figure was not a real number, which
    is already reported as `linked=False`. Summing what remains keeps the total a
    number rather than propagating the failure into a second one.
    """
    return math.fsum(e.contribution for e in entries if e.contribution is not None)


def _entries(series: PortfolioSeries, factors: Sequence[float]) -> list[Contribution]:
    """One row per holding.

    Every field is passed through `finite`, because these are plain floats that
    reach the JSON payload without a `Metric` wrapper to refuse a bad one — and
    Starlette encodes with `allow_nan=False`, so one NaN here is a 500 rather than
    a wrong number. `None` reaches the screen as a dash and says nothing false.
    """
    n = len(series.returns)
    out = []
    for ticker in series.tickers:
        daily = series.contributions[ticker]
        weights = series.weights[ticker]
        out.append(
            Contribution(
                ticker=ticker,
                contribution=finite(
                    math.fsum(daily[i] * factors[i] for i in range(n))
                ),
                own_return=finite(compound(series.asset_returns[ticker])),
                average_weight=finite(math.fsum(weights) / n) if n else 0.0,
                final_weight=finite(weights[-1]) if weights else 0.0,
            )
        )
    return sorted(out, key=lambda e: -(e.contribution if e.contribution is not None else 0.0))
