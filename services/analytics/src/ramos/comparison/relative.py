"""Benchmark-relative metrics. Every one reads the canonical comparison object.

Beta, alpha, tracking error, information ratio, Treynor and the capture ratios all
take their return vectors from `AlignedComparison.paired()`, which is the single
accessor that hands back a subject and its benchmark on identical days. Going
through it is what makes "beta and tracking error measured the same period" true
by construction rather than by each function being careful separately.

Definitions are choices, and each one is stamped on the result:

* **Beta** is the ordinary-least-squares slope of subject on benchmark, which is
  the covariance over the benchmark's variance, computed on **daily** returns.
  Never on cumulative returns: the slope of two wealth paths measures how much
  they have both grown, not how one moves with the other.
* **Alpha** is Jensen's, on daily excess returns against the same treasury curve
  Phase 2 uses, annualized arithmetically so it agrees with Sharpe's numerator.
* **Tracking error** is the annualized standard deviation of the daily active
  return, where active return is the arithmetic difference of paired daily
  returns. Not the difference of cumulative returns, which is one number and has
  no standard deviation.
* **Capture** follows the analytics catalog exactly: the mean subject return on
  benchmark-up days over the mean benchmark return on those same days, and the
  same on down days.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

from ramos.analytics.stats import (
    annualize_return,
    annualize_volatility,
    correlation,
    covariance,
    mean,
    stdev,
    variance,
)
from ramos.analytics.types import Metric, MetricStatus
from ramos.comparison.types import AlignedComparison

#: A regression slope, a residual intercept and a ratio of two noisy estimates all
#: need more than a handful of days. Matches Phase 2's `MIN_DAYS_FOR_RATIO`, and
#: for the same reason: below it the answer is mostly sampling noise wearing a
#: number's clothes.
MIN_DAYS_FOR_RELATIVE = 60

#: Capture divides one conditional mean by another, so each bucket needs enough
#: days to have a mean worth dividing.
MIN_DAYS_PER_CAPTURE_BUCKET = 10


def _short(key: str, have: int, unit: str = "ratio") -> Metric:
    return Metric.absent(
        key,
        MetricStatus.INSUFFICIENT_HISTORY,
        f"Needs at least {MIN_DAYS_FOR_RELATIVE} shared trading days; this "
        f"comparison has {have}.",
        unit=unit,
    )


def beta(subject: Sequence[float], benchmark: Sequence[float]) -> float | None:
    """Ordinary-least-squares slope of subject on benchmark.

    `Cov(s, b) / Var(b)`, which is the OLS slope exactly — no regression library
    needed and nothing hidden inside one. `None` when the benchmark never moved,
    because a slope against a flat line is a division by zero rather than a large
    number.
    """
    cov = covariance(subject, benchmark)
    var = variance(benchmark)
    if cov is None or not var:
        return None
    return cov / var


def alpha_daily(
    subject: Sequence[float],
    benchmark: Sequence[float],
    risk_free: Sequence[float],
    slope: float,
) -> float | None:
    """Jensen's alpha per day: mean excess subject return, less beta times the
    benchmark's mean excess return.

    The residual after the benchmark exposure has been paid for. A positive alpha
    is return the benchmark did not supply and beta does not explain.
    """
    if len(subject) != len(benchmark) or len(subject) != len(risk_free):
        raise ValueError("alpha needs subject, benchmark and risk-free on one calendar")
    subject_excess = mean([s - f for s, f in zip(subject, risk_free)])
    benchmark_excess = mean([b - f for b, f in zip(benchmark, risk_free)])
    if subject_excess is None or benchmark_excess is None:
        return None
    return subject_excess - slope * benchmark_excess


def active_returns(
    subject: Sequence[float], benchmark: Sequence[float]
) -> list[float]:
    """The daily difference. One definition, used by tracking error and by the
    information ratio, so the two cannot disagree about what "active" means."""
    if len(subject) != len(benchmark):
        raise ValueError("active return needs paired observations")
    return [s - b for s, b in zip(subject, benchmark)]


def tracking_error(active: Sequence[float], periods: int) -> float | None:
    """Annualized standard deviation of an active-return series.

    **ANNUALIZED EXACTLY ONCE, HERE.** Extracted in RC16 Part 3 so the
    Benchmarks screen and the tracking-error optimization objective share one
    definition rather than agreeing by coincidence. The trap it closes is
    specific: `optimize.engine` rebinds its local covariance to
    `state.covariance.annualize()`, so an objective that built a tracking
    error from *that* matrix and then called `annualize_volatility` again
    would be out by a factor of sqrt(252) -- the same defect, to the same
    factor, that this codebase already shipped once in a Sharpe ratio.

    `periods` is the caller's own `trading_days_per_year`, never a literal.

    `None` rather than `0.0` when the series is too short to have a
    deviation. Zero tracking error is a real and meaningful answer -- it is
    what a perfect replica scores -- so it must not be the value an absence
    takes.
    """
    sigma = stdev(active)
    return None if sigma is None else annualize_volatility(sigma, periods)


def information_ratio(active: Sequence[float], periods: int) -> float | None:
    """Annualized active return per unit of annualized tracking error.

    **Extracted in RC16 Part 4, for the reason `tracking_error` was extracted
    in Part 3**: the Benchmarks screen reports this figure and the Part 4
    optimizer now maximises it, and two implementations of one ratio is how
    the number on a proposal comes to disagree with the number one screen
    over. `relative_metrics` calls this rather than keeping its own copy.

    Both halves are annualized exactly once and by the SAME convention --
    the numerator arithmetically (`mean x periods`), the denominator by
    root-time (`sigma x sqrt(periods)`). That asymmetry is deliberate and is
    Sharpe's own: they are a first and a second moment, and scaling both the
    same way would be wrong for one of them. It also means the ratio itself
    carries a `sqrt(periods)` factor, which is why an optimizer must not
    annualize it a second time.

    **`None` -- never a large number -- when the tracking error is zero.** A
    perfect replica has no wandering to be paid for, so the ratio is
    undefined rather than infinite, and `relative_metrics` reports that as
    `NOT_APPLICABLE`. Dividing by an epsilon would manufacture a ratio of
    about 1e8 that sorts above every real answer, which for an OPTIMIZER is
    worse than for a screen: it would become the thing being maximised.
    """
    tracking = tracking_error(active, periods)
    if not tracking:
        return None
    average = mean(active)
    if average is None:
        return None
    return annualize_return(average, periods) / tracking


def capture(
    subject: Sequence[float], benchmark: Sequence[float], *, up: bool
) -> tuple[float | None, int]:
    """Capture on benchmark-up or benchmark-down days, and how many there were.

    Mean subject return over mean benchmark return, across the days the benchmark
    moved in the chosen direction. Returned as a ratio where 1.0 is exactly
    matching the benchmark; the screen renders it as a percentage.

    Up capture above 1 means the subject gained more than the benchmark when the
    benchmark rose. Down capture **below** 1 is the good one: it means the subject
    lost less than the benchmark when the benchmark fell.
    """
    picked = [
        (s, b)
        for s, b in zip(subject, benchmark)
        if (b > 0.0 if up else b < 0.0)
    ]
    if len(picked) < MIN_DAYS_PER_CAPTURE_BUCKET:
        return None, len(picked)
    subject_mean = mean([s for s, _ in picked])
    benchmark_mean = mean([b for _, b in picked])
    if subject_mean is None or not benchmark_mean:
        return None, len(picked)
    return subject_mean / benchmark_mean, len(picked)


class RelativeMetrics:
    """One subject's metrics against the comparison's benchmark.

    A plain object rather than a frozen dataclass with fifteen fields, because
    every one of these is a `Metric` and the family is read as a whole far more
    often than field by field.
    """

    __slots__ = ("subject_key", "metrics", "up_days", "down_days", "observations")

    def __init__(
        self,
        subject_key: str,
        metrics: dict[str, Metric],
        *,
        up_days: int = 0,
        down_days: int = 0,
        observations: int = 0,
    ) -> None:
        self.subject_key = subject_key
        # Copied, not stored by reference. The verdict engine and the serializer
        # both read this after construction, so a caller keeping the dict it
        # passed in could rewrite a metric they have already reported.
        self.metrics = dict(metrics)
        self.up_days = up_days
        self.down_days = down_days
        self.observations = observations

    def __getitem__(self, key: str) -> Metric:
        return self.metrics[key]

    def get(self, key: str) -> Metric | None:
        return self.metrics.get(key)

    def value(self, key: str) -> float | None:
        metric = self.metrics.get(key)
        return metric.value if metric and metric.is_available else None

    def all(self) -> tuple[Metric, ...]:
        return tuple(self.metrics.values())

    def as_dict(self) -> dict[str, dict]:
        return {key: metric.as_dict() for key, metric in self.metrics.items()}


#: The order the screen renders them in, and the order the payload preserves.
RELATIVE_KEYS: tuple[str, ...] = (
    "beta",
    "up_beta",
    "down_beta",
    "alpha",
    "r_squared",
    "correlation",
    "tracking_error",
    "information_ratio",
    "treynor",
    "up_capture",
    "down_capture",
    "capture_spread",
    "active_return",
)


def relative_metrics(
    comparison: AlignedComparison,
    subject_key: str,
    *,
    daily_risk_free: Sequence[float] | None = None,
) -> RelativeMetrics:
    """Every benchmark-relative figure for one subject.

    `daily_risk_free` is the same curve, expanded onto the same days, that Phase 2
    used for this subject's Sharpe ratio. Alpha and Treynor need it; nothing else
    here does, so they are the only two that go unavailable without it.
    """
    paired = comparison.paired(subject_key)
    periods = comparison.conventions.trading_days_per_year

    if paired is None:
        why = (
            "This subject is the benchmark, or the comparison has no benchmark to "
            "measure against."
        )
        return RelativeMetrics(
            subject_key,
            {
                key: Metric.absent(key, MetricStatus.NOT_APPLICABLE, why, unit="ratio")
                for key in RELATIVE_KEYS
            },
        )

    subject, benchmark = paired
    n = len(subject)
    metrics: dict[str, Metric] = {}

    if n < MIN_DAYS_FOR_RELATIVE:
        return RelativeMetrics(
            subject_key,
            {key: _short(key, n) for key in RELATIVE_KEYS},
            observations=n,
        )

    # --- beta, and the two conditional slopes beside it
    slope = beta(subject, benchmark)
    flat = (
        "The benchmark's return never varied over this window, so there is no "
        "movement to measure the subject against."
    )
    metrics["beta"] = Metric.of(
        "beta",
        slope,
        unit="ratio",
        note=(
            "Ordinary-least-squares slope of the subject's daily returns on the "
            "benchmark's. 1.0 moves with the benchmark; above it amplifies."
        ),
        absent_note=flat,
    )

    up_pairs = [(s, b) for s, b in zip(subject, benchmark) if b > 0.0]
    down_pairs = [(s, b) for s, b in zip(subject, benchmark) if b < 0.0]

    for key, pairs, when in (
        ("up_beta", up_pairs, "rose"),
        ("down_beta", down_pairs, "fell"),
    ):
        if len(pairs) < MIN_DAYS_FOR_RELATIVE:
            metrics[key] = Metric.absent(
                key,
                MetricStatus.INSUFFICIENT_HISTORY,
                f"Only {len(pairs)} days on which the benchmark {when}, which is "
                f"fewer than the {MIN_DAYS_FOR_RELATIVE} a slope needs.",
                unit="ratio",
            )
        else:
            metrics[key] = Metric.of(
                key,
                beta([s for s, _ in pairs], [b for _, b in pairs]),
                unit="ratio",
                note=f"Slope measured only across the days the benchmark {when}.",
                absent_note=flat,
            )

    # --- alpha and Treynor, the two that need the risk-free curve
    no_rate = (
        "No treasury observations cover this window, and measuring alpha against "
        "an assumed zero rate would overstate it."
    )
    if daily_risk_free is None or len(daily_risk_free) != n:
        metrics["alpha"] = Metric.absent(
            "alpha", MetricStatus.UNAVAILABLE, no_rate, unit="fraction"
        )
        metrics["treynor"] = Metric.absent(
            "treynor", MetricStatus.UNAVAILABLE, no_rate, unit="ratio"
        )
    elif slope is None:
        metrics["alpha"] = Metric.absent(
            "alpha", MetricStatus.NOT_APPLICABLE, flat, unit="fraction"
        )
        metrics["treynor"] = Metric.absent(
            "treynor", MetricStatus.NOT_APPLICABLE, flat, unit="ratio"
        )
    else:
        daily = alpha_daily(subject, benchmark, daily_risk_free, slope)
        metrics["alpha"] = Metric.of(
            "alpha",
            None if daily is None else annualize_return(daily, periods),
            unit="fraction",
            note=(
                "Jensen's alpha, annualized: the return left over after the "
                "risk-free rate and the benchmark exposure beta paid for have both "
                "been accounted for."
            ),
        )
        excess = mean([s - f for s, f in zip(subject, daily_risk_free)])
        if slope == 0.0:
            metrics["treynor"] = Metric.absent(
                "treynor",
                MetricStatus.NOT_APPLICABLE,
                "This subject has no measured benchmark exposure, so there is no "
                "beta to divide the excess return by.",
                unit="ratio",
            )
        else:
            metrics["treynor"] = Metric.of(
                "treynor",
                None if excess is None else annualize_return(excess, periods) / slope,
                unit="ratio",
                note="Annualized excess return per unit of benchmark exposure.",
            )

    # --- how much of the subject the benchmark explains
    r = correlation(subject, benchmark)
    metrics["correlation"] = Metric.of(
        "correlation",
        r,
        unit="ratio",
        note="How closely the two move together, day to day.",
        absent_note=flat,
    )
    metrics["r_squared"] = Metric.of(
        "r_squared",
        None if r is None else r * r,
        unit="ratio",
        note=(
            "The share of the subject's day-to-day movement the benchmark "
            "explains. A low value means beta and alpha describe less of this "
            "subject than their precision suggests."
        ),
        absent_note=flat,
    )

    # --- the active-return family
    active = active_returns(subject, benchmark)
    active_mean = mean(active)
    tracking = tracking_error(active, periods)

    metrics["active_return"] = Metric.of(
        "active_return",
        None if active_mean is None else annualize_return(active_mean, periods),
        unit="fraction",
        note=(
            "Annualized mean of the daily difference between subject and "
            "benchmark. Arithmetic, matching the tracking error beside it."
        ),
    )
    metrics["tracking_error"] = Metric.of(
        "tracking_error",
        tracking,
        unit="fraction",
        note=(
            "Annualized standard deviation of that daily difference. How far the "
            "subject wanders from the benchmark, not how far ahead it ends up."
        ),
    )
    if not tracking:
        metrics["information_ratio"] = Metric.absent(
            "information_ratio",
            MetricStatus.NOT_APPLICABLE,
            "This subject tracked the benchmark exactly, so there is no tracking "
            "error to divide by.",
            unit="ratio",
        )
    else:
        metrics["information_ratio"] = Metric.of(
            "information_ratio",
            information_ratio(active, periods),
            unit="ratio",
            note="Active return per unit of tracking error: is the wandering paid for?",
        )

    # --- capture
    up_value, up_days = capture(subject, benchmark, up=True)
    down_value, down_days = capture(subject, benchmark, up=False)

    metrics["up_capture"] = Metric.of(
        "up_capture",
        up_value,
        unit="ratio",
        note=(
            f"Across the {up_days} days the benchmark rose, the subject's mean "
            "return over the benchmark's. Above 1.0 gains more than the benchmark."
        ),
        absent_note=(
            f"Only {up_days} days on which the benchmark rose, which is too few "
            "for an average worth dividing."
        ),
    )
    metrics["down_capture"] = Metric.of(
        "down_capture",
        down_value,
        unit="ratio",
        note=(
            f"Across the {down_days} days the benchmark fell, the subject's mean "
            "return over the benchmark's. Below 1.0 is the good direction: it "
            "means losing less than the benchmark did."
        ),
        absent_note=(
            f"Only {down_days} days on which the benchmark fell, which is too few "
            "for an average worth dividing."
        ),
    )
    metrics["capture_spread"] = Metric.of(
        "capture_spread",
        None if up_value is None or down_value is None else up_value - down_value,
        unit="ratio",
        note=(
            "Up capture less down capture. Positive means the subject kept more of "
            "the benchmark's gains than of its losses, which is the asymmetry every "
            "active manager is trying to buy."
        ),
        absent_note="Needs both capture ratios.",
    )

    return RelativeMetrics(
        subject_key,
        {key: metrics[key] for key in RELATIVE_KEYS if key in metrics},
        up_days=up_days,
        down_days=down_days,
        observations=n,
    )


def cumulative_paths(comparison: AlignedComparison) -> dict[str, float | None]:
    """Each subject's compounded return over the shared window.

    Read off the aligned wealth matrix rather than recomputed, so the number
    beside the chart is the number the chart ends at.

    `None` rather than zero for a wealth path that overflowed. A flat 0% is a
    claim about performance; `None` renders as a dash and claims nothing, which
    is the rule the rest of this codebase follows.
    """
    out: dict[str, float | None] = {}
    for key, path in comparison.wealth.items():
        if path:
            value = path[-1] - 1.0
            out[key] = value if math.isfinite(value) else None
    return out
