"""Monitoring orchestration: one snapshot, N rules, N records, ≤N events.

The performance shape §49 asks for, made structural rather than promised. Rules on
one portfolio are grouped, the widest scope any of them needs is computed **once**,
and every rule reads its metric out of that single snapshot. A portfolio with
twelve rules runs one set of engines, not twelve, and the difference is roughly a
second against fifteen.

Grouping by scope rather than by metric is deliberate. A `modeled_volatility` rule
needs Phase 4 and an `aggregate_drift` rule needs only Phase 2, but the widest
scope subsumes the narrower ones, so one snapshot answers both. Computing the
narrowest scope per rule would be cheaper for a portfolio with one drift rule and
much more expensive for any portfolio with several.

**There is no scheduler in this application** — no cron, no background task, no
job runner, and Phase 7 does not add one. Evaluation happens when it is asked for:
from the Monitoring screen, or from the JSON route. That is stated on the screen
rather than implied by a "last evaluated" column that would otherwise read as
though something were running on its own.

Every evaluation is recorded, including the ones that decided nothing. A rule that
was disabled, whose metric was missing, or that sat inside its hysteresis band all
produce rows, because a gap in a rule's history should mean "the evaluator did not
run" and nothing else.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any

from ramos.db import deliverables as store
from ramos.deliverables import monitor
from ramos.deliverables import snapshot as snap
from ramos.deliverables.types import (
    SCOPE_SECTIONS,
    ActivityKind,
    AlertTransition,
    AnalysisSnapshot,
    ConditionResult,
    EvaluationStatus,
    MetricReading,
    MetricStatus,
    MonitoringEvaluation,
    MonitoringRule,
    MonitorMetric,
    Operator,
    SnapshotScope,
    TriggerMode,
    sanitize,
)
from ramos.pipeline import deliverables as pipeline

log = logging.getLogger(__name__)

#: Scope order from narrowest to widest, for picking one that answers every rule.
_SCOPE_ORDER = (
    SnapshotScope.PORTFOLIO_ANALYSIS,
    SnapshotScope.RISK,
    SnapshotScope.SCENARIO,
    SnapshotScope.ALIGNMENT,
)


def scope_for(metrics: set[MonitorMetric]) -> SnapshotScope:
    """The narrowest scope whose sections cover every metric asked for.

    A set spanning alignment *and* scenarios has no single scope that covers both
    — `ALIGNMENT` carries no scenario section and `SCENARIO` carries no alignment
    one — and rather than inventing a sixth scope, the wider of the two is chosen
    and the metrics it cannot answer come back `UNAVAILABLE` with the reason. A
    rule whose metric is out of scope reports that it could not be evaluated,
    which is true and visible, instead of quietly not existing.
    """
    needed = {m.section for m in metrics}
    for scope in _SCOPE_ORDER:
        if needed <= set(SCOPE_SECTIONS[scope]):
            return scope
    return SnapshotScope.ALIGNMENT


def evaluate_portfolio(
    conn: Any,
    portfolio_id: str,
    *,
    rules: list[MonitoringRule] | None = None,
    snapshot: AnalysisSnapshot | None = None,
    persist: bool = True,
) -> dict[str, Any]:
    """Evaluate every active rule on one portfolio against one fresh snapshot."""
    active = rules if rules is not None else store.active_rules(
        conn, portfolio_id=portfolio_id
    )
    if not active:
        return {
            "portfolio_id": portfolio_id,
            "snapshot_id": None,
            "evaluations": [],
            "alerts": [],
            "note": "No rules are defined for this portfolio.",
        }

    evaluated_at = pipeline.now_iso()
    evaluations: list[MonitoringEvaluation] = []
    alerts: list[dict[str, Any]] = []
    snapshots: dict[str | None, AnalysisSnapshot] = {}
    used: list[str] = []

    # Grouped by the version each rule watches, **not** by portfolio.
    #
    # Review found the earlier version taking a single pinned version from any
    # rule in the group and evaluating every rule against it — so one pinned rule
    # silently dragged its `current`-mode siblings onto an old version, and a
    # volatility ceiling meant to track the live book was answered from a
    # portfolio two edits ago with nothing on the page to show it. `current` and
    # `pinned` are different questions and they get different snapshots.
    for pin, group in _grouped(active).items():
        if snapshot is not None and pin is None:
            state = snapshot
        elif pin in snapshots:
            state = snapshots[pin]
        else:
            scope = scope_for({r.metric for r in group})
            state = pipeline.build_snapshot(
                conn, portfolio_id, scope=scope, version_no=_version_no(conn, pin)
            )
            snapshots[pin] = state

        snapshot_id = state.snapshot_id
        if persist and snapshot_id is None:
            snapshot_id = store.create_snapshot(conn, state)
            state = replace(state, snapshot_id=snapshot_id)
            snapshots[pin] = state
        if snapshot_id:
            used.append(snapshot_id)

        for rule in group:
            reading = _read(state, rule)
            prior = store.last_decisive(conn, rule.rule_key)
            evaluation, alert = monitor.evaluate(
                rule,
                reading,
                evaluated_at=evaluated_at,
                prior_open=prior,
                portfolio_version_id=state.source.portfolio_version_id,
                portfolio_version_no=state.source.portfolio_version_no,
                snapshot_id=snapshot_id,
                snapshot_config_hash=state.config_hash(),
            )
            evaluations.append(evaluation)

            if not persist:
                if alert:
                    alerts.append(alert.as_dict())
                continue

            evaluation_id = store.record_evaluation(conn, evaluation)
            if alert is None:
                continue
            alert_id = store.record_alert(conn, alert, evaluation_id=evaluation_id)
            alerts.append({**alert.as_dict(), "alert_id": alert_id})
            pipeline.log(
                conn,
                ActivityKind.ALERT_OPENED
                if alert.transition is not AlertTransition.CLEARED
                else ActivityKind.ALERT_CLEARED,
                alert.message,
                portfolio_id=rule.portfolio_id,
                portfolio_name=state.source.portfolio_name,
                ref_type="alert",
                ref_id=alert_id,
                detail={
                    "metric": rule.metric.value,
                    "rule_key": rule.rule_key,
                    "rule_version": rule.rule_version,
                    "transition": alert.transition.value,
                    "value": alert.value,
                    "threshold": alert.threshold,
                },
            )

    primary = snapshots.get(None) or (snapshot if snapshot is not None else None)
    if primary is None and snapshots:
        primary = next(iter(snapshots.values()))

    return sanitize(
        {
            "portfolio_id": portfolio_id,
            "portfolio_name": primary.source.portfolio_name if primary else "",
            "portfolio_version_no": (
                primary.source.portfolio_version_no if primary else None
            ),
            "snapshot_id": primary.snapshot_id if primary else None,
            "snapshot_ids": sorted(set(used)),
            "snapshot_scope": primary.scope.value if primary else None,
            "evaluated_at": evaluated_at,
            "rules_evaluated": len(active),
            "evaluations": [e.as_dict() for e in evaluations],
            "alerts": alerts,
        }
    )


def _grouped(rules: list[MonitoringRule]) -> dict[str | None, list[MonitoringRule]]:
    """Rules by the version they watch. `None` is "whatever is current"."""
    out: dict[str | None, list[MonitoringRule]] = {}
    for rule in rules:
        key = rule.pinned_version_id if rule.version_mode == "pinned" else None
        out.setdefault(key, []).append(rule)
    return out


def _version_no(conn: Any, version_id: str | None) -> int | None:
    if not version_id:
        return None
    row = conn.execute(
        "SELECT version_no FROM portfolio_version WHERE id = %s", (version_id,)
    ).fetchone()
    return row[0] if row else None


def _read(snapshot: AnalysisSnapshot, rule: MonitoringRule) -> MetricReading:
    """The rule's metric out of the snapshot, or a stated absence.

    Never a zero and never a False. §22's distinction is the whole point: a rule
    whose metric could not be produced has not been satisfied, it has not been
    evaluated, and those two are different facts about the portfolio.
    """
    try:
        return snap.reading(snapshot, rule.metric)
    except Exception as exc:  # pragma: no cover - defensive
        log.exception("metric %s could not be read", rule.metric.value)
        return MetricReading(
            metric=rule.metric,
            status=MetricStatus.UNAVAILABLE,
            note=f"The metric could not be read from this snapshot: {exc!s}",
        )


def evaluate_all(conn: Any, *, portfolio_ids: list[str] | None = None) -> list[dict[str, Any]]:
    """Every portfolio that has rules, one snapshot each, isolated from each other.

    A portfolio deleted out from under its rules raises `PortfolioNotFound`, and
    in a bare comprehension that would abort the sweep — every healthy portfolio
    after it silently going unevaluated for that run, with nothing to say which
    one broke or that the others were skipped. Each portfolio gets its own
    failure.
    """
    rules = store.active_rules(conn)
    grouped: dict[str, list[MonitoringRule]] = {}
    for rule in rules:
        if portfolio_ids and rule.portfolio_id not in portfolio_ids:
            continue
        grouped.setdefault(rule.portfolio_id, []).append(rule)

    out: list[dict[str, Any]] = []
    for pid, group in grouped.items():
        try:
            out.append(evaluate_portfolio(conn, pid, rules=group))
        except Exception as exc:  # noqa: BLE001 - reported per portfolio
            log.exception("monitoring sweep failed for %s", pid)
            out.append(
                {
                    "portfolio_id": pid,
                    "status": "evaluation_error",
                    "rules_evaluated": 0,
                    "evaluations": [],
                    "alerts": [],
                    "note": (
                        f"This portfolio could not be evaluated: "
                        f"{type(exc).__name__}: {exc!s}. Its rules were not asked, "
                        "which is different from their having been satisfied."
                    ),
                }
            )
    return out


# ============================================================ rule management


def create_rule(
    conn: Any,
    *,
    portfolio_id: str,
    metric: MonitorMetric,
    operator: Operator,
    threshold: float,
    name: str = "",
    clear_threshold: float | None = None,
    trigger_mode: TriggerMode = TriggerMode.EDGE,
    version_mode: str = "current",
    pinned_version_id: str | None = None,
    rule_key: str | None = None,
    user_id: str,
    portfolio_name: str = "",
) -> MonitoringRule:
    """Create a rule, or a new version of an existing one.

    Passing `rule_key` supersedes that rule rather than editing it. The old
    version stays in the table with its own threshold, so an alert raised against
    it a month ago is still explicable after somebody moves the number — which is
    the whole reason rules are versioned rather than mutable.
    """
    import uuid

    key = rule_key or str(uuid.uuid4())
    existing = store.rule_by_key(conn, key) if rule_key else None

    # A revision may change a threshold, a band or a trigger mode. It may not
    # change *what is being asked*. Evaluation history is keyed on `rule_key`, so
    # a version that switched metric would inherit the open/closed state left by
    # the old one — and emit a plausible-sounding "portfolio risk score returned
    # to 60" for a rule that had never been evaluated, clearing a breach that
    # belonged to a drift rule. A different question is a different rule.
    if existing is not None:
        if existing.metric is not metric:
            raise ValueError(
                f"This rule watches {existing.metric.label}. Changing what a rule "
                "measures makes it a different rule, and its alert history would "
                "carry over. Create a new rule instead."
            )
        if existing.portfolio_id != portfolio_id:
            raise ValueError(
                "A rule cannot be moved to another portfolio: its evaluation "
                "history describes the one it was created for."
            )

    draft = MonitoringRule(
        rule_key=key,
        rule_version=(existing.rule_version + 1) if existing else 1,
        portfolio_id=portfolio_id,
        metric=metric,
        operator=operator,
        threshold=threshold,
        name=name,
        clear_threshold=clear_threshold,
        trigger_mode=trigger_mode,
        version_mode=version_mode,
        pinned_version_id=pinned_version_id,
    )
    status, why = draft.validate()
    if status.value == "invalid":
        raise ValueError(why)

    saved = store.save_rule(conn, draft, user_id=user_id)
    pipeline.log(
        conn,
        ActivityKind.RULE_UPDATED if existing else ActivityKind.RULE_CREATED,
        f"{saved.name or saved.metric.label}: {saved.label}",
        portfolio_id=portfolio_id,
        portfolio_name=portfolio_name,
        ref_type="rule",
        ref_id=saved.rule_id,
        detail={
            "metric": saved.metric.value,
            "operator": saved.operator.value,
            "threshold": saved.threshold,
            "clear_threshold": saved.clear_threshold,
            "trigger_mode": saved.trigger_mode.value,
            "rule_version": saved.rule_version,
        },
    )
    return saved


def set_enabled(
    conn: Any, rule_key: str, enabled: bool, *, portfolio_name: str = ""
) -> bool:
    rule = store.rule_by_key(conn, rule_key)
    if rule is None:
        return False
    changed = store.set_rule_enabled(conn, rule_key, enabled)
    if changed:
        pipeline.log(
            conn,
            ActivityKind.RULE_CREATED if enabled else ActivityKind.RULE_DISABLED,
            f"{rule.name or rule.metric.label} {'resumed' if enabled else 'paused'}",
            portfolio_id=rule.portfolio_id,
            portfolio_name=portfolio_name,
            ref_type="rule",
            ref_id=rule.rule_id,
            detail={"enabled": enabled, "rule_key": rule_key},
        )
    return changed


# ============================================================ read model


def board(conn: Any, *, portfolio_id: str | None = None) -> dict[str, Any]:
    """Everything the Monitoring screen needs, in three queries.

    Deliberately not one query per rule. A screen that issued a query per rule
    would be the multiplicative work §49 warns about, arriving through the read
    path instead of the evaluation path.
    """
    rules = store.active_rules(conn, portfolio_id=portfolio_id)
    latest = store.latest_evaluations(conn, portfolio_id=portfolio_id)
    from ramos.pipeline import advisor as _advisor

    # Into the query, so the 25 are 25 the caller may actually see.
    _visible = _advisor.visible_ids(conn)
    alerts = store.list_alerts(
        conn, portfolio_id=portfolio_id, limit=25, visible_ids=_visible
    )
    # Per rule, whatever its age — not "whichever of the newest twenty-five
    # happens to belong to this rule". One chatty level-triggered rule used to
    # push a quiet rule's real standing alert out of the shared window, and the
    # board then showed that rule as having never fired.
    open_by_rule = store.standing_alerts(conn, portfolio_id=portfolio_id)

    rows = []
    for rule in rules:
        last = latest.get(rule.rule_key)
        standing = open_by_rule.get(rule.rule_key)
        rows.append(
            {
                **rule.as_dict(),
                "last_evaluation": last,
                "last_alert": standing,
                "state": _state(rule, last),
            }
        )
    # **The aggregate is restricted here, not at the two call sites.** With no
    # `portfolio_id` this answers for the whole workspace, so an advisor was
    # handed rules and alerts belonging to drafts -- the residue Pass 1 left
    # after closing the named-id path and the filter chips. One filter, at the
    # one function both the HTML board and `GET /api/monitoring` return from.
    # `alerts` were restricted in the query above. `rows` are rules, which come
    # from a different query and still carry secondary model references, so the
    # row-level pass stays for them.
    rows = _advisor.restrict_rows(conn, rows)
    alerts = _advisor.restrict_rows(conn, alerts)
    return sanitize({"rules": rows, "alerts": alerts})


def _state(rule: MonitoringRule, last: dict[str, Any] | None) -> str:
    """One word for the screen, derived rather than stored.

    `unevaluated` and `quiet` are different: one means nobody has asked, the
    other means the answer was no. Collapsing them would make a monitoring screen
    that has never run look like one where nothing is wrong.
    """
    if not rule.enabled:
        return "paused"
    if last is None:
        return "unevaluated"
    if last.get("status") != EvaluationStatus.EVALUATED.value:
        return "unavailable"
    condition = last.get("condition")
    if condition == ConditionResult.BREACHED.value:
        return "breached"
    if condition == ConditionResult.HOLDING.value:
        return "holding"
    return "quiet"
