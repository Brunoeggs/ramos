"""Phase 7 types: what a deliverable *is*, before anything renders or persists.

Every earlier phase answers a question about a portfolio. Phase 7 answers a
different kind of question: **what did we say, when, and on what evidence.** That
changes what the types have to protect.

Phases 2-6 protect *agreement between numbers* — one canonical series, one
alignment window, one `RiskState`. Phase 7 protects *agreement between a number
and its own past*. A figure on a report sent in March must still read the same in
September, after the portfolio has been edited twice, the price series revised and
the risk model re-tuned. Nothing in phases 2-6 can promise that, because every
one of them computes from whatever is current.

So the load-bearing type here is `AnalysisSnapshot`, and its whole job is to be
**a thing that has already been computed**. It carries payloads, not portfolios;
identities, not queries; a status that was decided once. `from_dict` exists so a
stored snapshot rehydrates into exactly the object the engines produced, and the
report composer can be written against one type whether the analysis ran a
millisecond ago or a year ago.

Three separations are structural rather than documented, in the manner Phase 6
established for observed / assumed / modeled:

* A **snapshot section** has a status of its own. A snapshot with no risk section
  is not a snapshot with zero risk; `SectionStatus.UNAVAILABLE` and a section
  that is present but empty are different objects, and a report reads the status
  rather than the payload's truthiness.
* A **monitoring rule** and an **alert event** are different types with no field
  in common except the rule's identity. A rule is a standing question; an event is
  something that happened. Collapsing them is what makes an alert history
  rewritable.
* A **`GoalProjection`** has no field that could hold an observed return, and a
  `TransitionPlan` has no field that could hold a forecast. Phase 6's rule about
  never blending evidence classes applies with more force here, because a report
  puts them on the same page.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType
from typing import Any

# ============================================================ model versions
#
# Separate strings, not one. A change to the report layout must not invalidate a
# stored monitoring evaluation, and a change to the projection model must not
# make every existing snapshot look stale. Each version covers exactly the
# methodology of the module named after it.

#: What a snapshot captures and how it is fingerprinted.
SNAPSHOT_MODEL_VERSION = "2026.1"
#: Report composition: which sections exist, in what order, saying what.
REPORT_TEMPLATE_VERSION = "2026.1"
#: Rule semantics: operators, hysteresis, edge triggering.
MONITOR_MODEL_VERSION = "2026.1"
#: Drift definition and the aggregate statistic.
DRIFT_MODEL_VERSION = "2026.1"
#: Trade arithmetic, cash reconciliation, turnover convention.
TRANSITION_MODEL_VERSION = "2026.1"
#: Income and cost estimation.
INCOME_MODEL_VERSION = "2026.1"
#: Tax transition estimation.
TAX_MODEL_VERSION = "2026.1"
#: The stochastic goal projection.
PROJECTION_MODEL_VERSION = "2026.1"


# ============================================================ snapshot scope


class SnapshotScope(str, Enum):
    """Which analytical families a snapshot was asked to capture.

    Scope is declared, never inferred from what happened to succeed. A
    `PORTFOLIO_ANALYSIS` snapshot has no risk section because none was asked
    for; an `ALIGNMENT` snapshot with no risk section failed. Those are different
    facts and a reader must be able to tell them apart, which is only possible if
    the request is stored alongside the result.
    """

    #: Phase 2 only. The cheapest useful snapshot.
    PORTFOLIO_ANALYSIS = "portfolio_analysis"
    #: Phase 2 + Phase 4. What the Risk screen shows, pinned.
    RISK = "risk"
    #: Phase 2 + Phase 3 against one benchmark.
    COMPARISON = "comparison"
    #: Phase 2 + Phase 4 + Phase 5. Needs a pinned questionnaire response set.
    ALIGNMENT = "alignment"
    #: Phase 2 + Phase 4 + Phase 6 over the shipped historical windows.
    SCENARIO = "scenario"
    #: Two portfolio versions, their analytics, and the transition between them.
    PROPOSAL = "proposal"


#: Which section keys each scope requires. A scope's snapshot is COMPLETE only
#: when every required section is READY. Nothing here is advisory: `_status`
#: reads this table, and a section outside its scope is never even attempted.
SCOPE_SECTIONS: Mapping[SnapshotScope, tuple[str, ...]] = MappingProxyType(
    {
        SnapshotScope.PORTFOLIO_ANALYSIS: ("analytics",),
        SnapshotScope.RISK: ("analytics", "risk"),
        SnapshotScope.COMPARISON: ("analytics", "comparison"),
        SnapshotScope.ALIGNMENT: ("analytics", "risk", "alignment"),
        SnapshotScope.SCENARIO: ("analytics", "risk", "scenarios"),
        SnapshotScope.PROPOSAL: ("analytics", "target_analytics", "transition"),
    }
)


class SectionStatus(str, Enum):
    """The state of one analytical family inside a snapshot.

    `UNAVAILABLE` and `ERROR` are deliberately distinct, repeating the
    distinction Phase 5 drew between `RISK_UNAVAILABLE` and `ScoreStatus.ERROR`.
    An absent section because a questionnaire was never answered is a different
    statement about the platform than an absent section because the engine
    raised, and a report that renders them identically tells a reader "no risk
    model" about a book that has one.
    """

    #: Computed, interpretable, safe to quote.
    READY = "ready"
    #: Computed, but the engine itself reported a partial or unusable result.
    INCOMPLETE = "incomplete"
    #: The inputs legitimately are not there.
    UNAVAILABLE = "unavailable"
    #: Something raised.
    ERROR = "error"

    @property
    def quotable(self) -> bool:
        """Whether a report may put numbers from this section on a page."""
        return self is SectionStatus.READY


class SnapshotStatus(str, Enum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class SnapshotSource:
    """Every identity a snapshot pins. Identities only — no measurements.

    The rule this type enforces: a snapshot may be *read* without resolving
    anything. `portfolio_version_id` is a pinned uuid, not "whichever version is
    current"; `response_id` is one stored response set, not "the investor's
    latest answers". Both were resolved once, when the snapshot was created, and
    the resolution is what is stored.
    """

    portfolio_id: str
    portfolio_name: str
    portfolio_version_id: str | None = None
    portfolio_version_no: int | None = None
    construction_mode: str = ""
    rebalance_policy: str = ""
    #: The investor side, present only for scopes that use it.
    subject_type: str | None = None
    subject_id: str | None = None
    response_id: str | None = None
    questionnaire_version: str | None = None
    #: Phase 3.
    benchmark_key: str | None = None
    benchmark_name: str | None = None
    #: Phase 6. Keys, not results — the results live in the section payload.
    scenario_keys: tuple[str, ...] = ()
    #: Proposal scope: the other side.
    target_portfolio_id: str | None = None
    target_portfolio_name: str | None = None
    target_version_id: str | None = None
    target_version_no: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "portfolio_id": self.portfolio_id,
            "portfolio_name": self.portfolio_name,
            "portfolio_version_id": self.portfolio_version_id,
            "portfolio_version_no": self.portfolio_version_no,
            "construction_mode": self.construction_mode,
            "rebalance_policy": self.rebalance_policy,
            "subject_type": self.subject_type,
            "subject_id": self.subject_id,
            "response_id": self.response_id,
            "questionnaire_version": self.questionnaire_version,
            "benchmark_key": self.benchmark_key,
            "benchmark_name": self.benchmark_name,
            "scenario_keys": list(self.scenario_keys),
            "target_portfolio_id": self.target_portfolio_id,
            "target_portfolio_name": self.target_portfolio_name,
            "target_version_id": self.target_version_id,
            "target_version_no": self.target_version_no,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SnapshotSource:
        return cls(
            portfolio_id=str(raw.get("portfolio_id") or ""),
            portfolio_name=str(raw.get("portfolio_name") or ""),
            portfolio_version_id=raw.get("portfolio_version_id"),
            portfolio_version_no=raw.get("portfolio_version_no"),
            construction_mode=str(raw.get("construction_mode") or ""),
            rebalance_policy=str(raw.get("rebalance_policy") or ""),
            subject_type=raw.get("subject_type"),
            subject_id=raw.get("subject_id"),
            response_id=raw.get("response_id"),
            questionnaire_version=raw.get("questionnaire_version"),
            benchmark_key=raw.get("benchmark_key"),
            benchmark_name=raw.get("benchmark_name"),
            scenario_keys=tuple(raw.get("scenario_keys") or ()),
            target_portfolio_id=raw.get("target_portfolio_id"),
            target_portfolio_name=raw.get("target_portfolio_name"),
            target_version_id=raw.get("target_version_id"),
            target_version_no=raw.get("target_version_no"),
        )


@dataclass(frozen=True, slots=True)
class SnapshotSection:
    """One analytical family, already computed, with its own provenance.

    `config_hash` and `data_fingerprint` are copied *out of* the payload rather
    than recomputed here, because the point is to record what the engine said,
    not to have a second opinion about it. Phase 6 is the only phase that
    supplies a data fingerprint of its own; for the others the snapshot supplies
    one (see `pipeline.snapshots`), and the field is None only where neither
    exists.
    """

    key: str
    status: SectionStatus
    note: str = ""
    payload: Mapping[str, Any] | None = None
    config_hash: str | None = None
    data_fingerprint: str | None = None
    #: Frozen on construction. `__post_init__` on a frozen dataclass has to go
    #: through `object.__setattr__`, which is the documented way and the same one
    #: `ScenarioDefinition` uses to sort its shocks.
    #: The engine's own status string, verbatim. Kept because a section can be
    #: READY while the engine reported something a reader should still see —
    #: `partial_coverage` on a scenario, for instance.
    engine_status: str = ""

    def __post_init__(self) -> None:
        if self.payload is not None and not isinstance(self.payload, MappingProxyType):
            object.__setattr__(self, "payload", freeze(self.payload))

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "status": self.status.value,
            "note": self.note,
            "payload": sanitize(self.payload) if self.payload is not None else None,
            "config_hash": self.config_hash,
            "data_fingerprint": self.data_fingerprint,
            "engine_status": self.engine_status,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> SnapshotSection:
        return cls(
            key=str(raw.get("key") or ""),
            status=SectionStatus(raw.get("status") or SectionStatus.UNAVAILABLE.value),
            note=str(raw.get("note") or ""),
            payload=raw.get("payload"),
            config_hash=raw.get("config_hash"),
            data_fingerprint=raw.get("data_fingerprint"),
            engine_status=str(raw.get("engine_status") or ""),
        )


@dataclass(frozen=True, slots=True)
class AnalysisSnapshot:
    """The immutable analytical record every Phase 7 deliverable refers to.

    Frozen, and with no method that consults anything outside itself. That is the
    whole design: a report, a monitoring evaluation and an alert all read this
    object, so none of them can disagree about what the portfolio looked like,
    and none of them can accidentally re-resolve "current".

    `created_at` and `as_of` are both stored and both mean something different.
    `created_at` is when this analysis ran. `as_of` is the last session it
    describes. They differ whenever a snapshot is taken before the day's bars
    land, and a report that shows only one of them cannot answer "is this stale?"
    Neither is derived from a clock inside this module: the pure layer never
    reads the time, so a caller supplies it and a test can pin it.
    """

    scope: SnapshotScope
    source: SnapshotSource
    created_at: str
    as_of: str = ""
    sections: tuple[SnapshotSection, ...] = ()
    #: What was asked for: window spec, benchmark, scenario keys, lookback.
    #: Stored so an absent section can be read as "not requested" rather than
    #: "failed", which is a distinction no result payload can make on its own.
    request: Mapping[str, Any] = field(default_factory=dict)
    status: SnapshotStatus = SnapshotStatus.COMPLETE
    warnings: tuple[str, ...] = ()
    #: Assigned by the store on insert. None means "not persisted yet"; it is
    #: never used as part of the fingerprint, so the same analysis fingerprints
    #: identically before and after it is saved.
    snapshot_id: str | None = None
    model_version: str = SNAPSHOT_MODEL_VERSION

    def __post_init__(self) -> None:
        if not isinstance(self.request, MappingProxyType):
            object.__setattr__(self, "request", freeze(self.request))

    def section(self, key: str) -> SnapshotSection | None:
        for s in self.sections:
            if s.key == key:
                return s
        return None

    def payload(self, key: str) -> Mapping[str, Any] | None:
        """The payload of a section that may be quoted, or None.

        Deliberately returns None for a section that exists but is not READY, so
        a caller that forgets to check the status still cannot put an
        uninterpretable number on a page.
        """
        s = self.section(key)
        if s is None or not s.status.quotable:
            return None
        return s.payload

    @property
    def missing(self) -> tuple[str, ...]:
        """Required sections that are not READY, in scope order."""
        required = SCOPE_SECTIONS.get(self.scope, ())
        out = []
        for key in required:
            s = self.section(key)
            if s is None or not s.status.quotable:
                out.append(key)
        return tuple(out)

    def fingerprint(self) -> dict[str, Any]:
        """What makes this snapshot the analysis it is, and nothing else.

        Excludes `created_at`, `snapshot_id` and every note or warning string.
        Two snapshots taken a week apart from unchanged inputs share a
        fingerprint, which is the property that makes "has anything actually
        changed?" answerable.
        """
        return {
            "snapshot_model_version": self.model_version,
            "scope": self.scope.value,
            "portfolio_version_id": self.source.portfolio_version_id,
            "response_id": self.source.response_id,
            "questionnaire_version": self.source.questionnaire_version,
            "benchmark_key": self.source.benchmark_key,
            "scenario_keys": list(self.source.scenario_keys),
            "target_version_id": self.source.target_version_id,
            "request": _canonical(self.request),
            "sections": [
                [s.key, s.status.value, s.config_hash] for s in sorted(self.sections, key=lambda x: x.key)
            ],
        }

    def config_hash(self) -> str:
        return _hash(self.fingerprint())

    def data_fingerprint(self) -> str | None:
        """One fingerprint over every section's own, or None if none has one.

        Composed rather than recomputed. A snapshot whose sections all agree
        about their data agrees with itself; a snapshot in which one section was
        computed against revised bars fingerprints differently even though every
        `config_hash` is unchanged. That is exactly the gap Phase 5 documented
        and could not close.
        """
        parts = [
            (s.key, s.data_fingerprint)
            for s in sorted(self.sections, key=lambda x: x.key)
            if s.data_fingerprint
        ]
        if not parts:
            return None
        return _hash({"data": parts})

    def as_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "model_version": self.model_version,
            "scope": self.scope.value,
            "created_at": self.created_at,
            "as_of": self.as_of,
            "status": self.status.value,
            "source": self.source.as_dict(),
            "request": sanitize(self.request),
            "warnings": list(self.warnings),
            "config_hash": self.config_hash(),
            "data_fingerprint": self.data_fingerprint(),
            "sections": [s.as_dict() for s in self.sections],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> AnalysisSnapshot:
        """Rehydrate a stored snapshot. **This is the read path.**

        No engine, no database, no clock. Everything the report needs was written
        when the snapshot was created, so reading one can never produce a number
        the original did not contain — which is the Phase 7 invariant that all
        the others rest on.
        """
        return cls(
            scope=SnapshotScope(raw.get("scope") or SnapshotScope.PORTFOLIO_ANALYSIS.value),
            source=SnapshotSource.from_dict(raw.get("source") or {}),
            created_at=str(raw.get("created_at") or ""),
            as_of=str(raw.get("as_of") or ""),
            sections=tuple(
                SnapshotSection.from_dict(s) for s in (raw.get("sections") or ())
            ),
            request=raw.get("request") or {},
            status=SnapshotStatus(raw.get("status") or SnapshotStatus.COMPLETE.value),
            warnings=tuple(raw.get("warnings") or ()),
            snapshot_id=raw.get("snapshot_id"),
            model_version=str(raw.get("model_version") or SNAPSHOT_MODEL_VERSION),
        )


# ============================================================ monitoring


class MonitorMetric(str, Enum):
    """What can be watched.

    Every member names a figure that already exists in a snapshot section, and
    `snapshot.metric_readings` is the only place the mapping from a member to a
    payload path lives. Monitoring computes nothing: a metric that no engine
    produces cannot be a member here, which is what stops a rule from quietly
    becoming a second risk model.
    """

    AGGREGATE_DRIFT = "aggregate_drift"
    MAX_HOLDING_DRIFT = "max_holding_drift"
    CASH_WEIGHT = "cash_weight"
    GROSS_EXPOSURE = "gross_exposure"
    NET_EXPOSURE = "net_exposure"
    REALIZED_VOLATILITY = "realized_volatility"
    MAX_DRAWDOWN = "max_drawdown"
    MODELED_VOLATILITY = "modeled_volatility"
    CONCENTRATION_FIRST = "concentration_first"
    MAX_RISK_CONTRIBUTION = "max_risk_contribution"
    SYSTEMATIC_SHARE = "systematic_share"
    ALIGNMENT_GAP = "alignment_gap"
    PORTFOLIO_RISK_SCORE = "portfolio_risk_score"
    WORST_SCENARIO_LOSS = "worst_scenario_loss"

    @property
    def section(self) -> str:
        return _METRIC_SECTION[self]

    @property
    def unit(self) -> str:
        return _METRIC_UNIT[self]

    @property
    def label(self) -> str:
        return _METRIC_LABEL[self]


_METRIC_SECTION: Mapping[MonitorMetric, str] = MappingProxyType(
    {
        MonitorMetric.AGGREGATE_DRIFT: "analytics",
        MonitorMetric.MAX_HOLDING_DRIFT: "analytics",
        MonitorMetric.CASH_WEIGHT: "analytics",
        MonitorMetric.GROSS_EXPOSURE: "analytics",
        MonitorMetric.NET_EXPOSURE: "analytics",
        MonitorMetric.REALIZED_VOLATILITY: "analytics",
        MonitorMetric.MAX_DRAWDOWN: "analytics",
        MonitorMetric.MODELED_VOLATILITY: "risk",
        MonitorMetric.CONCENTRATION_FIRST: "risk",
        MonitorMetric.MAX_RISK_CONTRIBUTION: "risk",
        MonitorMetric.SYSTEMATIC_SHARE: "risk",
        MonitorMetric.ALIGNMENT_GAP: "alignment",
        MonitorMetric.PORTFOLIO_RISK_SCORE: "alignment",
        MonitorMetric.WORST_SCENARIO_LOSS: "scenarios",
    }
)

#: `fraction` renders as a percentage; `points` is the Phase 5 1-99 axis;
#: `ratio` is a bare multiple. The unit is part of the metric, not of the
#: formatting, because a threshold of `0.25` on a fraction and `25` on points
#: are both "twenty-five" to a user and neither is to the arithmetic.
_METRIC_UNIT: Mapping[MonitorMetric, str] = MappingProxyType(
    {
        MonitorMetric.AGGREGATE_DRIFT: "fraction",
        MonitorMetric.MAX_HOLDING_DRIFT: "fraction",
        MonitorMetric.CASH_WEIGHT: "fraction",
        MonitorMetric.GROSS_EXPOSURE: "fraction",
        MonitorMetric.NET_EXPOSURE: "fraction",
        MonitorMetric.REALIZED_VOLATILITY: "fraction",
        MonitorMetric.MAX_DRAWDOWN: "fraction",
        MonitorMetric.MODELED_VOLATILITY: "fraction",
        MonitorMetric.CONCENTRATION_FIRST: "fraction",
        MonitorMetric.MAX_RISK_CONTRIBUTION: "fraction",
        MonitorMetric.SYSTEMATIC_SHARE: "fraction",
        MonitorMetric.ALIGNMENT_GAP: "points",
        MonitorMetric.PORTFOLIO_RISK_SCORE: "points",
        MonitorMetric.WORST_SCENARIO_LOSS: "fraction",
    }
)

_METRIC_LABEL: Mapping[MonitorMetric, str] = MappingProxyType(
    {
        MonitorMetric.AGGREGATE_DRIFT: "Aggregate drift",
        MonitorMetric.MAX_HOLDING_DRIFT: "Largest holding drift",
        MonitorMetric.CASH_WEIGHT: "Cash weight",
        MonitorMetric.GROSS_EXPOSURE: "Gross exposure",
        MonitorMetric.NET_EXPOSURE: "Net exposure",
        MonitorMetric.REALIZED_VOLATILITY: "Realized volatility",
        MonitorMetric.MAX_DRAWDOWN: "Maximum drawdown",
        MonitorMetric.MODELED_VOLATILITY: "Modeled volatility",
        MonitorMetric.CONCENTRATION_FIRST: "First principal component",
        MonitorMetric.MAX_RISK_CONTRIBUTION: "Largest risk contribution",
        MonitorMetric.SYSTEMATIC_SHARE: "Systematic share",
        MonitorMetric.ALIGNMENT_GAP: "Alignment gap",
        MonitorMetric.PORTFOLIO_RISK_SCORE: "Portfolio risk score",
        MonitorMetric.WORST_SCENARIO_LOSS: "Worst scenario loss",
    }
)


class MetricStatus(str, Enum):
    """Whether a reading may be compared against a threshold.

    `UNAVAILABLE` never becomes a number. Phase 5 established that an
    uninterpretable metric contributes *nothing and says so*, rather than
    contributing zero; a monitoring rule inherits the same rule, because a
    portfolio whose risk model failed is not a portfolio with zero volatility and
    an alert that stays quiet about it is worse than no alert.
    """

    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"

    @property
    def comparable(self) -> bool:
        return self is MetricStatus.AVAILABLE


@dataclass(frozen=True, slots=True)
class MetricReading:
    metric: MonitorMetric
    status: MetricStatus
    value: float | None = None
    note: str = ""
    #: Where in the snapshot this came from, for the screen to show.
    source: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric.value,
            "label": self.metric.label,
            "unit": self.metric.unit,
            "status": self.status.value,
            "value": _finite(self.value),
            "note": self.note,
            "source": self.source,
        }


class Operator(str, Enum):
    """The direction a threshold is crossed in.

    Two members, not six. `>=` and `>` differ only at exact equality, and a rule
    whose behaviour at the boundary depends on which of them an operator picked
    from a dropdown is a rule nobody can reason about. The boundary convention is
    fixed and documented once: `ABOVE` breaches at `value > threshold`, `BELOW`
    at `value < threshold`, so a value sitting exactly on its threshold is not a
    breach either way.
    """

    ABOVE = "above"
    BELOW = "below"


class TriggerMode(str, Enum):
    """Whether a rule fires on the crossing or on the condition.

    `EDGE` is the default and the one v1 recommends: an alert marks a change of
    state, so a book that has been over its volatility ceiling for a month
    produced one event, not thirty. `LEVEL` exists because some policies really
    do want a standing reminder, and making that a choice is better than making
    it a surprise.
    """

    EDGE = "edge"
    LEVEL = "level"


class RuleStatus(str, Enum):
    VALID = "valid"
    INVALID = "invalid"


@dataclass(frozen=True, slots=True)
class MonitoringRule:
    """A standing question about a portfolio. Never a result.

    Versioned and immutable. Editing a rule writes a new row sharing `rule_key`
    with a higher `rule_version`; the old row is kept, because an alert raised
    last month was raised against last month's threshold and a history that
    silently re-reads today's number is a history that lies about why it fired.

    `clear_threshold` is the hysteresis band and is optional. When present it
    must sit on the *quiet* side of `threshold`: for an `ABOVE` rule, below it.
    A rule that clears on the wrong side of its own trigger would flap forever,
    so `validate` refuses it rather than normalising it.
    """

    rule_key: str
    rule_version: int
    portfolio_id: str
    metric: MonitorMetric
    operator: Operator
    threshold: float
    name: str = ""
    clear_threshold: float | None = None
    trigger_mode: TriggerMode = TriggerMode.EDGE
    enabled: bool = True
    #: `current` follows whichever version is current at evaluation time;
    #: `pinned` always evaluates one version. Both are legitimate; what is not
    #: legitimate is a *stored evaluation* that leaves the choice open, which is
    #: why `MonitoringEvaluation` records the version it actually used.
    version_mode: str = "current"
    pinned_version_id: str | None = None
    rule_id: str | None = None
    created_at: str = ""
    model_version: str = MONITOR_MODEL_VERSION

    def validate(self) -> tuple[RuleStatus, str]:
        if not self.portfolio_id:
            return RuleStatus.INVALID, "A rule must name a portfolio."
        if not isinstance(self.threshold, (int, float)) or not math.isfinite(
            float(self.threshold)
        ):
            return RuleStatus.INVALID, "The threshold is not a finite number."
        if self.clear_threshold is not None:
            if not math.isfinite(float(self.clear_threshold)):
                return RuleStatus.INVALID, "The clearing level is not a finite number."
            if self.operator is Operator.ABOVE and self.clear_threshold >= self.threshold:
                return (
                    RuleStatus.INVALID,
                    "An above-rule must clear below its trigger, or it can never "
                    "clear.",
                )
            if self.operator is Operator.BELOW and self.clear_threshold <= self.threshold:
                return (
                    RuleStatus.INVALID,
                    "A below-rule must clear above its trigger, or it can never "
                    "clear.",
                )
        if self.version_mode not in ("current", "pinned"):
            return RuleStatus.INVALID, "Version mode must be current or pinned."
        if self.version_mode == "pinned" and not self.pinned_version_id:
            return RuleStatus.INVALID, "A pinned rule must name a version."
        return RuleStatus.VALID, ""

    @property
    def label(self) -> str:
        """The rule as a sentence, generated rather than typed.

        §16 forbids identifying a rule by prose. The corollary is that the prose
        has to be derived from the fields, so it cannot drift away from them.
        """
        return f"{self.metric.label} {self.operator.value} {_unit_text(self.threshold, self.metric.unit)}"

    def fingerprint(self) -> dict[str, Any]:
        return {
            "monitor_model_version": self.model_version,
            "metric": self.metric.value,
            "operator": self.operator.value,
            "threshold": self.threshold,
            "clear_threshold": self.clear_threshold,
            "trigger_mode": self.trigger_mode.value,
            "version_mode": self.version_mode,
            "pinned_version_id": self.pinned_version_id,
        }

    def config_hash(self) -> str:
        return _hash(self.fingerprint())

    def as_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "rule_key": self.rule_key,
            "rule_version": self.rule_version,
            "portfolio_id": self.portfolio_id,
            "name": self.name,
            "label": self.label,
            "metric": self.metric.value,
            "metric_label": self.metric.label,
            "unit": self.metric.unit,
            "operator": self.operator.value,
            "threshold": _finite(self.threshold),
            "clear_threshold": _finite(self.clear_threshold),
            "trigger_mode": self.trigger_mode.value,
            "enabled": self.enabled,
            "version_mode": self.version_mode,
            "pinned_version_id": self.pinned_version_id,
            "created_at": self.created_at,
            "config_hash": self.config_hash(),
            "model_version": self.model_version,
        }


class ConditionResult(str, Enum):
    """What the comparison said.

    Four values, and `HOLDING` is the one that matters. With hysteresis a value
    between the clearing level and the trigger is neither a breach nor a clear —
    it holds whatever state the last evaluation left. Modelling that as `CLEAR`
    would make every rule with a band clear the moment the metric came off its
    peak, which is the flapping the band exists to prevent.
    """

    BREACHED = "breached"
    CLEAR = "clear"
    HOLDING = "holding"
    UNAVAILABLE = "unavailable"


class EvaluationStatus(str, Enum):
    EVALUATED = "evaluated"
    METRIC_UNAVAILABLE = "metric_unavailable"
    SNAPSHOT_UNAVAILABLE = "snapshot_unavailable"
    RULE_INVALID = "rule_invalid"
    RULE_DISABLED = "rule_disabled"
    ERROR = "error"


class AlertTransition(str, Enum):
    OPENED = "opened"
    CLEARED = "cleared"
    REMINDER = "reminder"


@dataclass(frozen=True, slots=True)
class MonitoringEvaluation:
    """One immutable record of one rule being asked once.

    Yesterday's evaluation is never overwritten by today's — the table is
    append-only and the screen reads the newest row. That is what makes "when did
    this start?" answerable, and it is also what makes edge triggering possible
    at all: the previous state has to still exist to compare against.

    `portfolio_version_id` is recorded even for a rule in `current` mode. §50 is
    the whole reason: a rule may follow the current version, but an evaluation
    that says "current" and nothing else becomes wrong the moment a new version
    is saved.
    """

    rule_key: str
    rule_version: int
    rule_id: str | None
    portfolio_id: str
    evaluated_at: str
    status: EvaluationStatus
    reading: MetricReading
    condition: ConditionResult
    threshold: float | None = None
    clear_threshold: float | None = None
    operator: Operator | None = None
    portfolio_version_id: str | None = None
    portfolio_version_no: int | None = None
    snapshot_id: str | None = None
    snapshot_config_hash: str | None = None
    alert: AlertTransition | None = None
    note: str = ""
    evaluation_id: str | None = None
    model_version: str = MONITOR_MODEL_VERSION

    @property
    def fired(self) -> bool:
        return self.alert is not None

    def as_dict(self) -> dict[str, Any]:
        return {
            "evaluation_id": self.evaluation_id,
            "rule_id": self.rule_id,
            "rule_key": self.rule_key,
            "rule_version": self.rule_version,
            "portfolio_id": self.portfolio_id,
            "portfolio_version_id": self.portfolio_version_id,
            "portfolio_version_no": self.portfolio_version_no,
            "evaluated_at": self.evaluated_at,
            "status": self.status.value,
            "condition": self.condition.value,
            "threshold": _finite(self.threshold),
            "clear_threshold": _finite(self.clear_threshold),
            "operator": self.operator.value if self.operator else None,
            "snapshot_id": self.snapshot_id,
            "snapshot_config_hash": self.snapshot_config_hash,
            "alert": self.alert.value if self.alert else None,
            "note": self.note,
            "reading": self.reading.as_dict(),
            "model_version": self.model_version,
        }


@dataclass(frozen=True, slots=True)
class AlertEvent:
    """Something that happened. Written once, never revised.

    Deliberately duplicates the metric value, the threshold and the rule version
    rather than referring to them. A foreign key to a rule that can be superseded
    and a metric that will be recomputed tomorrow is not a record of an event;
    it is a query that happens to have been right once.
    """

    rule_key: str
    rule_version: int
    portfolio_id: str
    metric: MonitorMetric
    transition: AlertTransition
    value: float | None
    threshold: float
    operator: Operator
    created_at: str
    message: str
    portfolio_version_id: str | None = None
    portfolio_version_no: int | None = None
    snapshot_id: str | None = None
    evaluation_id: str | None = None
    rule_id: str | None = None
    alert_id: str | None = None
    acknowledged_at: str | None = None
    model_version: str = MONITOR_MODEL_VERSION

    def as_dict(self) -> dict[str, Any]:
        return {
            "alert_id": self.alert_id,
            "rule_id": self.rule_id,
            "rule_key": self.rule_key,
            "rule_version": self.rule_version,
            "portfolio_id": self.portfolio_id,
            "portfolio_version_id": self.portfolio_version_id,
            "portfolio_version_no": self.portfolio_version_no,
            "metric": self.metric.value,
            "metric_label": self.metric.label,
            "unit": self.metric.unit,
            "transition": self.transition.value,
            "value": _finite(self.value),
            "threshold": _finite(self.threshold),
            "operator": self.operator.value,
            "created_at": self.created_at,
            "acknowledged_at": self.acknowledged_at,
            "message": self.message,
            "snapshot_id": self.snapshot_id,
            "evaluation_id": self.evaluation_id,
            "model_version": self.model_version,
        }


# ============================================================ activity


class ActivityKind(str, Enum):
    """Durable event types.

    Every member is written at the moment the thing happens, by the code that
    does it. §27's prohibition is the reason the list is short: an activity feed
    assembled by looking at current state and inferring what must have occurred
    is a feed that invents history, and the inference is invisible once rendered.
    """

    SNAPSHOT_CREATED = "snapshot_created"
    REPORT_GENERATED = "report_generated"
    ALERT_OPENED = "alert_opened"
    ALERT_CLEARED = "alert_cleared"
    RULE_CREATED = "rule_created"
    RULE_UPDATED = "rule_updated"
    RULE_DISABLED = "rule_disabled"
    TRANSITION_CREATED = "transition_created"
    PROJECTION_CREATED = "projection_created"
    GOAL_SAVED = "goal_saved"
    #: Phase 8. An optimizer proposal turned into a portfolio version, by a person
    #: who clicked. Its own kind rather than a generic "portfolio edited", because
    #: how a version came to exist is the interesting part of the record.
    PROPOSAL_ADOPTED = "proposal_adopted"
    #: Somebody asked for current vendor data for one model and got an answer.
    #: Recorded here as well as in `data_refresh` because the two answer different
    #: questions: the table is the control's own state, this is the durable record
    #: that a person acted on this portfolio at this time, in the one feed that
    #: already carries every other such act. It is not inferred from a timestamp —
    #: §27's prohibition — it is written by the code that performs the fetch.
    DATA_REFRESHED = "data_refreshed"
    #: A client workbook was generated and downloaded. A deliverable left the
    #: building, which is the kind of act an audit trail exists for — and it is
    #: recorded here rather than inferred, for the same reason as every other
    #: member: a feed that deduces what must have happened invents history.
    WORKBOOK_EXPORTED = "workbook_exported"

    @property
    def group(self) -> str:
        return _ACTIVITY_GROUP[self]


_ACTIVITY_GROUP: Mapping[ActivityKind, str] = MappingProxyType(
    {
        ActivityKind.SNAPSHOT_CREATED: "SNAPSHOT",
        ActivityKind.REPORT_GENERATED: "REPORT",
        ActivityKind.ALERT_OPENED: "ALERT",
        ActivityKind.ALERT_CLEARED: "ALERT",
        ActivityKind.RULE_CREATED: "RULE",
        ActivityKind.RULE_UPDATED: "RULE",
        ActivityKind.RULE_DISABLED: "RULE",
        ActivityKind.TRANSITION_CREATED: "TRANSITION",
        ActivityKind.PROJECTION_CREATED: "PROJECTION",
        ActivityKind.GOAL_SAVED: "PROJECTION",
        ActivityKind.PROPOSAL_ADOPTED: "STRATEGY",
        ActivityKind.DATA_REFRESHED: "DATA",
        ActivityKind.WORKBOOK_EXPORTED: "REPORT",
    }
)


@dataclass(frozen=True, slots=True)
class ActivityEvent:
    kind: ActivityKind
    summary: str
    occurred_at: str
    portfolio_id: str | None = None
    portfolio_name: str | None = None
    ref_type: str = ""
    ref_id: str | None = None
    detail: Mapping[str, Any] = field(default_factory=dict)
    event_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "kind": self.kind.value,
            "group": self.kind.group,
            "summary": self.summary,
            "occurred_at": self.occurred_at,
            "portfolio_id": self.portfolio_id,
            "portfolio_name": self.portfolio_name,
            "ref_type": self.ref_type,
            "ref_id": self.ref_id,
            "detail": dict(self.detail),
        }


# ============================================================ drift


class DriftStatus(str, Enum):
    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class HoldingDrift:
    ticker: str
    target: float
    current: float

    @property
    def signed(self) -> float:
        return self.current - self.target

    @property
    def absolute(self) -> float:
        return abs(self.signed)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "target": _finite(self.target),
            "current": _finite(self.current),
            "signed": _finite(self.signed),
            "absolute": _finite(self.absolute),
        }


@dataclass(frozen=True, slots=True)
class PortfolioDrift:
    """Signed per-holding drift and one aggregate statistic.

    The aggregate is `0.5 * Σ|current − target|`, and the halving is what makes
    it mean something: every unit of overweight is matched by a unit of
    underweight somewhere, so the raw sum double-counts, and half of it is the
    fraction of the book a rebalance would actually have to trade. Reported
    alongside `absolute_sum` so the convention cannot be mistaken for the other
    one.

    Signs are preserved everywhere. A short that has become more negative has
    drifted *down*, and folding that into an absolute value would report a
    widening hedge and a growing long as the same event.
    """

    status: DriftStatus
    holdings: tuple[HoldingDrift, ...] = ()
    note: str = ""
    #: Cash is not a holding, and its drift is the residual of the others: the
    #: engine reads cash as `1 - Σw`, so it moves whenever anything else does.
    cash_target: float | None = None
    cash_current: float | None = None
    model_version: str = DRIFT_MODEL_VERSION
    #: Which reference the targets came from, named so nobody has to guess.
    reference: str = ""

    @property
    def absolute_sum(self) -> float:
        return math.fsum(h.absolute for h in self.holdings) + abs(
            (self.cash_current or 0.0) - (self.cash_target or 0.0)
        )

    @property
    def aggregate(self) -> float:
        return 0.5 * self.absolute_sum

    @property
    def largest(self) -> HoldingDrift | None:
        if not self.holdings:
            return None
        return max(self.holdings, key=lambda h: h.absolute)

    def as_dict(self) -> dict[str, Any]:
        largest = self.largest
        return {
            "status": self.status.value,
            "note": self.note,
            "reference": self.reference,
            "model_version": self.model_version,
            "aggregate": _finite(self.aggregate) if self.holdings else None,
            "absolute_sum": _finite(self.absolute_sum) if self.holdings else None,
            "largest_ticker": largest.ticker if largest else None,
            "largest_absolute": _finite(largest.absolute) if largest else None,
            "cash_target": _finite(self.cash_target),
            "cash_current": _finite(self.cash_current),
            "holdings": [h.as_dict() for h in
                         sorted(self.holdings, key=lambda h: -h.absolute)],
        }


# ============================================================ transition


class TradeAction(str, Enum):
    BUY = "buy"
    SELL = "sell"


class TradeIntent(str, Enum):
    """What the trade does to the position, in words.

    §31 forbids showing a negative buy and leaving the reader to infer a sell.
    The stronger form of the same rule is that BUY and SELL are not enough on a
    book with shorts: buying to cover and buying to open are the same sign and
    opposite intentions, and a blotter that says only "BUY" next to a short leg
    has told the reader almost nothing.
    """

    OPEN_LONG = "open_long"
    ADD_LONG = "add_long"
    TRIM_LONG = "trim_long"
    CLOSE_LONG = "close_long"
    OPEN_SHORT = "open_short"
    ADD_SHORT = "add_short"
    COVER_SHORT = "cover_short"
    CLOSE_SHORT = "close_short"
    #: Crossing zero in one trade: a long becoming a short or the reverse.
    FLIP_TO_SHORT = "flip_to_short"
    FLIP_TO_LONG = "flip_to_long"

    @property
    def label(self) -> str:
        return _INTENT_LABEL[self]


_INTENT_LABEL: Mapping[TradeIntent, str] = MappingProxyType(
    {
        TradeIntent.OPEN_LONG: "Open long",
        TradeIntent.ADD_LONG: "Add to long",
        TradeIntent.TRIM_LONG: "Trim long",
        TradeIntent.CLOSE_LONG: "Close long",
        TradeIntent.OPEN_SHORT: "Open short",
        TradeIntent.ADD_SHORT: "Add to short",
        TradeIntent.COVER_SHORT: "Cover short",
        TradeIntent.CLOSE_SHORT: "Close short",
        TradeIntent.FLIP_TO_SHORT: "Reverse to short",
        TradeIntent.FLIP_TO_LONG: "Reverse to long",
    }
)


class SharePolicy(str, Enum):
    """Whether a trade may be a fraction of a share.

    `position.quantity` is `numeric(24,8)`, so the schema permits fractions and
    `FRACTIONAL` reaches the target weights exactly. `WHOLE` truncates toward
    zero — never away, so rounding can only reduce a position and never
    manufacture one — and the weight error it introduces is reported rather than
    absorbed, because a blotter that rounds silently claims the target was hit.
    """

    FRACTIONAL = "fractional"
    WHOLE = "whole"


class TransitionStatus(str, Enum):
    AVAILABLE = "available"
    #: Both versions specify the same book. A real answer, not a failure.
    NO_TRADES = "no_trades"
    #: At least one traded name has no stored close, so its share count is
    #: withheld. Notional and cash are unaffected, which is why this is usable.
    MISSING_PRICES = "missing_prices"
    INVALID_NAV = "invalid_nav"
    EMPTY_VERSION = "empty_version"
    ERROR = "error"

    @property
    def usable(self) -> bool:
        return self in (
            TransitionStatus.AVAILABLE,
            TransitionStatus.NO_TRADES,
            TransitionStatus.MISSING_PRICES,
        )


@dataclass(frozen=True, slots=True)
class TradeLine:
    ticker: str
    action: TradeAction
    intent: TradeIntent
    #: None when the security has no stored close. The notional and the cash
    #: effect are still exact — both are weight arithmetic and need no price —
    #: so the line is reported with its share count withheld rather than the
    #: whole plan refused. What a price is needed for is the quantity, and a
    #: blotter that guessed one would be inventing the trade size.
    price: float | None
    start_weight: float
    target_weight: float
    start_quantity: float | None
    target_quantity: float | None
    #: Signed: positive buys, negative sells. The *displayed* quantity is
    #: `abs(delta_quantity)` beside an explicit action, never the signed number.
    delta_quantity: float | None
    delta_notional: float
    #: Cash out is negative. Selling a short raises cash; covering spends it.
    cash_impact: float
    #: Non-zero only under `WHOLE`: the weight the rounding left unfilled.
    residual_weight: float = 0.0
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "action": self.action.value,
            "intent": self.intent.value,
            "intent_label": self.intent.label,
            "price": _finite(self.price),
            "start_weight": _finite(self.start_weight),
            "target_weight": _finite(self.target_weight),
            "start_quantity": _finite(self.start_quantity),
            "target_quantity": _finite(self.target_quantity),
            "delta_quantity": _finite(self.delta_quantity),
            "quantity": (
                _finite(abs(self.delta_quantity))
                if self.delta_quantity is not None
                else None
            ),
            "delta_notional": _finite(self.delta_notional),
            "notional": _finite(abs(self.delta_notional)),
            "cash_impact": _finite(self.cash_impact),
            "residual_weight": _finite(self.residual_weight),
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class CashReconciliation:
    """Two checks by two different routes, because one route checks nothing.

    The first version of this type computed
    `identity_residual = (starting + proceeds − cost) − ending_cash` while
    `ending_cash` was *defined* as `starting + proceeds − cost`. That is `a − a`.
    It returned exactly zero for every input including a wrong one, and because
    `reconciled` short-circuited on it, a whole-share plan reported itself
    reconciled unconditionally — in the one policy where a rounding mistake was
    most likely. Review caught it; the docstring had claimed it would have caught
    the project's three earlier phantom-cash bugs, and it could not have caught
    any of them.

    So the two figures now come from genuinely different accounting:

    * `ending_cash` is the **cash route**: starting balance, plus what the sells
      raise, minus what the buys spend. It reads the cash column.
    * `positions_cash` is the **position route**: portfolio value minus the value
      of every holding after the trade, priced share by share. It reads the
      quantity and price columns and never touches a notional.

    They must agree. A sign error in a cash effect, a quantity that does not match
    its notional, a rounding that moved shares without moving money — each breaks
    one route and not the other. `target_residual` is a third and separate
    question: whether the plan actually reaches the target version's cash, which
    it does exactly under `FRACTIONAL` and does not under `WHOLE`.

    What this still cannot catch, stated because the last docstring overclaimed:
    a weight vector that was wrong before it arrived. If a caller hands in
    gross-normalised weights, both routes agree with each other and with the bad
    input. That defence lives in `pipeline.transition.version_weights`, which is
    the only place weights are resolved.
    """

    starting_cash: float
    sell_proceeds: float
    buy_cost: float
    ending_cash: float
    target_cash: float
    tolerance: float
    #: The independent route. None when a traded name has no price, since a
    #: position cannot be valued without one — and a check that silently skipped
    #: the unpriced name would be back to comparing a value with itself.
    positions_cash: float | None = None
    #: True only when the policy and the trade set promise the target exactly.
    exact_target: bool = True
    #: The largest gap rounding and skipped trades could account for. Under
    #: `WHOLE` the target is legitimately missed; it is not legitimately missed
    #: by more than one share of each traded name.
    expected_slack: float = 0.0

    @property
    def identity_residual(self) -> float | None:
        if self.positions_cash is None:
            return None
        return self.ending_cash - self.positions_cash

    @property
    def target_residual(self) -> float:
        return self.ending_cash - self.target_cash

    @property
    def reconciled(self) -> bool:
        residual = self.identity_residual
        if residual is not None and abs(residual) > self.tolerance:
            return False
        if self.exact_target:
            return abs(self.target_residual) <= self.tolerance
        # Rounded: the target is missed on purpose, but only by as much as the
        # rounding can explain. More than that is an error wearing a rounding's
        # clothes.
        return abs(self.target_residual) <= self.expected_slack + self.tolerance

    def as_dict(self) -> dict[str, Any]:
        return {
            "starting_cash": _finite(self.starting_cash),
            "sell_proceeds": _finite(self.sell_proceeds),
            "buy_cost": _finite(self.buy_cost),
            "ending_cash": _finite(self.ending_cash),
            "positions_cash": _finite(self.positions_cash),
            "target_cash": _finite(self.target_cash),
            "identity_residual": _finite(self.identity_residual),
            "target_residual": _finite(self.target_residual),
            "expected_slack": _finite(self.expected_slack),
            "reconciled": self.reconciled,
            "exact_target": self.exact_target,
            "tolerance": self.tolerance,
        }


@dataclass(frozen=True, slots=True)
class TransitionPlan:
    """What trades move one pinned version into another pinned version.

    Not an order ticket and not a recommendation. Both sides already exist; this
    type computes the difference between them and nothing else. There is no field
    for a suggested weight, an optimised allocation or an improvement, and adding
    one would be Phase 8 work arriving through the back door.

    `turnover` is one-way: half the traded notional over NAV, which is the same
    halving as the drift aggregate and for the same reason. `traded_notional`,
    `buy_notional` and `sell_notional` are all reported so the convention is
    checkable rather than trusted.
    """

    status: TransitionStatus
    source_portfolio_id: str
    source_version_id: str | None
    source_version_no: int | None
    target_portfolio_id: str
    target_version_id: str | None
    target_version_no: int | None
    valuation_date: str
    nav: float
    nav_source: str
    share_policy: SharePolicy
    lines: tuple[TradeLine, ...] = ()
    cash: CashReconciliation | None = None
    unpriced: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    note: str = ""
    model_version: str = TRANSITION_MODEL_VERSION

    @property
    def buy_notional(self) -> float:
        return math.fsum(
            abs(l.delta_notional) for l in self.lines if l.action is TradeAction.BUY
        )

    @property
    def sell_notional(self) -> float:
        return math.fsum(
            abs(l.delta_notional) for l in self.lines if l.action is TradeAction.SELL
        )

    @property
    def traded_notional(self) -> float:
        return self.buy_notional + self.sell_notional

    @property
    def turnover(self) -> float | None:
        if self.nav <= 0.0:
            return None
        return 0.5 * self.traded_notional / self.nav

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "note": self.note,
            "model_version": self.model_version,
            "source": {
                "portfolio_id": self.source_portfolio_id,
                "version_id": self.source_version_id,
                "version_no": self.source_version_no,
            },
            "target": {
                "portfolio_id": self.target_portfolio_id,
                "version_id": self.target_version_id,
                "version_no": self.target_version_no,
            },
            "valuation_date": self.valuation_date,
            "nav": _finite(self.nav),
            "nav_source": self.nav_source,
            "share_policy": self.share_policy.value,
            "trade_count": len(self.lines),
            "buy_notional": _finite(self.buy_notional),
            "sell_notional": _finite(self.sell_notional),
            "traded_notional": _finite(self.traded_notional),
            "turnover": _finite(self.turnover),
            "turnover_convention": "one_way_half_traded_notional_over_nav",
            "cash": self.cash.as_dict() if self.cash else None,
            "unpriced": list(self.unpriced),
            "warnings": list(self.warnings),
            "lines": [l.as_dict() for l in self.lines],
        }


# ============================================================ income and cost


class IncomeBasis(str, Enum):
    """What an income figure is a statement about.

    Only one member is implemented, and that is the point. `TRAILING_REALIZED`
    is what the stored dividend history supports: amounts that were actually
    paid, over a window that has already happened. `FORWARD_INDICATED` exists as
    a name so that the absence is visible in the type rather than only in a
    document — the vendor exposes a next-dividend date the ingest never fetches,
    so nothing in this system can honestly produce one.
    """

    TRAILING_REALIZED = "trailing_realized"
    FORWARD_INDICATED = "forward_indicated"


class IncomeStatus(str, Enum):
    AVAILABLE = "available"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class IncomeLine:
    ticker: str
    weight: float
    price: float | None
    #: Dividends per share over the trailing window, on the current share basis.
    dividends_per_share: float | None
    yield_on_price: float | None
    #: Contribution to the portfolio's yield: weight x yield.
    weighted_yield: float | None
    payments: int = 0
    covered: bool = True
    note: str = ""
    #: Whether this security's stored closes already include its dividends. When
    #: they do, Phase 2's return for it is a total return and this income is
    #: *already inside it* — quoting the two together as though they added would
    #: double-count. The flag exists so the screen can say which is which.
    return_includes_dividends: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "weight": _finite(self.weight),
            "price": _finite(self.price),
            "dividends_per_share": _finite(self.dividends_per_share),
            "yield_on_price": _finite(self.yield_on_price),
            "weighted_yield": _finite(self.weighted_yield),
            "payments": self.payments,
            "covered": self.covered,
            "note": self.note,
            "return_includes_dividends": self.return_includes_dividends,
        }


@dataclass(frozen=True, slots=True)
class CostLine:
    ticker: str
    weight: float
    expense_ratio: float | None
    weighted_expense: float | None
    covered: bool = True
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "weight": _finite(self.weight),
            "expense_ratio": _finite(self.expense_ratio),
            "weighted_expense": _finite(self.weighted_expense),
            "covered": self.covered,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class IncomeCostSummary:
    """Trailing income and fund expense, each with its own coverage.

    Two independent estimates that happen to be shown together, not one "cost of
    ownership" number. §38's warning is built into the type: there is no total
    field, because advisor fees, trading costs, spreads and tax are not here and
    a single sum would be read as though they were.
    """

    income_status: IncomeStatus
    cost_status: IncomeStatus
    basis: IncomeBasis = IncomeBasis.TRAILING_REALIZED
    window_start: str = ""
    window_end: str = ""
    income: tuple[IncomeLine, ...] = ()
    costs: tuple[CostLine, ...] = ()
    #: Fraction of gross weight the income estimate could see.
    income_coverage: float = 0.0
    cost_coverage: float = 0.0
    nav: float | None = None
    notes: tuple[str, ...] = ()
    model_version: str = INCOME_MODEL_VERSION

    @property
    def portfolio_yield(self) -> float | None:
        vals = [l.weighted_yield for l in self.income if l.weighted_yield is not None]
        if not vals:
            return None
        return math.fsum(vals)

    @property
    def expense_drag(self) -> float | None:
        vals = [l.weighted_expense for l in self.costs if l.weighted_expense is not None]
        if not vals:
            return None
        return math.fsum(vals)

    @property
    def income_amount(self) -> float | None:
        y = self.portfolio_yield
        if y is None or self.nav is None:
            return None
        return y * self.nav

    @property
    def expense_amount(self) -> float | None:
        e = self.expense_drag
        if e is None or self.nav is None:
            return None
        return e * self.nav

    def as_dict(self) -> dict[str, Any]:
        return {
            "income_status": self.income_status.value,
            "cost_status": self.cost_status.value,
            "basis": self.basis.value,
            "window_start": self.window_start,
            "window_end": self.window_end,
            "portfolio_yield": _finite(self.portfolio_yield),
            "income_amount": _finite(self.income_amount),
            "expense_drag": _finite(self.expense_drag),
            "expense_amount": _finite(self.expense_amount),
            "income_coverage": _finite(self.income_coverage),
            "cost_coverage": _finite(self.cost_coverage),
            "nav": _finite(self.nav),
            "notes": list(self.notes),
            "model_version": self.model_version,
            "income": [l.as_dict() for l in self.income],
            "costs": [l.as_dict() for l in self.costs],
        }


# ============================================================ tax


class TaxStatus(str, Enum):
    """Whether a tax transition figure exists, and if not, why not.

    `DATA_UNAVAILABLE` is the status this database actually returns, and the
    reason is recorded rather than smoothed over: no position carries a cost
    basis and the `tax_lot` table is empty. §39 is unambiguous about the
    alternative — an estimate built from price appreciation alone, or from a
    portfolio's inception price standing in for basis, is a fabrication that
    looks exactly like a calculation.
    """

    AVAILABLE = "available"
    PARTIAL = "partial"
    DATA_UNAVAILABLE = "data_unavailable"
    NO_SALES = "no_sales"
    ERROR = "error"


class LotSource(str, Enum):
    #: Rows in `tax_lot`: quantity, basis and open date per lot.
    TAX_LOT = "tax_lot"
    #: `position.cost_basis_per_share` + `position.entry_date`: one implied lot
    #: for the whole position. Coarser, and labelled so, but not invented — both
    #: fields are entered by the person who holds the position.
    POSITION_BASIS = "position_basis"


@dataclass(frozen=True, slots=True)
class TaxLine:
    ticker: str
    quantity_sold: float
    price: float
    proceeds: float
    cost_basis: float
    gain: float
    long_term: bool | None
    source: LotSource
    holding_days: int | None = None
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "quantity_sold": _finite(self.quantity_sold),
            "price": _finite(self.price),
            "proceeds": _finite(self.proceeds),
            "cost_basis": _finite(self.cost_basis),
            "gain": _finite(self.gain),
            "long_term": self.long_term,
            "source": self.source.value,
            "holding_days": self.holding_days,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class TaxTransitionEstimate:
    """Taxable gain exposure from a transition's sells. Not a tax bill.

    The distinction is load-bearing and §40 asks for it explicitly. Turning a
    gain into a tax figure needs a rate, and a rate needs an account tax status,
    a jurisdiction and a filing status — none of which exists anywhere in this
    schema. So this type reports gains and holds no rate, no bracket and no tax
    amount. A reader who wants the tax applies their own rate to a number whose
    derivation they can see.
    """

    status: TaxStatus
    reason: str = ""
    lines: tuple[TaxLine, ...] = ()
    #: Which requirements are met and which are not, so the screen can say
    #: exactly what would have to exist rather than "unavailable".
    requirements: Mapping[str, bool] = field(default_factory=dict)
    covered_sell_notional: float = 0.0
    total_sell_notional: float = 0.0
    model_version: str = TAX_MODEL_VERSION

    @property
    def short_term_gain(self) -> float:
        return math.fsum(l.gain for l in self.lines if l.long_term is False and l.gain > 0)

    @property
    def long_term_gain(self) -> float:
        return math.fsum(l.gain for l in self.lines if l.long_term is True and l.gain > 0)

    @property
    def realized_loss(self) -> float:
        return math.fsum(l.gain for l in self.lines if l.gain < 0)

    @property
    def net_gain(self) -> float:
        return math.fsum(l.gain for l in self.lines)

    @property
    def coverage(self) -> float | None:
        if self.total_sell_notional <= 0.0:
            return None
        return self.covered_sell_notional / self.total_sell_notional

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "reason": self.reason,
            "requirements": dict(self.requirements),
            "short_term_gain": _finite(self.short_term_gain),
            "long_term_gain": _finite(self.long_term_gain),
            "realized_loss": _finite(self.realized_loss),
            "net_gain": _finite(self.net_gain),
            "coverage": _finite(self.coverage),
            "covered_sell_notional": _finite(self.covered_sell_notional),
            "total_sell_notional": _finite(self.total_sell_notional),
            "tax_amount": None,
            "tax_amount_note": (
                "No tax figure is produced. A tax amount needs a rate, and a rate "
                "needs an account tax status, a jurisdiction and a filing status. "
                "None of the three is recorded anywhere in this system."
            ),
            "model_version": self.model_version,
            "lines": [l.as_dict() for l in self.lines],
        }


# ============================================================ goal projection


class GoalStatus(str, Enum):
    AVAILABLE = "available"
    INPUTS_INCOMPLETE = "inputs_incomplete"
    INPUTS_INVALID = "inputs_invalid"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class GoalInputs:
    """Every assumption behind a projection, stated by the person making it.

    Nothing here is derived, defaulted or inferred. There is no field this system
    can fill in from the questionnaire, the price history or the risk model, and
    that is deliberate: §41 forbids inventing an investor's goal, and §42 forbids
    reusing a realized CAGR as an expected return or the Phase 5 score as a
    volatility. The consequence is that a projection is unavailable until someone
    supplies these numbers, which is the honest state of a system that has never
    been told what the money is for.

    `expected_return` and `expected_volatility` are *arithmetic annual* figures
    describing the assumed process, not measurements of this portfolio. The
    screen says so, and `projection.py` never reads a Phase 2 or Phase 4 number.
    """

    starting_wealth: float
    goal_amount: float
    horizon_years: float
    expected_return: float
    expected_volatility: float
    annual_contribution: float = 0.0
    contribution_growth: float = 0.0
    annual_withdrawal: float = 0.0
    inflation: float = 0.0
    label: str = ""
    subject_type: str = "user"
    subject_id: str | None = None
    portfolio_id: str | None = None
    goal_id: str | None = None
    created_at: str = ""

    def validate(self) -> tuple[GoalStatus, tuple[str, ...]]:
        problems: list[str] = []
        for name, value in (
            ("starting_wealth", self.starting_wealth),
            ("goal_amount", self.goal_amount),
            ("horizon_years", self.horizon_years),
            ("expected_return", self.expected_return),
            ("expected_volatility", self.expected_volatility),
            ("annual_contribution", self.annual_contribution),
            ("contribution_growth", self.contribution_growth),
            ("annual_withdrawal", self.annual_withdrawal),
            ("inflation", self.inflation),
        ):
            if not isinstance(value, (int, float)) or not math.isfinite(float(value)):
                problems.append(f"{name}: not a finite number")
        if problems:
            return GoalStatus.INPUTS_INVALID, tuple(problems)
        if self.starting_wealth < 0.0:
            problems.append("starting_wealth: cannot be negative")
        if self.goal_amount <= 0.0:
            problems.append("goal_amount: must be above zero")
        if self.horizon_years <= 0.0:
            problems.append("horizon_years: must be above zero")
        if self.horizon_years > 100.0:
            problems.append("horizon_years: longer than a century is not modelled")
        if self.expected_volatility < 0.0:
            problems.append("expected_volatility: cannot be negative")
        if self.expected_volatility > 2.0:
            problems.append("expected_volatility: above 200% is outside the model")
        if self.expected_return < -0.99:
            problems.append("expected_return: below -99% is outside the model")
        if self.annual_contribution < 0.0:
            problems.append("annual_contribution: use withdrawal for outflows")
        if self.annual_withdrawal < 0.0:
            problems.append("annual_withdrawal: use contribution for inflows")
        if problems:
            return GoalStatus.INPUTS_INVALID, tuple(problems)
        return GoalStatus.AVAILABLE, ()

    def fingerprint(self) -> dict[str, Any]:
        return {
            "projection_model_version": PROJECTION_MODEL_VERSION,
            "starting_wealth": self.starting_wealth,
            "goal_amount": self.goal_amount,
            "horizon_years": self.horizon_years,
            "expected_return": self.expected_return,
            "expected_volatility": self.expected_volatility,
            "annual_contribution": self.annual_contribution,
            "contribution_growth": self.contribution_growth,
            "annual_withdrawal": self.annual_withdrawal,
            "inflation": self.inflation,
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "goal_id": self.goal_id,
            "label": self.label,
            "subject_type": self.subject_type,
            "subject_id": self.subject_id,
            "portfolio_id": self.portfolio_id,
            "created_at": self.created_at,
            "starting_wealth": _finite(self.starting_wealth),
            "goal_amount": _finite(self.goal_amount),
            "horizon_years": _finite(self.horizon_years),
            "expected_return": _finite(self.expected_return),
            "expected_volatility": _finite(self.expected_volatility),
            "annual_contribution": _finite(self.annual_contribution),
            "contribution_growth": _finite(self.contribution_growth),
            "annual_withdrawal": _finite(self.annual_withdrawal),
            "inflation": _finite(self.inflation),
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> GoalInputs:
        def f(key: str, default: float = 0.0) -> float:
            v = raw.get(key)
            try:
                return float(v)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return default

        return cls(
            starting_wealth=f("starting_wealth"),
            goal_amount=f("goal_amount"),
            horizon_years=f("horizon_years"),
            expected_return=f("expected_return"),
            expected_volatility=f("expected_volatility"),
            annual_contribution=f("annual_contribution"),
            contribution_growth=f("contribution_growth"),
            annual_withdrawal=f("annual_withdrawal"),
            inflation=f("inflation"),
            label=str(raw.get("label") or ""),
            subject_type=str(raw.get("subject_type") or "user"),
            subject_id=raw.get("subject_id"),
            portfolio_id=raw.get("portfolio_id"),
            goal_id=raw.get("goal_id"),
            created_at=str(raw.get("created_at") or ""),
        )


@dataclass(frozen=True, slots=True)
class WealthBand:
    """One point on the fan chart: the percentiles of wealth at a given year."""

    year: float
    p5: float
    p25: float
    p50: float
    p75: float
    p95: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "year": _finite(self.year),
            "p5": _finite(self.p5),
            "p25": _finite(self.p25),
            "p50": _finite(self.p50),
            "p75": _finite(self.p75),
            "p95": _finite(self.p95),
        }


@dataclass(frozen=True, slots=True)
class GoalProjection:
    """A modeled distribution of outcomes. Never an observation, never a promise.

    Structurally incapable of being read as history: there is no realized path,
    no actual return, no date range over which anything happened. Every field is
    a percentile or a probability of a *simulated* process, `evidence` says
    `modeled` in the payload, and the type has no field a measured figure could
    be written into — the same structural separation Phase 6 used to keep a
    replay and a shock apart.

    `depleted_paths` is reported because a fan chart cannot show it. A projection
    with withdrawals can reach its goal in the median and still run out of money
    in a quarter of its paths, and a median line alone would hide that entirely.
    """

    status: GoalStatus
    inputs: GoalInputs
    seed: int
    simulations: int
    steps_per_year: int
    probability_of_goal: float | None = None
    median_ending_wealth: float | None = None
    mean_ending_wealth: float | None = None
    percentiles: Mapping[str, float] = field(default_factory=dict)
    bands: tuple[WealthBand, ...] = ()
    #: Distribution of the shortfall against the goal, over paths that miss it.
    median_shortfall: float | None = None
    worst_shortfall: float | None = None
    shortfall_paths: int = 0
    depleted_paths: int = 0
    real_goal_amount: float | None = None
    problems: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    compute_ms: float | None = None
    model_version: str = PROJECTION_MODEL_VERSION

    def fingerprint(self) -> dict[str, Any]:
        out = dict(self.inputs.fingerprint())
        out["seed"] = self.seed
        out["simulations"] = self.simulations
        out["steps_per_year"] = self.steps_per_year
        out["distribution"] = "lognormal_iid"
        return out

    def config_hash(self) -> str:
        return _hash(self.fingerprint())

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "evidence": "modeled",
            "kind": "stochastic_projection",
            "inputs": self.inputs.as_dict(),
            "seed": self.seed,
            "simulations": self.simulations,
            "steps_per_year": self.steps_per_year,
            "distribution": "lognormal_iid",
            "probability_of_goal": _finite(self.probability_of_goal),
            "median_ending_wealth": _finite(self.median_ending_wealth),
            "mean_ending_wealth": _finite(self.mean_ending_wealth),
            "percentiles": {k: _finite(v) for k, v in self.percentiles.items()},
            "median_shortfall": _finite(self.median_shortfall),
            "worst_shortfall": _finite(self.worst_shortfall),
            "shortfall_paths": self.shortfall_paths,
            "depleted_paths": self.depleted_paths,
            "real_goal_amount": _finite(self.real_goal_amount),
            "problems": list(self.problems),
            "notes": list(self.notes),
            "compute_ms": _finite(self.compute_ms),
            "config_hash": self.config_hash(),
            "model_version": self.model_version,
            "bands": [b.as_dict() for b in self.bands],
        }


# ============================================================ reports


class ReportKind(str, Enum):
    PORTFOLIO_ANALYSIS = "portfolio_analysis"
    RISK = "risk"
    ALIGNMENT = "alignment"
    SCENARIO = "scenario"
    PROPOSAL = "proposal"

    @property
    def label(self) -> str:
        return _REPORT_LABEL[self]

    @property
    def scope(self) -> SnapshotScope:
        return _REPORT_SCOPE[self]


_REPORT_LABEL: Mapping[ReportKind, str] = MappingProxyType(
    {
        ReportKind.PORTFOLIO_ANALYSIS: "Portfolio analysis",
        ReportKind.RISK: "Risk",
        ReportKind.ALIGNMENT: "Investor alignment",
        ReportKind.SCENARIO: "Scenarios and stress",
        ReportKind.PROPOSAL: "Proposal",
    }
)

_REPORT_SCOPE: Mapping[ReportKind, SnapshotScope] = MappingProxyType(
    {
        ReportKind.PORTFOLIO_ANALYSIS: SnapshotScope.PORTFOLIO_ANALYSIS,
        ReportKind.RISK: SnapshotScope.RISK,
        ReportKind.ALIGNMENT: SnapshotScope.ALIGNMENT,
        ReportKind.SCENARIO: SnapshotScope.SCENARIO,
        ReportKind.PROPOSAL: SnapshotScope.PROPOSAL,
    }
)


class ReportStatus(str, Enum):
    READY = "ready"
    INCOMPLETE = "incomplete"
    GENERATION_ERROR = "generation_error"


@dataclass(frozen=True, slots=True)
class ReportRow:
    """One labelled figure, already formatted upstream into a string.

    Strings rather than numbers, on purpose. A report renders what the snapshot
    said; if a value arrives here as a float, some later template gets the chance
    to round it differently from the screen that produced it, and two documents
    quoting the same snapshot disagree in the last digit. Formatting happens once,
    in the composer, against the same helpers the screens use.
    """

    label: str
    value: str
    note: str = ""
    tone: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"label": self.label, "value": self.value, "note": self.note,
                "tone": self.tone}


@dataclass(frozen=True, slots=True)
class ReportBlock:
    """A group of rows, a table, or a paragraph — one visual unit."""

    kind: str
    heading: str = ""
    rows: tuple[ReportRow, ...] = ()
    columns: tuple[str, ...] = ()
    cells: tuple[tuple[str, ...], ...] = ()
    text: str = ""
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "heading": self.heading,
            "rows": [r.as_dict() for r in self.rows],
            "columns": list(self.columns),
            "cells": [list(c) for c in self.cells],
            "text": self.text,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class ReportSection:
    """One section of a report, carrying its own status.

    §14: a missing section is disclosed, never dropped. So a section with
    `status` other than READY still appears in `ReportModel.sections`, with its
    reason, and the renderer prints the reason where the figures would have been.
    A report that silently omits its risk section reads as a report about a book
    with no risk.
    """

    key: str
    heading: str
    status: SectionStatus
    reason: str = ""
    blocks: tuple[ReportBlock, ...] = ()
    #: Deterministic prose, derived from structured findings. Never free-form.
    findings: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "heading": self.heading,
            "status": self.status.value,
            "reason": self.reason,
            "findings": list(self.findings),
            "blocks": [b.as_dict() for b in self.blocks],
        }


@dataclass(frozen=True, slots=True)
class ReportModel:
    """The composed document, before any HTML exists.

    A pure function of one snapshot plus a template version. That is what makes
    a report reproducible: re-composing an old snapshot under the same template
    version yields the identical model, and under a *newer* template version
    yields the same numbers in a possibly different arrangement. Which of the two
    a stored report shows is recorded on the report row, never left to the reader
    to guess.
    """

    kind: ReportKind
    status: ReportStatus
    title: str
    snapshot_id: str | None
    snapshot_config_hash: str
    snapshot_data_fingerprint: str | None
    created_at: str
    as_of: str
    source: SnapshotSource
    sections: tuple[ReportSection, ...] = ()
    disclosures: tuple[str, ...] = ()
    template_version: str = REPORT_TEMPLATE_VERSION
    report_id: str | None = None
    note: str = ""

    @property
    def incomplete_sections(self) -> tuple[ReportSection, ...]:
        return tuple(s for s in self.sections if s.status is not SectionStatus.READY)

    def as_dict(self) -> dict[str, Any]:
        return {
            "report_id": self.report_id,
            "kind": self.kind.value,
            "kind_label": self.kind.label,
            "status": self.status.value,
            "title": self.title,
            "note": self.note,
            "snapshot_id": self.snapshot_id,
            "snapshot_config_hash": self.snapshot_config_hash,
            "snapshot_data_fingerprint": self.snapshot_data_fingerprint,
            "created_at": self.created_at,
            "as_of": self.as_of,
            "template_version": self.template_version,
            "source": self.source.as_dict(),
            "disclosures": list(self.disclosures),
            "incomplete": [s.key for s in self.incomplete_sections],
            "sections": [s.as_dict() for s in self.sections],
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ReportModel:
        """Rehydrate a stored report model without touching a snapshot.

        A report saved with `preserved` retention renders from this, so a
        document sent to a client is byte-stable against later template work.
        """
        return cls(
            kind=ReportKind(raw.get("kind") or ReportKind.PORTFOLIO_ANALYSIS.value),
            status=ReportStatus(raw.get("status") or ReportStatus.READY.value),
            title=str(raw.get("title") or ""),
            snapshot_id=raw.get("snapshot_id"),
            snapshot_config_hash=str(raw.get("snapshot_config_hash") or ""),
            snapshot_data_fingerprint=raw.get("snapshot_data_fingerprint"),
            created_at=str(raw.get("created_at") or ""),
            as_of=str(raw.get("as_of") or ""),
            source=SnapshotSource.from_dict(raw.get("source") or {}),
            sections=tuple(
                ReportSection(
                    key=str(s.get("key") or ""),
                    heading=str(s.get("heading") or ""),
                    status=SectionStatus(s.get("status") or SectionStatus.READY.value),
                    reason=str(s.get("reason") or ""),
                    findings=tuple(s.get("findings") or ()),
                    blocks=tuple(
                        ReportBlock(
                            kind=str(b.get("kind") or "rows"),
                            heading=str(b.get("heading") or ""),
                            rows=tuple(
                                ReportRow(
                                    label=str(r.get("label") or ""),
                                    value=str(r.get("value") or ""),
                                    note=str(r.get("note") or ""),
                                    tone=str(r.get("tone") or ""),
                                )
                                for r in (b.get("rows") or ())
                            ),
                            columns=tuple(b.get("columns") or ()),
                            cells=tuple(tuple(c) for c in (b.get("cells") or ())),
                            text=str(b.get("text") or ""),
                            note=str(b.get("note") or ""),
                        )
                        for b in (s.get("blocks") or ())
                    ),
                )
                for s in (raw.get("sections") or ())
            ),
            disclosures=tuple(raw.get("disclosures") or ()),
            template_version=str(raw.get("template_version") or REPORT_TEMPLATE_VERSION),
            report_id=raw.get("report_id"),
        )


class ReportRetention(str, Enum):
    """What a stored report shows when it is opened later.

    Both are defensible and the difference matters, so it is stored rather than
    implied. `PRESERVED` renders the model that was composed at generation time,
    which is what audit-quality reproducibility means: the document is what was
    sent. `RECOMPOSED` re-runs today's composer over the same snapshot — same
    numbers, current wording. Neither re-runs an engine.
    """

    PRESERVED = "preserved"
    RECOMPOSED = "recomposed"


# ============================================================ helpers


def freeze(value: Any) -> Any:
    """Make a JSON-shaped structure genuinely unmodifiable, all the way down.

    `@dataclass(frozen=True)` only blocks attribute *reassignment*. It does
    nothing about the dict an attribute already points at, so
    `snapshot.sections[0].payload["value"] = 999` succeeded silently on a type
    whose docstring called itself an immutable analytical record. Review found
    it: the guarantee the whole phase rests on was a claim rather than a
    mechanism.

    Mappings become `MappingProxyType`, sequences become tuples, scalars pass
    through. `sanitize` reverses it at the serialization boundary, so a frozen
    payload still round-trips through `json.dumps`.
    """
    if isinstance(value, Mapping):
        return MappingProxyType({k: freeze(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze(v) for v in value)
    return value


def _finite(value: object) -> float | None:
    """A float that JSON can carry, or None.

    Every Phase 7 payload passes through this. Starlette encodes with
    `allow_nan=False`, so a NaN escaping into a report is a bare 500 rather than
    a wrong number — which is the behaviour phases 2 through 6 chose and there is
    no reason for deliverables to be the exception.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        out = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(out):
        return None
    return out


def _canonical(value: Any) -> Any:
    """Sort mappings and stringify what json cannot, for stable hashing."""
    if isinstance(value, Mapping):
        return {str(k): _canonical(value[k]) for k in sorted(value, key=str)}
    if isinstance(value, (list, tuple)):
        return [_canonical(v) for v in value]
    if isinstance(value, (str, int, bool)) or value is None:
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return str(value)


def _hash(payload: Mapping[str, Any]) -> str:
    blob = json.dumps(_canonical(payload), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:32]


def _unit_text(value: float, unit: str) -> str:
    if unit == "fraction":
        return f"{value * 100:.2f}%"
    if unit == "points":
        return f"{value:+.0f} points" if value else "0 points"
    return f"{value:.4g}"


def sanitize(payload: Any) -> Any:
    """Sweep a whole payload for values JSON cannot carry.

    The same belt-and-braces pass phases 2, 4, 5 and 6 each apply at their
    boundary. Applied once at the pipeline edge rather than trusted from every
    `as_dict`, because one escapee is a 500 and the sweep costs microseconds.
    """
    if isinstance(payload, Mapping):
        # `dict(...)`, not the proxy: this is the serialization boundary, and
        # `json.dumps` cannot encode a MappingProxyType.
        return {k: sanitize(v) for k, v in payload.items()}
    if isinstance(payload, (list, tuple)):
        return [sanitize(v) for v in payload]
    if isinstance(payload, float):
        return payload if math.isfinite(payload) else None
    return payload


def percentile(sorted_values: Sequence[float], q: float) -> float:
    """Linear-interpolated percentile of an already-sorted sequence.

    `q` in [0, 1]. Written out rather than imported because `statistics.quantiles`
    uses a different convention (exclusive by default) and the difference shows
    up in the tails, which is exactly where a shortfall figure lives.
    """
    if not sorted_values:
        return float("nan")
    if len(sorted_values) == 1:
        return float(sorted_values[0])
    pos = q * (len(sorted_values) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return float(sorted_values[lo])
    frac = pos - lo
    return float(sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac)
