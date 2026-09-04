"""Three comparison metrics this codebase did not already hold.

Pure and I/O-free, like the rest of `ramos/comparison/`.

**The audit came first, and it is most of the value here.** Of the twenty metrics
asked for, sixteen already existed and one is a documented refusal. Only three
were genuinely missing, and one of those turned out to be missing only in its
*useful* form. Everything else in the comparison table quotes a figure Phase 2 or
Phase 3 already publishes, because a second implementation of a metric that
exists is how the same figure ends up with two values on one screen.

What is deliberately **not** here:

- **ROMAD.** It is the existing Calmar: `annualized_return / |max_drawdown|`,
  `analytics.metrics._calmar`. This codebase's Calmar uses the full analysis
  window rather than a trailing thirty-six months, and states that as a
  convention; under it the two names denote the same arithmetic on the same
  inputs. Computing a second one would be duplicate math with a different label,
  so the table shows the canonical figure and says the two names mean it.
- **A portfolio grade or GPA.** Refused, in code, with a reason: any weighting of
  a Sharpe ratio against a diversification ratio against a fee is a judgement
  nothing in this system supplies, and a letter would present that judgement as a
  measurement. Left unavailable.
- **"Positive periods" as a batting average.** `ReturnMetrics.positive_days`
  already counts sessions above zero. A batting average defined that way would be
  that figure under a second name, which is why the definition below is
  benchmark-relative -- see `batting_average`.

Every function returns a `Metric`, so an absence carries its own status and
sentence rather than arriving as a bare `None` a screen has to interpret. None of
them ever returns NaN or infinity: `Metric.of` refuses both at the boundary.
"""

from __future__ import annotations

from collections.abc import Sequence

from ramos.analytics.metrics import PeriodReturn
from ramos.analytics.types import Metric, MetricStatus

#: The fewest complete calendar months either monthly metric will speak from.
#:
#: Twelve, and it is a judgement stated as one. Both metrics below are ratios of
#: sums over months, and a ratio of two sums each holding three terms moves
#: violently with any one of them: on a six-month window a single bad month can
#: take a gain-to-pain ratio from 4.0 to 0.6. Twelve is also the shortest span
#: over which "how often did this beat its benchmark" is a sentence anybody would
#: say out loud.
#:
#: Deliberately not `MIN_DAYS_FOR_RATIO`: that guards a daily-sampled statistic
#: and 60 sessions is under three months, which is far too short here.
MIN_MONTHS = 12


# ============================================================== gain to pain


def gain_to_pain(months: Sequence[PeriodReturn]) -> Metric:
    """Sum of every monthly return over the absolute sum of the negative ones.

    **The interval is monthly throughout, and mixing intervals is the error this
    signature exists to prevent.** A numerator of daily gains over a denominator
    of monthly losses is not a ratio of anything; it is two different samples
    divided. So this takes months and only months, and the caller cannot pass it
    anything else.

    Monthly rather than daily because that is Schwager's own definition, and
    because a daily gain-to-pain ratio is dominated by noise -- a book with a
    positive drift still has roughly half its sessions negative, so the daily
    figure sits near a constant regardless of how the book actually did.

    **The numerator is the sum of *all* returns, not just the positive ones**, and
    the distinction is worth naming because the other convention is common:

        this            = sum(all) / |sum(negative)|
        "profit factor" = sum(positive) / |sum(negative)|

    and since `sum(all) = sum(positive) + sum(negative)`, the two differ by
    exactly 1.0. Reporting one under the other's name overstates by a whole unit,
    which on a figure whose interesting range is 0.5 to 2.0 is not a rounding
    difference.

    Only complete months count. A window ending on the 9th contributes nine days
    to the denominator as though they were a month, which flatters or punishes the
    ratio depending on those nine days alone.

    Sign: a book with no losing month has no denominator, and the answer to
    "how much gain per unit of pain" when there was no pain is *undefined*, not
    infinite. `NOT_APPLICABLE`, with a sentence.
    """
    complete = [m for m in months if m.complete]
    if len(complete) < MIN_MONTHS:
        return Metric.absent(
            "gain_to_pain",
            MetricStatus.INSUFFICIENT_HISTORY,
            f"{len(complete)} complete calendar months; this ratio is reported "
            f"from {MIN_MONTHS}.",
            unit="ratio",
        )
    losses = sum(m.ret for m in complete if m.ret < 0.0)
    if losses == 0.0:
        return Metric.absent(
            "gain_to_pain",
            MetricStatus.NOT_APPLICABLE,
            "No month in this window was negative, so there is no pain to "
            "divide by.",
            unit="ratio",
        )
    total = sum(m.ret for m in complete)
    return Metric.of(
        "gain_to_pain",
        total / abs(losses),
        unit="ratio",
        note=(
            f"Sum of {len(complete)} monthly returns over the absolute sum of the "
            f"{sum(1 for m in complete if m.ret < 0.0)} negative ones."
        ),
    )


# =========================================================== batting average


def batting_average(
    subject_months: Sequence[PeriodReturn],
    benchmark_months: Sequence[PeriodReturn],
) -> Metric:
    """The share of complete months in which the subject beat the benchmark.

    **Benchmark-relative, and that is an architectural conclusion rather than a
    preference.** The other candidate definition -- the share of periods with a
    positive return -- already exists in this codebase as
    `ReturnMetrics.positive_days`. Implementing it again under a second name would
    put one quantity on a screen twice, and the two would eventually disagree
    about their sample. So the only definition that adds anything is the one
    against a benchmark, which is also the one a comparison table is for.

    Monthly, matching `gain_to_pain`, and for the same reason: a daily figure on a
    book with low tracking error sits within a point or two of 50% whatever
    happens, so it distinguishes nothing.

    **A tie is not a win.** Equal returns are counted in the denominator and not
    in the numerator, which is the conservative direction and the only one that
    keeps "beat" meaning beat. Exact ties are vanishingly rare on real returns and
    routine on constructed ones, which is where it would otherwise show up.

    Only months both subjects report, matched by label, and both complete. A month
    one subject covers and the other does not is not a month either of them won.

    A benchmark against itself has no batting average -- it ties every month by
    construction, and reporting 0% would read as underperformance. The caller is
    expected not to ask, and `NOT_APPLICABLE` is returned if it does.
    """
    mine = {m.label: m for m in subject_months if m.complete}
    theirs = {m.label: m for m in benchmark_months if m.complete}
    shared = sorted(set(mine) & set(theirs))
    if len(shared) < MIN_MONTHS:
        return Metric.absent(
            "batting_average",
            MetricStatus.INSUFFICIENT_HISTORY,
            f"{len(shared)} complete calendar months shared with the benchmark; "
            f"this figure is reported from {MIN_MONTHS}.",
            unit="fraction",
        )
    wins = sum(1 for label in shared if mine[label].ret > theirs[label].ret)
    ties = sum(1 for label in shared if mine[label].ret == theirs[label].ret)
    note = f"{wins} of {len(shared)} shared complete months"
    if ties:
        note += f"; {ties} tied and counted as not won"
    return Metric.of(
        "batting_average",
        wins / len(shared),
        unit="fraction",
        note=note + ".",
    )


# ==================================================================== M squared


def m_squared(
    sharpe: float | None,
    benchmark_volatility: float | None,
    risk_free: float | None,
) -> Metric:
    """Modigliani-Modigliani: the return this book would have earned at the
    benchmark's volatility.

        M² = Sharpe_subject × σ_benchmark + r_f

    All three inputs annualized, and all three read from figures this system
    already publishes rather than recomputed:

    - `sharpe` is `risk_adjusted.sharpe` -- annualized mean daily *excess* return
      over the annualized standard deviation of that same excess series.
    - `benchmark_volatility` is the benchmark's own `risk.volatility` **over the
      shared comparison window**, not over its own full history. Passing the
      wrong one is the mistake this parameter is named to prevent: a benchmark's
      nineteen-year volatility against a subject's three-year Sharpe produces a
      confident number describing no period at all.
    - `risk_free` is `risk_adjusted.mean_risk_free`, the same curve and the same
      tenor the Sharpe's numerator used.

    **Why it is worth having beside Sharpe.** A Sharpe ratio is dimensionless and
    people compare it to other Sharpe ratios; M² is in *return* units, so it
    answers "what would this have returned at the market's risk" in the same
    currency as every other figure in the row. It is a monotone transform of
    Sharpe for a fixed benchmark, so it never reorders subjects -- which is
    exactly why it is safe: it adds interpretability and no new claim.

    The variant sometimes called *M² alpha* is `M² − benchmark_return`. Not
    computed here: the benchmark's own return is already a column, so subtracting
    it in a second place would be a third number that has to agree with two
    others.

    A zero benchmark volatility is not a divisor here, but it does make M²
    collapse to the risk-free rate, which would be a meaningless entry in a
    performance column. Refused rather than printed.
    """
    if sharpe is None:
        return Metric.absent(
            "m_squared",
            MetricStatus.UNAVAILABLE,
            "The Sharpe ratio this is scaled from is not available.",
            unit="fraction",
        )
    if risk_free is None:
        return Metric.absent(
            "m_squared",
            MetricStatus.UNAVAILABLE,
            "No risk-free observations over this window, so there is no rate to "
            "add back.",
            unit="fraction",
        )
    if benchmark_volatility is None:
        return Metric.absent(
            "m_squared",
            MetricStatus.UNAVAILABLE,
            "The benchmark's volatility over the shared window is not available.",
            unit="fraction",
        )
    if benchmark_volatility <= 0.0:
        return Metric.absent(
            "m_squared",
            MetricStatus.NOT_APPLICABLE,
            "The benchmark did not move over this window, so there is no "
            "volatility to scale to.",
            unit="fraction",
        )
    return Metric.of(
        "m_squared",
        sharpe * benchmark_volatility + risk_free,
        unit="fraction",
        note=(
            "The return this book would have earned levered to the benchmark's "
            "own volatility over the shared window."
        ),
    )
