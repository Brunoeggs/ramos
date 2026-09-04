"""Snapshot assembly and the one place a metric name becomes a payload path.

Two jobs, and the second is the load-bearing one.

**Assembly.** `build` takes sections that have already been computed and decides
the snapshot's status from its declared scope. Nothing here runs an engine; the
pipeline does that and hands the results over. Keeping assembly pure is what lets
`from_dict` and `build` produce the same kind of object, which is in turn what
lets the report composer be written once.

**Metric resolution.** `readings` is the only code in Phase 7 that knows where in
a payload a monitorable figure lives. Every rule, every evaluation, every alert
and every report threshold goes through it. The alternative — each consumer
reaching into `payload["decomposition"]["volatility"]["value"]` for itself — is
how a monitoring rule ends up comparing realized volatility against a threshold
someone set for the modeled one. They are different numbers by design (Phase 4's
first invariant), and nothing would have caught it.

Resolution has one rule, inherited from Phase 5: **a metric contributes only when
its own status says it is interpretable.** A section outside the snapshot's scope
yields `UNAVAILABLE` with a note saying so; a section that failed yields
`UNAVAILABLE` with the engine's reason; a metric whose own Phase 2/4 status is
not `available` yields `UNAVAILABLE` even though a number is sitting right there
in the JSON. None of them yields zero, and none of them yields False.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

from ramos.deliverables import drift as drift_mod
from ramos.deliverables.types import (
    SCOPE_SECTIONS,
    AnalysisSnapshot,
    MetricReading,
    MetricStatus,
    MonitorMetric,
    SectionStatus,
    SnapshotScope,
    SnapshotSection,
    SnapshotSource,
    SnapshotStatus,
)


def build(
    *,
    scope: SnapshotScope,
    source: SnapshotSource,
    created_at: str,
    sections: Sequence[SnapshotSection],
    request: Mapping[str, Any] | None = None,
    as_of: str = "",
    warnings: Sequence[str] = (),
) -> AnalysisSnapshot:
    """Assemble a snapshot and decide its status from its scope.

    `status` is derived from `SCOPE_SECTIONS`, never passed in. A caller that
    could set the status could mark an incomplete snapshot complete, and §14's
    requirement that a missing section be disclosed would then depend on the
    caller remembering to disclose it.
    """
    ordered = tuple(sections)
    required = SCOPE_SECTIONS.get(scope, ())

    errored = [s for s in ordered if s.key in required and s.status is SectionStatus.ERROR]
    absent = [
        key
        for key in required
        if (found := _find(ordered, key)) is None or not found.status.quotable
    ]

    if errored:
        status = SnapshotStatus.ERROR
    elif absent:
        status = SnapshotStatus.PARTIAL
    else:
        status = SnapshotStatus.COMPLETE

    notes = list(warnings)
    if absent:
        names = ", ".join(absent)
        notes.append(
            f"Incomplete snapshot: {names} "
            f"{'is' if len(absent) == 1 else 'are'} required by the "
            f"{scope.value.replace('_', ' ')} scope and not usable here."
        )

    return AnalysisSnapshot(
        scope=scope,
        source=source,
        created_at=created_at,
        as_of=as_of,
        sections=ordered,
        request=dict(request or {}),
        status=status,
        warnings=tuple(notes),
    )


def _find(sections: Sequence[SnapshotSection], key: str) -> SnapshotSection | None:
    for s in sections:
        if s.key == key:
            return s
    return None


# ============================================================ metric resolution


def readings(snapshot: AnalysisSnapshot) -> tuple[MetricReading, ...]:
    """Every metric this snapshot can answer for, available or not.

    Returns a reading for *every* member of `MonitorMetric`, including the ones
    this scope cannot answer. A monitoring screen that only listed the available
    ones would silently drop a rule whose metric stopped being computable, and the
    rule would look as though it had never been evaluated rather than as though
    its input had gone missing.
    """
    return tuple(reading(snapshot, m) for m in MonitorMetric)


def reading(snapshot: AnalysisSnapshot, metric: MonitorMetric) -> MetricReading:
    section_key = metric.section
    section = snapshot.section(section_key)

    if section is None:
        in_scope = section_key in SCOPE_SECTIONS.get(snapshot.scope, ())
        note = (
            f"The {section_key} section failed to attach to this snapshot."
            if in_scope
            else f"This snapshot's scope ({snapshot.scope.value.replace('_', ' ')}) "
            f"does not include {section_key}, so the figure was never computed."
        )
        return MetricReading(metric=metric, status=MetricStatus.UNAVAILABLE, note=note)

    if not section.status.quotable:
        return MetricReading(
            metric=metric,
            status=MetricStatus.UNAVAILABLE,
            note=(
                section.note
                or f"The {section_key} section is {section.status.value} in this snapshot."
            ),
            source=section_key,
        )

    payload = section.payload or {}
    try:
        value, note = _RESOLVERS[metric](payload)
    except Exception as exc:  # pragma: no cover - defensive
        return MetricReading(
            metric=metric,
            status=MetricStatus.UNAVAILABLE,
            note=f"The stored {section_key} payload could not be read: {exc!s}",
            source=section_key,
        )

    if value is None:
        return MetricReading(
            metric=metric,
            status=MetricStatus.UNAVAILABLE,
            note=note or f"{metric.label} is not available in this analysis.",
            source=section_key,
        )
    return MetricReading(
        metric=metric,
        status=MetricStatus.AVAILABLE,
        value=value,
        note=note,
        source=section_key,
    )


# ---------------------------------------------------------------- resolvers
#
# One function per metric, each taking the section payload and returning
# `(value, note)`. A None value means unavailable and the note says why. Written
# out one by one rather than driven by a path string, because several of them are
# not a lookup: drift is a computation over the holdings block, and the largest
# risk contribution has a sign convention that a generic path walker would get
# wrong.


def _metric(block: Any) -> tuple[float | None, str]:
    """Read one Phase 2/4/5 `Metric` wrapper, honouring its own status.

    The status check is the point. Every one of these blocks is
    `{"value": ..., "status": ..., "note": ...}`, and the value is present even
    when the status says it should not be read — an insufficient sample still
    produces a number. Phase 5 established that reading it anyway is how a
    figure nobody should quote ends up on a page; monitoring inherits the rule.
    """
    if not isinstance(block, Mapping):
        return None, "The figure is missing from the stored payload."
    status = block.get("status")
    if status is not None and status != "available":
        return None, str(block.get("note") or f"Reported as {status}.")
    value = block.get("value")
    if value is None or isinstance(value, bool):
        return None, str(block.get("note") or "No value.")
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None, "The stored value is not a number."
    if not math.isfinite(out):
        return None, "The stored value is not finite."
    return out, ""


def _plain(value: Any) -> tuple[float | None, str]:
    if value is None or isinstance(value, bool):
        return None, "No value."
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None, "The stored value is not a number."
    if not math.isfinite(out):
        return None, "The stored value is not finite."
    return out, ""


def _aggregate_drift(p: Mapping[str, Any]) -> tuple[float | None, str]:
    d = drift_mod.from_holdings(p.get("holdings") or ())
    if d.status.value != "available":
        return None, d.note
    return d.aggregate, "Half the summed absolute deviation from target, cash included."


def _max_holding_drift(p: Mapping[str, Any]) -> tuple[float | None, str]:
    d = drift_mod.from_holdings(p.get("holdings") or ())
    if d.status.value != "available":
        return None, d.note
    largest = d.largest
    if largest is None:
        return None, "This version has no holdings."
    return largest.absolute, f"{largest.ticker}, {'over' if largest.signed > 0 else 'under'}weight."


def _exposure(key: str) -> Any:
    def inner(p: Mapping[str, Any]) -> tuple[float | None, str]:
        # Drifted weights, not targets: the question a monitor asks is where the
        # book *is*, and the target is the thing it is being compared against.
        ex = drift_mod.exposures(p.get("holdings") or (), key="final_weight")
        if ex is None:
            return None, (
                "At least one holding has no usable weight in this analysis, so "
                "the book's exposure cannot be totalled."
            )
        return _plain(ex.get(key))

    return inner


def _max_risk_contribution(p: Mapping[str, Any]) -> tuple[float | None, str]:
    """The largest *signed* share of modeled volatility.

    Signed, because Phase 4's second invariant says so: a hedge contributes
    negatively and a share may exceed 100%. Taking the largest magnitude would
    report a well-hedged book's hedge as its biggest risk, which is the opposite
    of what it is.
    """
    block = p.get("decomposition")
    if not isinstance(block, Mapping):
        return None, "No decomposition in this payload."
    if block.get("status") not in (None, "available") or block.get("available") is False:
        return None, str(block.get("note") or "The decomposition is not available.")
    rows = block.get("contributions") or ()
    shares = [
        float(r["share"])
        for r in rows
        if isinstance(r, Mapping)
        and r.get("share") is not None
        and not isinstance(r.get("share"), bool)
        and math.isfinite(float(r["share"]))
    ]
    if not shares:
        return None, "No risk contributions were computed."
    top = max(shares)
    who = next(
        (str(r.get("ticker")) for r in rows
         if isinstance(r, Mapping) and r.get("share") == top),
        "",
    )
    return top, f"{who}, as a share of modeled volatility. Signs are preserved."


def _concentration_first(p: Mapping[str, Any]) -> tuple[float | None, str]:
    block = p.get("concentration")
    if not isinstance(block, Mapping):
        return None, "No PCA concentration in this payload."
    return _plain(block.get("first"))


def _alignment_gap(p: Mapping[str, Any]) -> tuple[float | None, str]:
    if p.get("status") != "available":
        return None, (
            f"The alignment assessment is {p.get('status') or 'unavailable'}, so "
            "there is no gap to compare."
        )
    return _plain(p.get("gap"))


def _portfolio_risk_score(p: Mapping[str, Any]) -> tuple[float | None, str]:
    block = p.get("portfolio_score")
    if not isinstance(block, Mapping):
        return None, "No portfolio risk score in this payload."
    if block.get("status") not in (None, "available"):
        return None, str(block.get("note") or f"Reported as {block.get('status')}.")
    return _plain(block.get("score"))


def _worst_scenario_loss(p: Mapping[str, Any]) -> tuple[float | None, str]:
    """The worst cumulative return across the snapshot's usable replays.

    Reads only replays whose own Phase 6 status is usable, and only the
    `cumulative_return` a replay actually measured. A shock's impact is not
    eligible: it is an *assumed* figure, and a threshold that fired on the number
    a user typed into a form would be monitoring the form.
    """
    runs = p.get("runs")
    if not isinstance(runs, Sequence):
        return None, "No scenario runs in this payload."
    losses: list[tuple[float, str]] = []
    for run in runs:
        if not isinstance(run, Mapping):
            continue
        replay = run.get("replay")
        if not isinstance(replay, Mapping):
            continue
        if replay.get("status") not in ("available", "partial_coverage"):
            continue
        value = replay.get("cumulative_return")
        if value is None or isinstance(value, bool):
            continue
        try:
            v = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(v):
            losses.append((v, str(replay.get("scenario_key") or "")))
    if not losses:
        return None, (
            "No historical replay in this snapshot produced a usable return, so "
            "there is no measured worst case."
        )
    worst, key = min(losses, key=lambda pair: pair[0])
    return worst, f"Measured over the {key.replace('_', ' ')} window."


_RESOLVERS: Mapping[MonitorMetric, Any] = {
    MonitorMetric.AGGREGATE_DRIFT: _aggregate_drift,
    MonitorMetric.MAX_HOLDING_DRIFT: _max_holding_drift,
    MonitorMetric.CASH_WEIGHT: _exposure("cash_weight"),
    MonitorMetric.GROSS_EXPOSURE: _exposure("gross_exposure"),
    MonitorMetric.NET_EXPOSURE: _exposure("net_exposure"),
    MonitorMetric.REALIZED_VOLATILITY: lambda p: _metric(
        (p.get("risk") or {}).get("volatility")
    ),
    MonitorMetric.MAX_DRAWDOWN: lambda p: _metric(
        (p.get("drawdown") or {}).get("max_drawdown")
    ),
    MonitorMetric.MODELED_VOLATILITY: lambda p: _metric(
        (p.get("decomposition") or {}).get("volatility")
    ),
    MonitorMetric.CONCENTRATION_FIRST: _concentration_first,
    MonitorMetric.MAX_RISK_CONTRIBUTION: _max_risk_contribution,
    MonitorMetric.SYSTEMATIC_SHARE: lambda p: _metric(
        (p.get("factor") or {}).get("systematic_share")
    ),
    MonitorMetric.ALIGNMENT_GAP: _alignment_gap,
    MonitorMetric.PORTFOLIO_RISK_SCORE: _portfolio_risk_score,
    MonitorMetric.WORST_SCENARIO_LOSS: _worst_scenario_loss,
}

# A member added to `MonitorMetric` without a resolver would silently read as
# unavailable forever. Caught at import instead.
assert set(_RESOLVERS) == set(MonitorMetric), "every metric needs a resolver"
