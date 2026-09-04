"""Statistical primitives, written out rather than imported.

Deliberately plain Python. Three reasons, in order of how much they matter:

* **Nothing numpy-typed can leak into JSON.** A `numpy.float64` survives every
  arithmetic check and then fails at `json.dumps`, or worse, serializes as
  something a strict client rejects. Keeping the engine on builtin floats removes
  that whole class of bug rather than guarding against it at the boundary.
* **A formula you can read is a formula you can check.** These are the
  definitions the results are defended with, and they are short enough to verify
  against a textbook without decoding a vectorized expression.
* The series is a few thousand points. Vectorizing it would optimise a
  millisecond.

Python floats *are* IEEE float64, so the architecture's "float64 for statistics"
rule is satisfied by using them directly.

Every function here returns `None` rather than raising or returning a sentinel
when its input cannot support it. `None` composes; `0.0` lies.
"""

from __future__ import annotations

import math
from collections.abc import Sequence


def mean(values: Sequence[float]) -> float | None:
    if not values:
        return None
    return math.fsum(values) / len(values)


def stdev(values: Sequence[float]) -> float | None:
    """Sample standard deviation, Bessel-corrected (n-1).

    Sample rather than population because a return history is a sample of the
    process that generated it, not the whole of it. The difference is invisible
    at 5,000 observations and material at 20, which is exactly where a short
    window would otherwise understate risk.
    """
    n = len(values)
    if n < 2:
        return None
    m = math.fsum(values) / n
    variance = math.fsum((v - m) ** 2 for v in values) / (n - 1)
    return math.sqrt(variance)


def variance(values: Sequence[float]) -> float | None:
    """Sample variance, Bessel-corrected (n-1). The square of `stdev`.

    Exposed separately because beta divides a covariance by it, and squaring the
    standard deviation there would take a square root only to undo it.
    """
    n = len(values)
    if n < 2:
        return None
    m = math.fsum(values) / n
    return math.fsum((v - m) ** 2 for v in values) / (n - 1)


def covariance(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    """Sample covariance, Bessel-corrected (n-1), over paired observations.

    The pairing is the whole point and it is the caller's responsibility: two
    series aligned to different calendars produce a covariance between days that
    never happened. `comparison.align` is what guarantees the pairing here.

    Raises rather than truncating when the lengths differ, because silently
    zipping to the shorter one is how a beta ends up computed over the wrong
    period with nothing to show for it.
    """
    if len(xs) != len(ys):
        raise ValueError(
            f"covariance needs paired observations: got {len(xs)} and {len(ys)}"
        )
    n = len(xs)
    if n < 2:
        return None
    mx = math.fsum(xs) / n
    my = math.fsum(ys) / n
    return math.fsum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (n - 1)


def correlation(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    """Pearson correlation over paired observations. `None` if either is flat."""
    cov = covariance(xs, ys)
    sx = stdev(xs)
    sy = stdev(ys)
    if cov is None or not sx or not sy:
        return None
    return cov / (sx * sy)


def downside_deviation(values: Sequence[float], target: float = 0.0) -> float | None:
    """Target semideviation: the volatility of the shortfall below `target`.

    The sum of squared shortfalls is divided by **every** observation, not only
    the ones below target. That is the standard definition and it is the one that
    behaves sensibly: dividing by the count of negatives makes a portfolio look
    riskier the fewer bad days it has.
    """
    if not values:
        return None
    shortfalls = [min(v - target, 0.0) ** 2 for v in values]
    return math.sqrt(math.fsum(shortfalls) / len(values))


def annualize_return(mean_daily: float, periods_per_year: int) -> float:
    """Arithmetic mean daily return, scaled to a year.

    Arithmetic and not geometric on purpose: this feeds the numerator of Sharpe
    and Sortino, where the matching denominator is also an arithmetic moment.
    Compounded growth is `annualized_return` in the return family, which is a
    different question with a different answer.
    """
    return mean_daily * periods_per_year


def annualize_volatility(daily_sigma: float, periods_per_year: int) -> float:
    """Square-root-of-time scaling. Assumes serially independent returns, which
    is the standard convention and is stamped on the result rather than assumed
    silently."""
    return daily_sigma * math.sqrt(periods_per_year)


def percentile(values: Sequence[float], q: float) -> float | None:
    """Empirical percentile with linear interpolation between order statistics.

    `q` is a fraction: 0.05 is the fifth percentile. Matches numpy's default
    ("linear") method so a reviewer checking the number against a notebook gets
    the same answer.
    """
    if not values:
        return None
    if not 0.0 <= q <= 1.0:
        raise ValueError("percentile takes a fraction between 0 and 1")
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = q * (len(ordered) - 1)
    low = math.floor(position)
    high = math.ceil(position)
    if low == high:
        return ordered[int(position)]
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def skewness(values: Sequence[float]) -> float | None:
    """Sample skewness (Fisher-Pearson, adjusted). Needs at least three points."""
    n = len(values)
    if n < 3:
        return None
    m = math.fsum(values) / n
    m2 = math.fsum((v - m) ** 2 for v in values) / n
    if m2 <= 0:
        return None
    m3 = math.fsum((v - m) ** 3 for v in values) / n
    g1 = m3 / m2**1.5
    return math.sqrt(n * (n - 1)) / (n - 2) * g1


def excess_kurtosis(values: Sequence[float]) -> float | None:
    """Sample excess kurtosis, bias-adjusted. Zero for a normal distribution.

    Excess rather than raw, because "3" is not a number anyone wants to subtract
    in their head while reading a risk panel.
    """
    n = len(values)
    if n < 4:
        return None
    m = math.fsum(values) / n
    m2 = math.fsum((v - m) ** 2 for v in values) / n
    if m2 <= 0:
        return None
    m4 = math.fsum((v - m) ** 4 for v in values) / n
    g2 = m4 / m2**2 - 3.0
    return ((n + 1) * g2 + 6) * (n - 1) / ((n - 2) * (n - 3))


def compound(returns: Sequence[float]) -> float:
    """Product form, not a sum of logs. Exact for the sizes involved, and it does
    not need a special case when a return is exactly -100%."""
    total = 1.0
    for r in returns:
        total *= 1.0 + r
    return total - 1.0
