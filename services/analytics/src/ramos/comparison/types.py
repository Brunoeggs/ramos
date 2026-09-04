"""Types for the comparison layer: subjects, statuses, conventions, the aligned object.

Pure and I/O-free. `ramos.pipeline.comparison` does the fetching; this describes
what a comparison *is*.

Phase 2 has one canonical return series. Phase 3 has one canonical **comparison
object**, and for the same reason: beta, alpha, tracking error, capture,
attribution and overlap must all read the same dates, the same benchmark and the
same missing-data decisions. Metrics that each pick their own window disagree
without ever contradicting each other visibly, which is the failure this file
exists to prevent.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from types import MappingProxyType
from typing import Any

from ramos.analytics.engine import AnalyticsResult
from ramos.analytics.types import AnalyticsConventions, ENGINE_VERSION


class SubjectKind(str, Enum):
    """What a comparison subject is.

    Mirrors the `cs_type` check constraint on `comparison_subject`, minus the
    13F import, which needs an institutional-holdings loader that does not exist.
    """

    PORTFOLIO = "portfolio_version"
    BENCHMARK = "benchmark"


class ComparisonStatus(str, Enum):
    """The outcome of a whole comparison.

    Deliberately distinct from `AnalysisStatus`: a comparison can fail for reasons
    a single analysis cannot have — two subjects that share no window, or two
    subjects computed under conventions that make their numbers incomparable.
    """

    OK = "ok"
    #: Fewer than two subjects survived loading.
    NOT_ENOUGH_SUBJECTS = "not_enough_subjects"
    #: A named subject could not be analysed at all; its own status says why.
    SUBJECT_UNAVAILABLE = "subject_unavailable"
    #: The chosen benchmark could not be built.
    BENCHMARK_UNAVAILABLE = "benchmark_unavailable"
    #: Subjects have histories, but no trading day in common.
    NO_OVERLAP_WINDOW = "no_overlap_window"
    #: They overlap, but too briefly for any of it to mean anything.
    INSUFFICIENT_HISTORY = "insufficient_history"
    #: The subjects were produced under conventions that cannot be compared.
    INCOMPATIBLE_CONVENTIONS = "incompatible_conventions"
    #: A subject type the engine does not handle.
    UNSUPPORTED_SUBJECT = "unsupported_subject"
    #: The engine raised. Surfaced rather than swallowed.
    ENGINE_ERROR = "engine_error"

    @property
    def is_ok(self) -> bool:
        return self is ComparisonStatus.OK


@dataclass(frozen=True, slots=True)
class SubjectRef:
    """What was asked for, before anything was loaded.

    Separate from `Subject` because a request has to survive the subject failing
    to load: the screen still needs to say which benchmark was requested when the
    answer is that it could not be built.
    """

    kind: SubjectKind
    #: Portfolio uuid, or benchmark key.
    identity: str
    #: Portfolio version, `None` for the current one. Ignored for a benchmark.
    version_no: int | None = None
    label: str = ""

    @property
    def key(self) -> str:
        """Stable identity within one comparison, used as a dict key everywhere."""
        if self.kind is SubjectKind.BENCHMARK:
            return f"benchmark:{self.identity}"
        version = f"@{self.version_no}" if self.version_no is not None else ""
        return f"portfolio:{self.identity}{version}"


@dataclass(frozen=True, slots=True)
class Subject:
    """One analysed subject, ready to be compared.

    Holds a complete Phase 2 `AnalyticsResult`. That is the point: a benchmark and
    a portfolio arrive here having been through the identical engine, so their
    drawdowns are drawdowns in the same sense and their conventions are directly
    comparable rather than approximately so.
    """

    ref: SubjectRef
    label: str
    result: AnalyticsResult
    #: True for the subject every relative metric is measured against.
    is_benchmark: bool = False
    #: Proxy disclosure, for a benchmark that stands in for an index.
    proxy_note: str = ""

    @property
    def key(self) -> str:
        return self.ref.key

    @property
    def kind(self) -> SubjectKind:
        return self.ref.kind

    @property
    def conventions(self) -> AnalyticsConventions:
        return self.result.conventions

    @property
    def usable(self) -> bool:
        return self.result.status.is_ok and self.result.has_series


#: Conventions that must match between two subjects before their returns can be
#: compared at all. Each one changes what a return *is*, so a difference between
#: them is not a difference in performance.
#:
#: `rebalance_policy` is deliberately **not** here: two subjects rebalancing
#: differently is a real difference between them and is exactly what a comparison
#: is for. It is declared per subject and shown, not normalized away.
INCOMPATIBLE_IF_DIFFERENT: tuple[str, ...] = (
    "return_basis",
    "return_type",
    "frequency",
    "price_adjustment",
    "trading_calendar",
    "missing_data_policy",
    "trading_days_per_year",
    # A version bump is exactly when a metric definition is most likely to have
    # changed, so two subjects computed under different engines are not
    # comparable even when every other convention matches.
    "engine_version",
)

#: Conventions worth reporting when they differ, but which do not invalidate the
#: comparison. A reader should know; the arithmetic stays sound.
NOTABLE_IF_DIFFERENT: tuple[str, ...] = (
    "rebalance_policy",
    # Two subjects both on a threshold policy but at 50 and 500 basis points
    # behave very differently, and the policy name alone would not say so.
    "rebalance_threshold_bps",
    "construction_mode",
    "valuation_basis",
    "risk_free_tenor",
    "basis",
)


@dataclass(frozen=True, slots=True)
class ConventionConflict:
    field: str
    values: dict[str, str]
    blocking: bool
    message: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "field": self.field,
            "values": dict(self.values),
            "blocking": self.blocking,
            "message": self.message,
        }


@dataclass(frozen=True, slots=True)
class ComparisonConventions:
    """The conventions of the comparison itself, on top of each subject's own.

    A comparison adds decisions a single analysis never had to make: which subject
    is the reference, how the shared window was chosen, what happened to sessions
    only some subjects traded. Those are stamped here and hashed with the rest.
    """

    #: `intersection` — only days every subject traded.
    alignment: str = "intersection_of_subject_sessions"
    #: The window floor is the latest subject start, exactly as Phase 2 floors a
    #: portfolio at its latest constituent.
    window_floor: str = "latest_subject_start"
    #: Never forward-filled, at either level.
    missing_data_policy: str = "no_forward_fill"
    #: Charts normalize every subject to 1.0 at the window's first day. This is a
    #: presentation decision and it changes no computed return.
    chart_normalization: str = "wealth_indexed_to_one_at_window_start"
    #: Active return is the arithmetic difference of paired daily returns.
    active_return: str = "arithmetic_daily_difference"
    #: Beta is the ordinary-least-squares slope, which is covariance over variance
    #: of the benchmark, on paired daily returns.
    beta_method: str = "ols_slope_on_paired_daily_returns"
    #: Jensen's alpha on daily excess returns, annualized arithmetically.
    alpha_method: str = "jensen_daily_excess_annualized_arithmetic"
    #: Mean subject return on benchmark-up days over mean benchmark return on the
    #: same days, exactly as the analytics catalog defines it.
    capture_method: str = "arithmetic_mean_on_benchmark_up_and_down_days"
    #: Brinson-Fachler: the allocation term measures a sector against the total
    #: benchmark return, not against zero.
    attribution_method: str = "brinson_fachler"
    #: Single-period effects linked so they sum to the compounded active return.
    attribution_linking: str = "carino_active"
    #: Sector labels are today's, applied to history. The vendor supplies no
    #: point-in-time classification; this is disclosed rather than corrected.
    attribution_classification: str = "current_sector_labels_not_point_in_time"
    #: Overlap is measured on signed weights at the security level. ETFs are not
    #: decomposed — look-through is Phase 4.
    overlap_method: str = "signed_weight_intersection_no_look_through"

    window_spec: str = "max"
    requested_start: date | None = None
    requested_end: date | None = None
    effective_start: date | None = None
    effective_end: date | None = None
    observations: int = 0
    #: Sessions dropped because not every subject traded on them.
    dropped_sessions: int = 0
    trading_days_per_year: int = 252
    return_basis: str = "total_return"
    risk_free_tenor: str = "3month"
    benchmark_key: str | None = None
    benchmark_label: str = ""
    engine_version: str = ENGINE_VERSION

    def fingerprint(self) -> dict[str, Any]:
        return {
            "engine_version": self.engine_version,
            "alignment": self.alignment,
            "window_floor": self.window_floor,
            "missing_data_policy": self.missing_data_policy,
            "chart_normalization": self.chart_normalization,
            "active_return": self.active_return,
            "beta_method": self.beta_method,
            "alpha_method": self.alpha_method,
            "capture_method": self.capture_method,
            "attribution_method": self.attribution_method,
            "attribution_linking": self.attribution_linking,
            "attribution_classification": self.attribution_classification,
            "overlap_method": self.overlap_method,
            "window_spec": self.window_spec,
            "requested_start": (
                self.requested_start.isoformat() if self.requested_start else None
            ),
            "requested_end": self.requested_end.isoformat() if self.requested_end else None,
            "effective_start": (
                self.effective_start.isoformat() if self.effective_start else None
            ),
            "effective_end": self.effective_end.isoformat() if self.effective_end else None,
            "observations": self.observations,
            "dropped_sessions": self.dropped_sessions,
            "trading_days_per_year": self.trading_days_per_year,
            "return_basis": self.return_basis,
            "risk_free_tenor": self.risk_free_tenor,
            "benchmark_key": self.benchmark_key,
            "benchmark_label": self.benchmark_label,
        }

    def config_hash(self, subjects: tuple[Subject, ...] = ()) -> str:
        """Identity of a comparison: its own conventions plus every subject's.

        Includes each subject's Phase 2 `config_hash`, so a portfolio saved as a
        new version changes this hash and no stored comparison can outlive the
        thing it described.
        """
        payload = {
            "comparison": self.fingerprint(),
            "subjects": sorted(
                (s.key, s.conventions.config_hash()) for s in subjects
            ),
        }
        blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class AlignedComparison:
    """**The canonical comparison object.** Every Phase 3 metric reads this.

    Three matrices, all keyed by subject and all indexed by the same `days`:

    * `returns` — paired daily returns. Beta, alpha, tracking error, information
      ratio and capture all take their vectors from here, so they cannot disagree
      about which days they measured.
    * `wealth` — each subject's compounded growth, re-indexed to 1.0 on the
      window's first day so the chart is readable. Presentation only; no computed
      return is touched.
    * `drawdown` — each subject's underwater curve **re-derived from its wealth
      path over this window**, using Phase 2's own `drawdown_curve`. The overlay is
      temporal alignment, not episode identity: two subjects keep their own peaks
      and troughs, and forcing them to share peak dates would invent a common
      history neither had.
    """

    subjects: tuple[Subject, ...]
    days: tuple[date, ...]
    returns: dict[str, tuple[float, ...]]
    wealth: dict[str, tuple[float, ...]]
    drawdown: dict[str, tuple[float, ...]]
    conventions: ComparisonConventions
    #: Subject(s) whose history starts latest and therefore set the window floor.
    constraining: tuple[str, ...] = ()
    #: Per-subject sessions inside the window before the cross-subject intersection.
    subject_sessions: dict[str, int] = field(default_factory=dict)
    conflicts: tuple[ConventionConflict, ...] = ()
    status: ComparisonStatus = ComparisonStatus.OK
    message: str = ""

    def __post_init__(self) -> None:
        # Same reasoning as `PortfolioSeries`: frozen stops the attribute being
        # rebound and does nothing about the dict behind it. Every metric family
        # reads these matrices, so one caller mutating a vector in place would
        # silently change numbers another family already reported.
        for name in ("returns", "wealth", "drawdown", "subject_sessions"):
            value = getattr(self, name)
            if not isinstance(value, MappingProxyType):
                object.__setattr__(self, name, MappingProxyType(dict(value)))

    def __len__(self) -> int:
        return len(self.days)

    @property
    def benchmark(self) -> Subject | None:
        return next((s for s in self.subjects if s.is_benchmark), None)

    @property
    def portfolios(self) -> tuple[Subject, ...]:
        """Every subject that is not the reference benchmark."""
        return tuple(s for s in self.subjects if not s.is_benchmark)

    def subject(self, key: str) -> Subject | None:
        return next((s for s in self.subjects if s.key == key), None)

    def paired(self, key: str) -> tuple[tuple[float, ...], tuple[float, ...]] | None:
        """One subject's returns beside the benchmark's, on identical days.

        The single accessor every relative metric uses. Going through it is what
        makes "beta and tracking error measured the same period" true by
        construction rather than by each of them being careful.
        """
        bench = self.benchmark
        if bench is None or key not in self.returns or bench.key not in self.returns:
            return None
        if key == bench.key:
            return None
        return self.returns[key], self.returns[bench.key]
