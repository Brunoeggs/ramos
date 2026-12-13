"""The comparison service: N subjects in, one stamped comparison out.

Pure. `pipeline.comparison` loads and analyses the subjects; this aligns them and
derives everything relative. It performs no I/O.

The shape mirrors Phase 2's, deliberately::

    subjects -> ONE aligned comparison object -> relative families -> result

Every family below is called exactly once, on the same `AlignedComparison`. None of
them chooses a date, fetches anything, or reaches back into a subject's own series
for a vector. That is what stops beta and tracking error from silently measuring
different periods.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from types import MappingProxyType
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
from ramos.analytics.types import Metric, PortfolioSeries
from ramos.comparison.align import align_subjects, restrict_series
from ramos.comparison.attribution import Attribution, Overlap, brinson_fachler, overlap
from ramos.comparison.relative import (
    RelativeMetrics,
    cumulative_paths,
    relative_metrics,
)
from ramos.comparison.types import (
    AlignedComparison,
    ComparisonStatus,
    Subject,
)
from ramos.comparison.verdict import Verdict, active_contribution_table, build_verdict
from ramos.rates.riskfree import RiskFreeCurve
from ramos.deliverables import classification

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ComparisonResult:
    """One complete comparison. What the API serializes and the screen renders."""

    aligned: AlignedComparison
    #: Per subject, every Phase 2 family recomputed on the shared window. The only
    #: figures a comparison may quote — see `SubjectPanel`.
    panels: dict[str, SubjectPanel] = field(default_factory=dict)
    relative: dict[str, RelativeMetrics] = field(default_factory=dict)
    attribution: dict[str, Attribution] = field(default_factory=dict)
    overlap: dict[str, Overlap] = field(default_factory=dict)
    verdicts: dict[str, Verdict] = field(default_factory=dict)
    active_contributions: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    #: Compounded return over the shared window, per subject. `None` for a path
    #: that overflowed, because a flat zero would be a claim.
    cumulative: dict[str, float | None] = field(default_factory=dict)
    compute_ms: int = 0
    #: `(subject key, ticker, last stored regular-session day)` for every
    #: security the comparison depends on, set by `pipeline.comparison` from the
    #: same facts its first pass reads to place the shared window's end. Stored
    #: dates, not a calculation: it exists so a screen can name which security
    #: ends the window instead of leaving the date unexplained. The day is
    #: `None` for a security with no stored prices at all.
    coverage: tuple[tuple[str, str, date | None], ...] = ()

    def __post_init__(self) -> None:
        # Same reasoning as `PortfolioSeries` and `AlignedComparison`: frozen stops
        # the attribute being rebound and does nothing about the dict behind it.
        # This is the object the API serializes and the screen renders, so a caller
        # mutating a family in place would change numbers that were already read.
        for name in (
            "panels",
            "relative",
            "attribution",
            "overlap",
            "verdicts",
            "active_contributions",
            "cumulative",
        ):
            value = getattr(self, name)
            if not isinstance(value, MappingProxyType):
                object.__setattr__(self, name, MappingProxyType(dict(value)))

    @property
    def status(self) -> ComparisonStatus:
        return self.aligned.status

    @property
    def subjects(self) -> tuple[Subject, ...]:
        return self.aligned.subjects

    @property
    def benchmark(self) -> Subject | None:
        return self.aligned.benchmark

    @property
    def has_series(self) -> bool:
        return len(self.aligned) > 0


@dataclass(frozen=True, slots=True)
class SubjectPanel:
    """One subject's Phase 2 metric families, recomputed on the **shared** window.

    This exists because of a defect worth remembering. Each subject arrives with an
    `AnalyticsResult` covering *its own* window — the days its own holdings shared.
    The comparison window is the intersection of those, and it is usually shorter:
    on real data the benchmark had fourteen sessions the portfolio did not, which
    put its cumulative return twenty percentage points above what the comparison
    chart drew for the same line.

    Reading a subject's own panel and calling it a comparison is exactly the
    unaligned-comparison failure this whole layer exists to prevent, so every
    figure a comparison quotes is recomputed here on the restricted series. The
    families are Phase 2's own, unchanged — pure functions of a series, given a
    different series.
    """

    returns: ReturnMetrics
    risk: RiskMetrics
    drawdown: DrawdownMetrics
    risk_adjusted: RiskAdjustedMetrics
    concentration: ConcentrationMetrics
    contribution: ContributionResult

    def metric(self, family: str, key: str) -> Metric | None:
        panel = getattr(self, family, None)
        return getattr(panel, key, None) if panel is not None else None


def _panel_for(
    series: PortfolioSeries,
    *,
    daily_risk_free: Sequence[float] | None,
    mean_risk_free: float | None,
    trading_days_per_year: int,
) -> SubjectPanel:
    """Every Phase 2 family, on one restricted series. No new arithmetic."""
    returns = return_metrics(series, trading_days_per_year=trading_days_per_year)
    drawdown = drawdown_metrics(series)
    return SubjectPanel(
        returns=returns,
        risk=risk_metrics(series, trading_days_per_year=trading_days_per_year),
        drawdown=drawdown,
        risk_adjusted=risk_adjusted_metrics(
            series,
            daily_risk_free=daily_risk_free,
            mean_annual_risk_free=mean_risk_free,
            annualized_return=returns.annualized,
            max_drawdown=drawdown.max_drawdown,
            trading_days_per_year=trading_days_per_year,
        ),
        concentration=concentration_metrics(series.target_weights),
        contribution=contribution(series),
    )


def _sector_map(subjects: Sequence[Subject]) -> dict[str, str]:
    """Ticker to canonical sector, pooled across every subject.

    One map rather than one per subject: a ticker held by both a portfolio and a
    benchmark must land in the same sector on both sides, or the allocation effect
    would measure a disagreement about taxonomy rather than about weight.

    **The firm's own classification of a fund takes the key**, resolved here --
    which is the only place it CAN be resolved. `brinson_fachler` partitions by
    whatever map it is handed and computes per-bucket weights and returns on
    both sides; a finished `SectorEffect` cannot be split afterwards, so a
    bucket decided wrongly here is decided wrongly for good.

    WHAT THIS DOES AND DOES NOT CHANGE. It refines the partition and nothing
    else. No weight, no return and no holding moves; the Brinson-Fachler
    identity holds for ANY partition whose bucket weights total one on each
    side, and cash is still its own bucket, so `sum(effects) == R_p - R_b`
    exactly as before. What changes is that the shared `Unclassified` bucket
    splits: a fund the firm has named gets its own row instead of being
    commingled with securities the taxonomy simply failed on -- which is more
    truthful about a table whose whole job is to say WHERE a difference came
    from, not less.

    THE PER-BUCKET SPLIT DOES MOVE, and an earlier draft of this docstring
    said it did not. That claim was wrong and review caught it. A benchmark is
    a portfolio holding ONE ETF line -- `BenchmarkDefinition.as_draft()` -- and
    a fund has no issuer, so the benchmark's entire weight sits in
    `Unclassified`. `attribution.py` already detects that and says so when a
    single bucket holds more than half the benchmark. So before this change a
    named fund shared a bucket with the whole benchmark, and its effect came
    out as SELECTION and INTERACTION against the benchmark's own return; now
    it has a bucket the benchmark has none of, so `usable_b` is false and the
    whole effect is ALLOCATION.

    Measured on a book holding 12% NVDY against SPY, over three sessions::

        before   alloc  0.000000   sel -0.010204   inter  0.008980   tot -0.001224
        after    alloc -0.001224   sel  0.000000   inter  0.000000   tot -0.001224

    The bucket's total, the active return and the reconciliation are identical;
    the attribution of it changes. That direction is the correct one: the
    benchmark's `Unclassified` bucket IS the whole benchmark, so "selection
    within Unclassified" was an allocation decision wearing the wrong name, and
    off-benchmark allocation is exactly what Brinson-Fachler says about a
    holding the benchmark does not contain. A reader who wants the old split
    is reading a commingling artefact.

    And `unattributed` can move for a related reason: a sector's return is
    refused when its net weight is small against its gross, so splitting one
    bucket re-asks that per bucket. It is computed as the residual, so the
    identity holds however it moves.

    THE MAP STAYS ONE KEY PER TICKER, pooled across every subject, so the
    invariant this function exists for is untouched: a ticker held by a
    portfolio and by a benchmark still lands in the same bucket on both sides.
    """
    out: dict[str, str] = {}
    for subject in subjects:
        for holding in subject.result.holdings:
            # Not `bucket_for`: an absent key is how a caller signals "nothing
            # classified this", and `attribution.py` supplies its own
            # `UNCLASSIFIED` for it. Writing the sentinel in here would be a
            # second spelling of that decision, in the module that does not own
            # it.
            label = classification.classification_for(holding.ticker)
            if label or holding.sector:
                out.setdefault(holding.ticker, label or holding.sector)
    return out


def _weights(subject: Subject) -> dict[str, float]:
    """A subject's own target weights, as fractions of net asset value."""
    return {h.ticker: h.target_weight for h in subject.result.holdings}


def compare(
    subjects: Sequence[Subject],
    *,
    risk_free: RiskFreeCurve | None = None,
    requested_start: date | None = None,
    requested_end: date | None = None,
    window_spec: str = "max",
    trading_days_per_year: int = 252,
    return_basis: str = "total_return",
    risk_free_tenor: str = "3month",
    benchmark_requested: bool = False,
) -> ComparisonResult:
    """Compare N subjects against the one marked as the benchmark."""
    started = time.perf_counter()

    aligned = align_subjects(
        subjects,
        requested_start=requested_start,
        requested_end=requested_end,
        window_spec=window_spec,
        trading_days_per_year=trading_days_per_year,
        return_basis=return_basis,
        risk_free_tenor=risk_free_tenor,
        benchmark_requested=benchmark_requested,
    )

    def elapsed() -> int:
        return int((time.perf_counter() - started) * 1000)

    if not aligned.days:
        return ComparisonResult(aligned=aligned, compute_ms=elapsed())

    # The whole derivation sits inside one guard. Not to hide a failure: the
    # traceback is logged and the message reaches the caller verbatim. It is here
    # because an arithmetic bug in one family should not turn a comparison screen
    # into an unhandled 500 with no shell, no navigation and no statement of what
    # went wrong. `engine_error` is a real, distinguishable outcome.
    try:
        return _derive(
            aligned,
            risk_free=risk_free,
            trading_days_per_year=trading_days_per_year,
            compute_ms=elapsed,
        )
    except Exception as exc:  # noqa: BLE001 - re-reported, never swallowed
        log.exception("a comparison family failed on an aligned window")
        return ComparisonResult(
            aligned=_restamp(
                aligned,
                ComparisonStatus.ENGINE_ERROR,
                f"The comparison could not be completed: {exc}",
            ),
            compute_ms=elapsed(),
        )


def _restamp(
    aligned: AlignedComparison, status: ComparisonStatus, message: str
) -> AlignedComparison:
    """The same aligned object carrying a different outcome.

    The matrices are still real and the chart is still drawable; only the verdict
    on the comparison as a whole has changed.
    """
    return AlignedComparison(
        subjects=aligned.subjects,
        days=aligned.days,
        returns=dict(aligned.returns),
        wealth=dict(aligned.wealth),
        drawdown=dict(aligned.drawdown),
        conventions=aligned.conventions,
        constraining=aligned.constraining,
        subject_sessions=dict(aligned.subject_sessions),
        conflicts=aligned.conflicts,
        status=status,
        message=message,
    )


def _derive(
    aligned: AlignedComparison,
    *,
    risk_free: RiskFreeCurve | None,
    trading_days_per_year: int,
    compute_ms,
) -> ComparisonResult:
    """Every relative family, from one aligned comparison. No I/O, no dates chosen."""
    # Only a benchmark that actually made it into the aligned matrices can be
    # measured against. `aligned.benchmark` returns the requested one whether or
    # not it survived, so the check is on the matrices, not on the object.
    benchmark = aligned.benchmark
    if benchmark is not None and benchmark.key not in aligned.returns:
        benchmark = None
    sectors = _sector_map(aligned.subjects)

    # The risk-free curve is expanded once, onto the comparison's own calendar,
    # and shared by every subject's alpha. Phase 2's curve, Phase 2's step
    # convention, Phase 2's geometric de-annualization — there is no second
    # risk-free implementation in this system.
    daily_risk_free = (
        risk_free.daily_series(aligned.days, trading_days_per_year)
        if risk_free is not None and len(risk_free)
        else None
    )

    relative: dict[str, RelativeMetrics] = {}
    attribution: dict[str, Attribution] = {}
    overlaps: dict[str, Overlap] = {}
    verdicts: dict[str, Verdict] = {}
    contributions: dict[str, list[dict[str, Any]]] = {}

    mean_risk_free = (
        risk_free.mean_annual_rate(aligned.days)
        if risk_free is not None and len(risk_free)
        else None
    )

    # Every subject projected onto the shared calendar, once, and every Phase 2
    # family recomputed there. Nothing below reads a subject's own-window result.
    restricted: dict[str, PortfolioSeries] = {
        s.key: restrict_series(s.result.series, aligned.days)
        for s in aligned.subjects
        if s.key in aligned.returns and s.result.series is not None
    }
    panels: dict[str, SubjectPanel] = {
        key: _panel_for(
            series,
            daily_risk_free=daily_risk_free,
            mean_risk_free=mean_risk_free,
            trading_days_per_year=trading_days_per_year,
        )
        for key, series in restricted.items()
    }

    benchmark_series = restricted.get(benchmark.key) if benchmark is not None else None

    for subject in aligned.subjects:
        if subject.key not in aligned.returns:
            continue
        relative[subject.key] = relative_metrics(
            aligned, subject.key, daily_risk_free=daily_risk_free
        )

        if benchmark is None or subject.is_benchmark:
            continue

        overlaps[subject.key] = overlap(
            _weights(subject), _weights(benchmark), sectors
        )
        contributions[subject.key] = active_contribution_table(
            panels[subject.key].contribution, panels[benchmark.key].contribution
        )

        if subject.key in restricted and benchmark_series is not None:
            attribution[subject.key] = brinson_fachler(
                restricted[subject.key], benchmark_series, sectors
            )

        verdicts[subject.key] = build_verdict(
            subject_key=subject.key,
            subject_label=subject.label,
            benchmark_label=benchmark.label,
            subject_panel=panels[subject.key],
            benchmark_panel=panels[benchmark.key],
            relative=relative[subject.key],
            attribution=attribution.get(subject.key),
            overlap=overlaps.get(subject.key),
            active_contributions=contributions.get(subject.key),
        )

    return ComparisonResult(
        aligned=aligned,
        panels=panels,
        relative=relative,
        attribution=attribution,
        overlap=overlaps,
        verdicts=verdicts,
        active_contributions=contributions,
        cumulative=cumulative_paths(aligned),
        compute_ms=compute_ms(),
    )
