"""Comparison: aligning N subjects onto one window, and decomposing the difference.

Pure and I/O-free, like `analytics`, `benchmarks`, `portfolio` and `marketdata`.
`pipeline.comparison` fetches; this compares.

Phase 2 has one canonical return series. Phase 3 has one canonical **comparison
object**, for the same reason and with the same force:

    **Every relative metric is a function of `AlignedComparison` and nothing else.**

Beta, alpha, tracking error, information ratio, capture, attribution, overlap and
the verdict all read the same dates, the same benchmark and the same missing-data
decisions. A metric that picked its own window would disagree with its neighbours
without ever visibly contradicting them, which is the failure this package is
shaped to prevent.
"""

from ramos.comparison.align import (
    MIN_COMPARISON_SESSIONS,
    align_subjects,
    convention_conflicts,
    restrict_series,
)
from ramos.comparison.attribution import (
    CASH_SECTOR,
    Attribution,
    Overlap,
    OverlapEntry,
    SectorEffect,
    brinson_fachler,
    overlap,
    sector_panel,
)
from ramos.comparison.engine import ComparisonResult, compare
from ramos.comparison.relative import (
    MIN_DAYS_FOR_RELATIVE,
    RELATIVE_KEYS,
    RelativeMetrics,
    active_returns,
    alpha_daily,
    beta,
    capture,
    cumulative_paths,
    relative_metrics,
)
from ramos.comparison.types import (
    INCOMPATIBLE_IF_DIFFERENT,
    NOTABLE_IF_DIFFERENT,
    AlignedComparison,
    ComparisonConventions,
    ComparisonStatus,
    ConventionConflict,
    Subject,
    SubjectKind,
    SubjectRef,
)
from ramos.comparison.verdict import (
    Finding,
    Verdict,
    active_contribution_table,
    build_verdict,
)

__all__ = [
    "CASH_SECTOR",
    "INCOMPATIBLE_IF_DIFFERENT",
    "MIN_COMPARISON_SESSIONS",
    "MIN_DAYS_FOR_RELATIVE",
    "NOTABLE_IF_DIFFERENT",
    "RELATIVE_KEYS",
    "AlignedComparison",
    "Attribution",
    "ComparisonConventions",
    "ComparisonResult",
    "ComparisonStatus",
    "ConventionConflict",
    "Finding",
    "Overlap",
    "OverlapEntry",
    "RelativeMetrics",
    "SectorEffect",
    "Subject",
    "SubjectKind",
    "SubjectRef",
    "Verdict",
    "active_contribution_table",
    "active_returns",
    "align_subjects",
    "alpha_daily",
    "beta",
    "brinson_fachler",
    "build_verdict",
    "capture",
    "compare",
    "convention_conflicts",
    "cumulative_paths",
    "overlap",
    "relative_metrics",
    "restrict_series",
    "sector_panel",
]
