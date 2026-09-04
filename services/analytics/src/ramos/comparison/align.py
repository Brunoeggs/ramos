"""The canonical alignment layer. The one place a comparison chooses its dates.

Unaligned comparison is the most common way tools like this mislead, and it does
it quietly: nothing looks wrong when subject A's beta was measured over nineteen
years and its tracking error over four. So the window is decided exactly once,
here, and every relative metric downstream reads the matrices this module builds
rather than reaching back to a subject's own series.

The rules, stated rather than implied
---------------------------------------------------------------------------

**Two passes, because the window has to exist before the subjects are built.**
A portfolio analysed over 2007-2026 and then sliced to 2010-2026 is not the same
thing as a portfolio analysed over 2010-2026: its weights on the first day of the
slice carry three years of drift, and its rebalance dates were anchored to a
different start. So the caller determines the shared window from raw coverage
first, then analyses every subject *over that window*, and only then does this
module intersect what came back. Every subject therefore opens at its target
weights on the same day and rebalances on the same calendar boundaries.

**Intersection, never forward fill.** Only days every subject actually traded
survive. Carrying a price forward to force alignment manufactures a zero-return
session, and a manufactured session flatters volatility, shrinks drawdown and
biases beta toward the subject with the gaps. Dropped sessions are counted and
disclosed instead.

**The window floor is the latest subject start**, exactly as Phase 2 floors a
portfolio at its latest constituent. The subject responsible is named, because
that is the fact the reader can act on.

**The overlay is temporal alignment, not episode identity.** Each subject keeps
its own peaks and troughs; they are merely drawn against one calendar. Forcing
two subjects to share peak dates would invent a common history neither had.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date

from ramos.analytics.metrics import drawdown_curve
from ramos.analytics.series import wealth_index
from ramos.analytics.types import PortfolioSeries
from ramos.comparison.types import (
    INCOMPATIBLE_IF_DIFFERENT,
    NOTABLE_IF_DIFFERENT,
    AlignedComparison,
    ComparisonConventions,
    ComparisonStatus,
    ConventionConflict,
    Subject,
)

#: Below this many shared sessions a comparison is not worth trusting as a whole,
#: whatever any individual metric might still be willing to report. A month of
#: overlap between two decade-long histories is a coincidence, not a comparison.
MIN_COMPARISON_SESSIONS = 20


def convention_conflicts(subjects: Sequence[Subject]) -> tuple[ConventionConflict, ...]:
    """Where subjects disagree about what a return even is.

    Two kinds, and the difference matters. A blocking conflict means the numbers
    are not comparable — one subject's returns include dividends and the other's
    do not, say — and computing a tracking error across that would measure the
    convention rather than the portfolios. A notable conflict is a real difference
    *between* the subjects, which is what a comparison is for: one rebalancing
    quarterly and the other never is the finding, not an obstacle to it.

    Rebalance policy is deliberately in the second list. Normalizing it away would
    delete the most consequential thing a comparison can reveal.
    """
    if len(subjects) < 2:
        return ()

    conflicts: list[ConventionConflict] = []
    prints = {s.key: s.conventions.fingerprint() for s in subjects}

    for field in INCOMPATIBLE_IF_DIFFERENT + NOTABLE_IF_DIFFERENT:
        values = {key: str(fp.get(field)) for key, fp in prints.items()}
        if len(set(values.values())) <= 1:
            continue
        blocking = field in INCOMPATIBLE_IF_DIFFERENT
        readable = field.replace("_", " ")
        if blocking:
            message = (
                f"These subjects were computed on a different {readable}, so their "
                "returns do not mean the same thing and comparing them would measure "
                "the convention rather than the portfolios."
            )
        else:
            message = (
                f"The subjects differ in {readable}. That is a real difference "
                "between them rather than a problem with the comparison, and it is "
                "part of what the numbers below are measuring."
            )
        conflicts.append(ConventionConflict(field, values, blocking, message))

    return tuple(conflicts)


def restrict_series(series: PortfolioSeries, days: Sequence[date]) -> PortfolioSeries:
    """Project one subject's canonical series onto the comparison's calendar.

    Attribution needs per-day sector *weights*, which live on the series rather
    than in the aligned return matrix. Reading them off the subject's own series
    would measure days the comparison excluded, so the series is projected onto
    exactly the shared days first — and the projected returns are then identical
    to the aligned matrix by construction, which is what keeps attribution
    reconciling against the same active return every other metric saw.

    A projection, not a rebuild: every value is carried across unchanged, so
    nothing is recomputed and no weight path is re-anchored.
    """
    index = {day: i for i, day in enumerate(series.days)}
    picked = [index[d] for d in days if d in index]
    kept = tuple(series.days[i] for i in picked)

    return PortfolioSeries(
        days=kept,
        returns=tuple(series.returns[i] for i in picked),
        tickers=series.tickers,
        weights={t: tuple(v[i] for i in picked) for t, v in series.weights.items()},
        contributions={
            t: tuple(v[i] for i in picked) for t, v in series.contributions.items()
        },
        asset_returns={
            t: tuple(v[i] for i in picked) for t, v in series.asset_returns.items()
        },
        rebalance_days=tuple(d for d in series.rebalance_days if d in set(kept)),
        cash_weights=tuple(series.cash_weights[i] for i in picked)
        if series.cash_weights
        else (),
        target_weights=dict(series.target_weights),
    )


def align_subjects(
    subjects: Sequence[Subject],
    *,
    requested_start: date | None = None,
    requested_end: date | None = None,
    window_spec: str = "max",
    trading_days_per_year: int = 252,
    return_basis: str = "total_return",
    risk_free_tenor: str = "3month",
    benchmark_requested: bool = False,
) -> AlignedComparison:
    """Put every subject on one calendar and return the object metrics read from.

    Subjects arrive already analysed by Phase 2 — each carrying its own canonical
    series, built over the shared window the caller determined. This intersects
    what came back and derives the three matrices.
    """
    ordered = tuple(subjects)
    benchmark = next((s for s in ordered if s.is_benchmark), None)

    def stamp(**overrides) -> ComparisonConventions:
        return ComparisonConventions(
            window_spec=window_spec,
            requested_start=requested_start,
            requested_end=requested_end,
            trading_days_per_year=trading_days_per_year,
            return_basis=return_basis,
            risk_free_tenor=risk_free_tenor,
            benchmark_key=benchmark.key if benchmark else None,
            benchmark_label=benchmark.label if benchmark else "",
            **overrides,
        )

    def failed(status: ComparisonStatus, message: str) -> AlignedComparison:
        return AlignedComparison(
            subjects=ordered,
            days=(),
            returns={},
            wealth={},
            drawdown={},
            conventions=stamp(),
            status=status,
            message=message,
        )

    # A reference was asked for and none of the subjects is it — a mistyped
    # `against`, or a benchmark parameter naming something not in the list. Left
    # alone this produced a comparison with `status: ok`, both charts drawn, and
    # every relative metric, the attribution, the overlap and the verdict silently
    # missing: a page that looks complete and has had its entire explanation layer
    # removed.
    if benchmark_requested and not any(s.is_benchmark for s in ordered):
        return failed(
            ComparisonStatus.UNSUPPORTED_SUBJECT,
            "A reference subject was requested but none of these subjects is it, "
            "so there is nothing to measure the others against.",
        )

    usable = [s for s in ordered if s.usable]
    if len(usable) < 2:
        names = ", ".join(s.label for s in ordered if not s.usable) or "none"
        return failed(
            ComparisonStatus.NOT_ENOUGH_SUBJECTS,
            "A comparison needs at least two subjects with a return series. "
            f"Could not analyse: {names}.",
        )

    # A benchmark that was requested but could not be built is its own failure,
    # not a general shortage of subjects. Without this the comparison proceeds
    # with `status=OK` while every benchmark-relative metric silently reports
    # "no benchmark" — and worse, overlap and the verdict would read the failed
    # benchmark's weights as though they were real.
    if benchmark is not None and not benchmark.usable:
        return AlignedComparison(
            subjects=ordered,
            days=(),
            returns={},
            wealth={},
            drawdown={},
            conventions=stamp(),
            status=ComparisonStatus.BENCHMARK_UNAVAILABLE,
            message=(
                f"{benchmark.label} could not be analysed, so there is nothing to "
                f"measure the other subjects against. {benchmark.result.message}"
            ).strip(),
        )

    conflicts = convention_conflicts(usable)
    blocking = [c for c in conflicts if c.blocking]
    if blocking:
        return AlignedComparison(
            subjects=ordered,
            days=(),
            returns={},
            wealth={},
            drawdown={},
            conventions=stamp(),
            conflicts=conflicts,
            status=ComparisonStatus.INCOMPATIBLE_CONVENTIONS,
            message=blocking[0].message,
        )

    # --- one calendar, from the intersection of what each subject actually traded
    day_sets = {s.key: set(s.result.series.days) for s in usable}  # type: ignore[union-attr]
    common = set.intersection(*day_sets.values())
    if requested_start is not None:
        common = {d for d in common if d >= requested_start}
    if requested_end is not None:
        common = {d for d in common if d <= requested_end}

    days = tuple(sorted(common))

    # `requested_start` is applied here as a filter, and it is only sound because
    # the caller analysed every subject over that same window first — see the
    # module note on why slicing a wider analysis is not the same thing. If a
    # subject's series nevertheless begins before the requested start, this window
    # is a slice of a wider history and its weights carry drift a freshly-windowed
    # analysis would not have. That is worth saying out loud rather than assuming
    # every caller read the docstring.
    sliced = [
        s.label
        for s in usable
        if requested_start is not None
        and s.result.series  # type: ignore[union-attr]
        and s.result.series.days  # type: ignore[union-attr]
        and s.result.series.days[0] < requested_start  # type: ignore[union-attr]
    ]
    if sliced:
        conflicts = conflicts + (
            ConventionConflict(
                field="requested_window",
                values={label: "analysed over a wider window" for label in sliced},
                blocking=False,
                message=(
                    "This window was narrowed after these subjects were analysed, so "
                    "their weights on its first day carry drift from the earlier "
                    "start rather than opening at target. Re-running the comparison "
                    "for this window would give slightly different figures."
                ),
            ),
        )

    if not days:
        return AlignedComparison(
            subjects=ordered,
            days=(),
            returns={},
            wealth={},
            drawdown={},
            conventions=stamp(),
            conflicts=conflicts,
            status=ComparisonStatus.NO_OVERLAP_WINDOW,
            message=(
                "These subjects share no trading day, so there is no period over "
                "which they can be compared."
            ),
        )

    returns: dict[str, tuple[float, ...]] = {}
    wealth: dict[str, tuple[float, ...]] = {}
    drawdown: dict[str, tuple[float, ...]] = {}
    sessions: dict[str, int] = {}

    for subject in usable:
        series = subject.result.series
        assert series is not None  # guarded by `usable`
        index = {day: i for i, day in enumerate(series.days)}
        aligned = tuple(series.returns[index[d]] for d in days)
        returns[subject.key] = aligned
        sessions[subject.key] = len(series.days)

        # Wealth is re-compounded from the aligned returns rather than sliced from
        # the subject's own path, so `wealth[k][i]` is exactly the compounding of
        # `returns[k][:i+1]`. Slicing would start the chart at whatever level the
        # subject happened to have reached, which is a different question.
        wealth[subject.key] = tuple(wealth_index(aligned))
        # Phase 2's own drawdown, applied to that path. There is no second
        # drawdown formula in this system.
        _, curve = drawdown_curve(aligned)
        drawdown[subject.key] = tuple(curve)

    # The subject whose series starts latest is what floored the window.
    starts = {
        s.key: s.result.series.days[0] for s in usable if s.result.series  # type: ignore[union-attr]
    }
    latest = max(starts.values())
    constraining = tuple(sorted(k for k, start in starts.items() if start == latest))

    longest = max(sessions.values())
    dropped = max(longest - len(days), 0)

    conventions = stamp(
        effective_start=days[0],
        effective_end=days[-1],
        observations=len(days),
        dropped_sessions=dropped,
    )

    status = ComparisonStatus.OK
    message = ""
    if len(days) < MIN_COMPARISON_SESSIONS:
        status = ComparisonStatus.INSUFFICIENT_HISTORY
        message = (
            f"These subjects share only {len(days)} trading "
            f"{'day' if len(days) == 1 else 'days'}, which is too short a period for "
            "a comparison to mean anything."
        )

    return AlignedComparison(
        subjects=ordered,
        days=days,
        returns=returns,
        wealth=wealth,
        drawdown=drawdown,
        conventions=conventions,
        constraining=constraining,
        subject_sessions=sessions,
        conflicts=conflicts,
        status=status,
        message=message,
    )
