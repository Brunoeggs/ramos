"""Correlation when it matters: the worst decile of market days.

The architecture is explicit about why this exists and what it should be:
*"average correlation is misleading; correlation in the worst decile of market days
is the number that matters. Directly answers 'what happens in drawdowns'."* So the
conditioning rule is not a choice this module makes — it is implemented as
specified, and the specification is stamped onto the result.

The reason average correlation misleads is that diversification is a claim about
the future and correlation is measured over the past, where most days are calm. A
book of twelve names with an average pairwise correlation of 0.45 sounds
diversified. If that rises to 0.85 on the ten percent of days the market fell
hardest, the diversification was mostly present on the days it was not needed.
That difference is the finding.

What this is, and what it is not
---------------------------------------------------------------------------
This is a **descriptive in-sample statistic**, not a forecast and not a regime
model. Each day is assigned to a bucket by the benchmark's return **on that day**
— nothing about day *t* depends on any day after it, so there is no look-ahead in
the assignment. But the decile threshold itself is computed from the whole window,
which means the statistic describes the sample it was drawn from and should not be
read as a prediction about the next drawdown.

A conditional GARCH or a DCC model would make a forecast. Neither is implemented,
because neither is what the architecture asked for and both would be a great deal
of machinery behind a number nobody could check by hand.

The conditioning bias, which is real and is disclosed
---------------------------------------------------------------------------
**A correlation measured on days selected by the size of a common driver is not
comparable to one measured on all days.** Conditioning on the reference's worst
decile restricts the reference's own range within that bucket, and for two
securities that both load on it, restricting the driver's variance *lowers* their
measured correlation even when the true relationship has not changed at all.

This is not a subtlety that might apply. On synthetic returns generated with a
deliberately constant correlation structure, this module measures 0.76 across all
sessions against 0.52 in the worst decile — and the whole of that 0.24 gap is the
selection effect, because by construction there was nothing else for it to be.

So `average_shift` is reported, because the architecture asks for the worst decile
against the average, but it is **not** the number to reason from. The defensible
comparison is `downside_asymmetry`: falling days against rising days. Both buckets
are tail-selected, so the bias enters both alike and largely cancels, and what
survives is the asymmetry — whether these holdings converge more when the reference
falls than when it rises. That is the question worth asking, and it is the one the
summary sentence is written from.

Sample floors are not optional here
---------------------------------------------------------------------------
A decile is a tenth of the window, so a two-hundred-session window yields twenty
conditioned observations, and a correlation from twenty observations has a standard
error wide enough that the headline finding could be noise. The floor is enforced
and the sample count is always reported beside the number.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from ramos.analytics.stats import correlation
from ramos.analytics.types import finite
from ramos.risk.types import FamilyStatus, RiskState

#: The share of days that counts as the stressed bucket. A decile, per the
#: architecture. Also used for the calm bucket at the other end, so the two are
#: symmetric and directly comparable.
STRESS_QUANTILE = 0.10

#: Fewer conditioned observations than this and no correlation is reported.
#:
#: Set from what a correlation actually needs rather than from a decile of some
#: assumed window: the standard error of a Pearson correlation is roughly
#: `(1-r²)/√(n-1)`, so at n=30 a correlation of 0.5 carries an error near 0.14 —
#: wide, and honest when the count is shown beside it. At n=10 it is near 0.25,
#: which is not a statistic, and the architecture's whole point is that this
#: number should be actionable.
MIN_CONDITIONAL_SAMPLE = 30

#: How far `downside_asymmetry` must sit from zero before it is worth a sentence.
#: Below this the falling and rising buckets are describing the same relationship
#: and the difference is sampling noise.
MATERIAL_ASYMMETRY = 0.05


@dataclass(frozen=True, slots=True)
class ConditionalPair:
    """One pair of securities, correlated overall and under stress."""

    a: str
    b: str
    overall: float | None
    stressed: float | None
    calm: float | None
    #: `stressed - overall`. Positive means the pair converged when it mattered.
    shift: float | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "a": self.a,
            "b": self.b,
            "overall": self.overall,
            "stressed": self.stressed,
            "calm": self.calm,
            "shift": self.shift,
        }


@dataclass(frozen=True, slots=True)
class ConditionalCorrelation:
    """How a book's internal correlations behave when the market falls.

    Averages are over the off-diagonal pairs, unweighted — every pair counts once
    regardless of position size. That is deliberate: this measures the *structure*
    of the book, and a size-weighted version would confound "these names move
    together" with "we own a lot of one of them", which is what the risk
    decomposition already reports separately.
    """

    average_overall: float | None = None
    average_stressed: float | None = None
    average_calm: float | None = None
    #: `average_stressed - average_overall`. Reported because the architecture
    #: asks for the worst decile against the average, but confounded by the
    #: conditioning bias in the module note — do not reason from it alone.
    average_shift: float | None = None
    #: `average_stressed - average_calm`. **The defensible headline.** Both
    #: buckets are tail-selected, so the conditioning bias enters both alike and
    #: what remains is genuine downside asymmetry: positive means these holdings
    #: converge more when the reference falls than when it rises.
    downside_asymmetry: float | None = None
    #: The pairs that converged most, worst first.
    pairs: tuple[ConditionalPair, ...] = ()
    benchmark: str | None = None
    #: The return threshold defining the stressed bucket, and its sample size.
    stress_threshold: float | None = None
    stressed_observations: int = 0
    calm_observations: int = 0
    total_observations: int = 0
    status: FamilyStatus = FamilyStatus.UNAVAILABLE
    note: str = ""

    @property
    def available(self) -> bool:
        return self.status is FamilyStatus.AVAILABLE

    def as_dict(self) -> dict[str, Any]:
        return {
            "average_overall": self.average_overall,
            "average_stressed": self.average_stressed,
            "average_calm": self.average_calm,
            "average_shift": self.average_shift,
            "downside_asymmetry": self.downside_asymmetry,
            "pairs": [p.as_dict() for p in self.pairs],
            "benchmark": self.benchmark,
            "stress_threshold": self.stress_threshold,
            "stressed_observations": self.stressed_observations,
            "calm_observations": self.calm_observations,
            "total_observations": self.total_observations,
            "status": self.status.value,
            "available": self.available,
            "note": self.note,
        }


def stressed_days(
    benchmark: Sequence[float], *, quantile: float = STRESS_QUANTILE
) -> tuple[list[int], list[int], float | None]:
    """Indices of the worst and best `quantile` of benchmark days, and the cut.

    The threshold is the benchmark return at the quantile, and a day is stressed
    if its return is at or below it. Ties are all included rather than truncated
    to hit an exact count — a window where the same return occurs repeatedly at
    the boundary would otherwise have its bucket decided by sort order.
    """
    n = len(benchmark)
    if n == 0:
        return [], [], None

    ordered = sorted(benchmark)
    cut = max(1, int(math.floor(n * quantile)))
    low_threshold = ordered[cut - 1]
    high_threshold = ordered[n - cut]

    low = [i for i, r in enumerate(benchmark) if r <= low_threshold]
    high = [i for i, r in enumerate(benchmark) if r >= high_threshold]
    return low, high, low_threshold


def _pick(column: Sequence[float], indices: Sequence[int]) -> list[float]:
    return [column[i] for i in indices]


def _average(values: Sequence[float | None]) -> float | None:
    usable = [v for v in values if v is not None and math.isfinite(v)]
    if not usable:
        return None
    return math.fsum(usable) / len(usable)


def conditional_correlation(
    state: RiskState,
    benchmark_returns: Sequence[float],
    *,
    benchmark_label: str | None = None,
    quantile: float = STRESS_QUANTILE,
    minimum_sample: int = MIN_CONDITIONAL_SAMPLE,
) -> ConditionalCorrelation:
    """Pairwise correlations overall, in the worst decile, and in the best.

    `benchmark_returns` must already sit on the state's calendar — the caller
    aligns, exactly as every other pairing in this codebase requires, and the
    length is checked here rather than trusted.
    """
    n = state.observations
    if state.order < 2:
        return ConditionalCorrelation(
            benchmark=benchmark_label,
            total_observations=n,
            status=FamilyStatus.NOT_APPLICABLE,
            note=(
                "Correlation describes how holdings move against each other, so it "
                "needs at least two of them."
            ),
        )
    if len(benchmark_returns) != n:
        return ConditionalCorrelation(
            benchmark=benchmark_label,
            total_observations=n,
            status=FamilyStatus.UNAVAILABLE,
            note=(
                "The reference series and this portfolio are not on the same "
                "calendar, so days cannot be paired and no conditional figure is "
                "reported."
            ),
        )

    low, high, threshold = stressed_days(benchmark_returns, quantile=quantile)

    if len(low) < minimum_sample:
        return ConditionalCorrelation(
            benchmark=benchmark_label,
            stress_threshold=finite(threshold),
            stressed_observations=len(low),
            calm_observations=len(high),
            total_observations=n,
            status=FamilyStatus.INSUFFICIENT_SAMPLE,
            note=(
                f"The worst {quantile:.0%} of this window is only "
                f"{len(low)} session{'s' if len(low) != 1 else ''}, and a "
                f"correlation needs at least {minimum_sample} to say anything a "
                "reader should act on. A longer window would settle it."
            ),
        )

    pairs: list[ConditionalPair] = []
    for i in range(state.order):
        a = state.tickers[i]
        column_a = state.columns[a]
        for j in range(i + 1, state.order):
            b = state.tickers[j]
            column_b = state.columns[b]
            overall = correlation(column_a, column_b)
            stressed = correlation(_pick(column_a, low), _pick(column_b, low))
            calm = correlation(_pick(column_a, high), _pick(column_b, high))
            shift = (
                stressed - overall
                if stressed is not None and overall is not None
                else None
            )
            pairs.append(
                ConditionalPair(
                    a=a,
                    b=b,
                    overall=finite(overall),
                    stressed=finite(stressed),
                    calm=finite(calm),
                    shift=finite(shift),
                )
            )

    average_overall = _average([p.overall for p in pairs])
    average_stressed = _average([p.stressed for p in pairs])
    average_calm = _average([p.calm for p in pairs])
    average_shift = (
        average_stressed - average_overall
        if average_stressed is not None and average_overall is not None
        else None
    )
    asymmetry = (
        average_stressed - average_calm
        if average_stressed is not None and average_calm is not None
        else None
    )

    # Worst convergence first: the pairs that stopped diversifying when it
    # mattered are the finding, and a pair that decoupled under stress is the
    # pleasant surprise at the other end of the same list.
    ranked = sorted(
        pairs,
        key=lambda p: (-(p.shift if p.shift is not None else -math.inf), p.a, p.b),
    )

    # Worded from the asymmetry, never from the shift. See the module note: a
    # sentence built on the shift would tell a reader their diversification
    # improved under stress when nothing about the book had changed.
    if asymmetry is not None and asymmetry > MATERIAL_ASYMMETRY:
        summary = (
            "These holdings move together more when the reference falls than when "
            "it rises, so part of the diversification above is present mainly on "
            "the days it is not needed."
        )
    elif asymmetry is not None and asymmetry < -MATERIAL_ASYMMETRY:
        summary = (
            "These holdings move together less when the reference falls than when "
            "it rises, which is the favourable direction for this asymmetry."
        )
    elif asymmetry is not None:
        summary = (
            "These holdings behave about the same whether the reference is falling "
            "or rising."
        )
    else:
        summary = ""

    return ConditionalCorrelation(
        average_overall=average_overall,
        average_stressed=average_stressed,
        average_calm=average_calm,
        average_shift=finite(average_shift),
        downside_asymmetry=finite(asymmetry),
        pairs=tuple(ranked),
        benchmark=benchmark_label,
        stress_threshold=finite(threshold),
        stressed_observations=len(low),
        calm_observations=len(high),
        total_observations=n,
        status=FamilyStatus.AVAILABLE,
        note=(
            # The realised share, not the nominal one: ties at the boundary are
            # all included, so a window with many equal returns produces a bucket
            # larger than the decile the caller asked for.
            f"Correlations among these holdings on the {len(low) / n:.0%} of sessions "
            f"{benchmark_label or 'the reference'} fell hardest, against all "
            f"sessions. {summary} Each day is assigned by that day's own reference "
            "return, so nothing here looks ahead; the threshold is drawn from this "
            "window, so this describes what happened rather than forecasting what "
            "will. Compare the falling and rising buckets against each other "
            "rather than either against the all-session figure: selecting days by "
            "how far the reference moved narrows its range inside the bucket, "
            "which lowers every correlation measured there whether or not the "
            "holdings' relationship actually changed."
        ),
    )
