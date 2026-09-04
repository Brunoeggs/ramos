"""Rule evaluation: one reading, one threshold, one immutable record.

The arithmetic is a comparison. Everything difficult here is about *state*.

**The boundary convention, fixed once.** `ABOVE` breaches at `value > threshold`
and `BELOW` at `value < threshold`. A value sitting exactly on its threshold is
not a breach. With a clearing level present, `ABOVE` clears at
`value < clear_threshold` and `BELOW` at `value > clear_threshold` — again strict,
so a value sitting exactly on either level changes nothing. Strict inequalities on
both sides mean equality is never a state change, in either direction, which is
the only version of this that is symmetric.

**Hysteresis needs a third answer.** Between the clearing level and the trigger a
rule is neither breached nor clear: it is `HOLDING`, and it keeps whatever state
the last decisive evaluation left. Calling that band `CLEAR` would clear every
banded rule the moment its metric came off the peak, which is the flapping the
band exists to prevent — the band would be decoration.

**An unavailable metric is not a clear.** If the risk model could not be built,
a standing volatility alert does not close: nothing has been learned about the
condition. So `METRIC_UNAVAILABLE` records the evaluation, emits no event, and
leaves the open state exactly as it was. Reading "unavailable" as "no longer
breached" would quietly resolve every alert on a portfolio whose data went
missing, which is the moment you most want them.

**Edge, by default.** An alert marks a change of state, so a book that has been
over its ceiling for a month produced one event rather than thirty. `LEVEL` mode
exists for policies that genuinely want a standing reminder; it is a per-rule
choice rather than a global behaviour, and a `REMINDER` transition is a distinct
value so a reader can tell a re-notification from a fresh breach.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

from ramos.deliverables.types import (
    AlertEvent,
    AlertTransition,
    ConditionResult,
    EvaluationStatus,
    MetricReading,
    MonitoringEvaluation,
    MonitoringRule,
    Operator,
    RuleStatus,
    TriggerMode,
    _unit_text,
)


def condition(rule: MonitoringRule, value: float) -> ConditionResult:
    """Where one value sits against one rule's levels. Pure, and the only place
    the inequalities are written."""
    breached = (
        value > rule.threshold
        if rule.operator is Operator.ABOVE
        else value < rule.threshold
    )
    if breached:
        return ConditionResult.BREACHED

    if rule.clear_threshold is None:
        # No band: anything that is not a breach is a clear. The two states
        # partition the line, so `HOLDING` cannot arise.
        return ConditionResult.CLEAR

    cleared = (
        value < rule.clear_threshold
        if rule.operator is Operator.ABOVE
        else value > rule.clear_threshold
    )
    return ConditionResult.CLEAR if cleared else ConditionResult.HOLDING


def open_state(history: Sequence[MonitoringEvaluation]) -> bool | None:
    """Whether the rule is currently breached, from its evaluation history.

    Scans back to the most recent *decisive* evaluation, skipping `HOLDING` and
    `UNAVAILABLE`. That is what makes the band and the missing-data case behave:
    neither of them is allowed to decide the open state, so both of them preserve
    it. Returns None when nothing decisive has ever been recorded.

    `history` is newest-first, which is the order the store returns.
    """
    for ev in history:
        if ev.condition is ConditionResult.BREACHED:
            return True
        if ev.condition is ConditionResult.CLEAR:
            return False
    return None


def evaluate(
    rule: MonitoringRule,
    r: MetricReading,
    *,
    evaluated_at: str,
    prior_open: bool | None,
    portfolio_version_id: str | None = None,
    portfolio_version_no: int | None = None,
    snapshot_id: str | None = None,
    snapshot_config_hash: str | None = None,
) -> tuple[MonitoringEvaluation, AlertEvent | None]:
    """One rule, one reading, one record — and at most one event.

    `prior_open` comes from `open_state` over the stored history, never from
    anything the caller computes about the current value. That separation is what
    makes duplicate suppression a property of the record rather than of whoever
    happens to be looping.
    """
    base = dict(
        rule_key=rule.rule_key,
        rule_version=rule.rule_version,
        rule_id=rule.rule_id,
        portfolio_id=rule.portfolio_id,
        evaluated_at=evaluated_at,
        reading=r,
        threshold=rule.threshold,
        clear_threshold=rule.clear_threshold,
        operator=rule.operator,
        portfolio_version_id=portfolio_version_id,
        portfolio_version_no=portfolio_version_no,
        snapshot_id=snapshot_id,
        snapshot_config_hash=snapshot_config_hash,
    )

    if not rule.enabled:
        # A disabled rule is recorded rather than skipped, so a gap in a rule's
        # history means "the evaluator did not run", not "somebody switched this
        # off and nobody wrote it down".
        return (
            MonitoringEvaluation(
                status=EvaluationStatus.RULE_DISABLED,
                condition=ConditionResult.UNAVAILABLE,
                note="This rule is switched off, so it was not compared.",
                **base,
            ),
            None,
        )

    valid, why = rule.validate()
    if valid is RuleStatus.INVALID:
        return (
            MonitoringEvaluation(
                status=EvaluationStatus.RULE_INVALID,
                condition=ConditionResult.UNAVAILABLE,
                note=why,
                **base,
            ),
            None,
        )

    if not r.status.comparable or r.value is None or not math.isfinite(r.value):
        return (
            MonitoringEvaluation(
                status=EvaluationStatus.METRIC_UNAVAILABLE,
                condition=ConditionResult.UNAVAILABLE,
                note=(
                    r.note
                    or f"{rule.metric.label} is not available, so nothing was "
                    "compared. Any standing alert stays open."
                ),
                **base,
            ),
            None,
        )

    result = condition(rule, r.value)
    transition = _transition(rule, result, prior_open)

    ev = MonitoringEvaluation(
        status=EvaluationStatus.EVALUATED,
        condition=result,
        alert=transition,
        note=_note(rule, result, r.value, prior_open),
        **base,
    )

    if transition is None:
        return ev, None

    return ev, AlertEvent(
        rule_key=rule.rule_key,
        rule_version=rule.rule_version,
        rule_id=rule.rule_id,
        portfolio_id=rule.portfolio_id,
        metric=rule.metric,
        transition=transition,
        value=r.value,
        threshold=rule.threshold,
        operator=rule.operator,
        created_at=evaluated_at,
        message=message(rule, transition, r.value),
        portfolio_version_id=portfolio_version_id,
        portfolio_version_no=portfolio_version_no,
        snapshot_id=snapshot_id,
    )


def _transition(
    rule: MonitoringRule, result: ConditionResult, prior_open: bool | None
) -> AlertTransition | None:
    was_open = bool(prior_open)

    if result is ConditionResult.BREACHED:
        if not was_open:
            return AlertTransition.OPENED
        return (
            AlertTransition.REMINDER
            if rule.trigger_mode is TriggerMode.LEVEL
            else None
        )

    if result is ConditionResult.CLEAR:
        # Only a rule that was actually open can close. A first-ever evaluation
        # of a quiet rule is not a clearing event, and emitting one would fill
        # the activity feed with the news that nothing is wrong.
        return AlertTransition.CLEARED if was_open else None

    # HOLDING: inside the band, or no decisive history. Nothing changed.
    return None


def _note(
    rule: MonitoringRule, result: ConditionResult, value: float, prior_open: bool | None
) -> str:
    v = _unit_text(value, rule.metric.unit)
    t = _unit_text(rule.threshold, rule.metric.unit)
    if result is ConditionResult.BREACHED:
        return f"{v} is {rule.operator.value} the {t} threshold."
    if result is ConditionResult.HOLDING:
        c = _unit_text(rule.clear_threshold or 0.0, rule.metric.unit)
        state = "open" if prior_open else "quiet"
        return (
            f"{v} is inside the band between {c} and {t}, so the rule stays {state}."
        )
    return f"{v} is within the {t} threshold."


def message(rule: MonitoringRule, transition: AlertTransition, value: float | None) -> str:
    """The alert's sentence, generated from its own fields.

    Deterministic and derived, never typed by a user and never written by a model.
    §11's rule for reports applies with more force to an alert, because an alert
    is read alone: if the sentence disagreed with the number beside it there
    would be nothing on the page to arbitrate.
    """
    v = _unit_text(value, rule.metric.unit) if value is not None else "an unknown value"
    t = _unit_text(rule.threshold, rule.metric.unit)
    name = rule.metric.label

    if transition is AlertTransition.OPENED:
        return f"{name} reached {v}, {rule.operator.value} the {t} threshold."
    if transition is AlertTransition.REMINDER:
        return f"{name} is still {v}, {rule.operator.value} the {t} threshold."
    clearing = (
        _unit_text(rule.clear_threshold, rule.metric.unit)
        if rule.clear_threshold is not None
        else t
    )
    return f"{name} returned to {v}, back inside {clearing}."
