"""Rule evaluation: boundaries, edges, bands, and the absences that are not zero.

Pure, no database. Everything here is one rule, one reading and the state the
last decisive evaluation left, which is the whole of the monitoring model.

The cases that matter are the ones where a plausible implementation is wrong in a
way nothing else would catch: a metric that could not be computed quietly reading
as "within threshold", an alert firing on every evaluation for a month, and a
hysteresis band that clears the moment the metric comes off its peak.
"""

from __future__ import annotations

import pytest

from ramos.deliverables import monitor
from ramos.deliverables.types import (
    AlertTransition,
    ConditionResult,
    EvaluationStatus,
    MetricReading,
    MetricStatus,
    MonitoringEvaluation,
    MonitoringRule,
    MonitorMetric,
    Operator,
    RuleStatus,
    TriggerMode,
)

AT = "2026-08-19T12:00:00+00:00"


def rule(**over) -> MonitoringRule:
    base = dict(
        rule_key="k",
        rule_version=1,
        portfolio_id="p",
        metric=MonitorMetric.MODELED_VOLATILITY,
        operator=Operator.ABOVE,
        threshold=0.25,
    )
    base.update(over)
    return MonitoringRule(**base)  # type: ignore[arg-type]


def reading(value: float | None, available: bool = True) -> MetricReading:
    return MetricReading(
        metric=MonitorMetric.MODELED_VOLATILITY,
        status=MetricStatus.AVAILABLE if available else MetricStatus.UNAVAILABLE,
        value=value,
        note="" if available else "The risk model could not be built.",
    )


def run(r: MonitoringRule, value: float | None, prior: bool | None, available=True):
    return monitor.evaluate(
        r, reading(value, available), evaluated_at=AT, prior_open=prior
    )


# ============================================================ the boundary


@pytest.mark.parametrize(
    "value,expected",
    [
        (0.2600, ConditionResult.BREACHED),
        (0.2501, ConditionResult.BREACHED),
        # Exactly on the threshold is not a breach. Stated once and symmetric:
        # equality never changes state, in either direction.
        (0.2500, ConditionResult.CLEAR),
        (0.2499, ConditionResult.CLEAR),
    ],
)
def test_an_above_rule_breaches_strictly_above_its_threshold(value, expected):
    assert monitor.condition(rule(), value) is expected


@pytest.mark.parametrize(
    "value,expected",
    [
        (0.24, ConditionResult.BREACHED),
        (0.25, ConditionResult.CLEAR),
        (0.26, ConditionResult.CLEAR),
    ],
)
def test_a_below_rule_is_the_mirror_image(value, expected):
    assert monitor.condition(rule(operator=Operator.BELOW), value) is expected


def test_a_below_rule_works_on_a_negative_threshold():
    """A drawdown worse than -30%. The sign is where this is easy to get wrong.

    `max_drawdown` is stored negative, so "worse than -30%" is *below* -0.30.
    An implementation reasoning about magnitudes would fire on -0.20.
    """
    r = rule(metric=MonitorMetric.MAX_DRAWDOWN, operator=Operator.BELOW, threshold=-0.30)
    assert monitor.condition(r, -0.35) is ConditionResult.BREACHED
    assert monitor.condition(r, -0.20) is ConditionResult.CLEAR


# ============================================================ edge triggering


def test_a_breach_opens_once_and_then_stays_quiet():
    _, first = run(rule(), 0.30, prior=None)
    assert first is not None and first.transition is AlertTransition.OPENED

    _, second = run(rule(), 0.31, prior=True)
    assert second is None, "a persisting breach must not re-alert"

    _, third = run(rule(), 0.40, prior=True)
    assert third is None


def test_returning_within_the_threshold_clears_once():
    _, cleared = run(rule(), 0.10, prior=True)
    assert cleared is not None and cleared.transition is AlertTransition.CLEARED

    _, quiet = run(rule(), 0.10, prior=False)
    assert quiet is None, "a rule that was never open cannot clear"


def test_crossing_again_opens_a_new_event():
    _, opened = run(rule(), 0.30, prior=False)
    assert opened is not None and opened.transition is AlertTransition.OPENED


def test_a_first_evaluation_of_a_quiet_rule_says_nothing():
    """Creating a rule on a healthy portfolio must not announce that it is healthy."""
    evaluation, alert = run(rule(), 0.10, prior=None)
    assert alert is None
    assert evaluation.condition is ConditionResult.CLEAR


def test_level_mode_repeats_and_says_so():
    _, first = run(rule(trigger_mode=TriggerMode.LEVEL), 0.30, prior=False)
    _, again = run(rule(trigger_mode=TriggerMode.LEVEL), 0.30, prior=True)
    assert first.transition is AlertTransition.OPENED
    assert again is not None and again.transition is AlertTransition.REMINDER, (
        "a repeat must be distinguishable from a fresh breach"
    )


# ============================================================ hysteresis


def test_inside_the_band_nothing_changes_in_either_direction():
    banded = rule(threshold=0.25, clear_threshold=0.24)

    # Coming down from a breach: still open, no event.
    holding, alert = run(banded, 0.245, prior=True)
    assert holding.condition is ConditionResult.HOLDING
    assert alert is None

    # Coming up from quiet: still quiet, no event.
    holding, alert = run(banded, 0.245, prior=False)
    assert holding.condition is ConditionResult.HOLDING
    assert alert is None


def test_the_band_is_what_stops_a_metric_flapping():
    """A metric oscillating either side of the trigger, with and without a band.

    Without a band this sequence produces six events. With one it produces one,
    which is the entire argument for the band existing.
    """
    oscillation = [0.251, 0.249, 0.251, 0.249, 0.251, 0.249]

    def count(r: MonitoringRule) -> int:
        events = 0
        open_now: bool | None = False
        for value in oscillation:
            result = monitor.condition(r, value)
            if result is ConditionResult.BREACHED and not open_now:
                events += 1
                open_now = True
            elif result is ConditionResult.CLEAR and open_now:
                events += 1
                open_now = False
        return events

    assert count(rule(threshold=0.25)) == 6
    assert count(rule(threshold=0.25, clear_threshold=0.24)) == 1


def test_exactly_on_the_clearing_level_holds_rather_than_clears():
    banded = rule(threshold=0.25, clear_threshold=0.24)
    assert monitor.condition(banded, 0.24) is ConditionResult.HOLDING
    assert monitor.condition(banded, 0.2399) is ConditionResult.CLEAR


def test_a_band_on_the_wrong_side_is_refused_rather_than_normalised():
    """A rule that could never clear is a bug, not a preference."""
    bad = rule(threshold=0.25, clear_threshold=0.30)
    status, why = bad.validate()
    assert status is RuleStatus.INVALID
    assert "clear below" in why

    bad_below = rule(operator=Operator.BELOW, threshold=0.25, clear_threshold=0.20)
    assert bad_below.validate()[0] is RuleStatus.INVALID


# ============================================================ absence


def test_an_unavailable_metric_is_not_a_clear():
    """The case §22 exists for, and the one most likely to be got wrong.

    A portfolio whose risk model failed is not a portfolio with zero volatility.
    Reading the absence as "within threshold" would resolve every standing alert
    on a book whose data went missing — at the moment they matter most.
    """
    evaluation, alert = run(rule(), None, prior=True, available=False)

    assert evaluation.status is EvaluationStatus.METRIC_UNAVAILABLE
    assert evaluation.condition is ConditionResult.UNAVAILABLE
    assert alert is None, "an absence must not close a standing alert"
    assert evaluation.reading.value is None
    assert "risk model" in evaluation.note


def test_an_unavailable_metric_does_not_open_one_either():
    _, alert = run(rule(), None, prior=False, available=False)
    assert alert is None


def test_the_open_state_scan_skips_everything_indecisive():
    """`open_state` reads the last *decisive* evaluation, not the last one.

    Without the skip, one unavailable reading or one value inside the band would
    reset the rule's memory, and the next real breach would fire a duplicate.
    History is newest-first, the order the store returns.
    """

    def ev(condition: ConditionResult) -> MonitoringEvaluation:
        return MonitoringEvaluation(
            rule_key="k",
            rule_version=1,
            rule_id=None,
            portfolio_id="p",
            evaluated_at=AT,
            status=EvaluationStatus.EVALUATED,
            reading=reading(0.3),
            condition=condition,
        )

    assert monitor.open_state([]) is None
    assert monitor.open_state([ev(ConditionResult.BREACHED)]) is True
    assert monitor.open_state([ev(ConditionResult.CLEAR)]) is False
    assert (
        monitor.open_state(
            [
                ev(ConditionResult.UNAVAILABLE),
                ev(ConditionResult.HOLDING),
                ev(ConditionResult.BREACHED),
            ]
        )
        is True
    )
    assert (
        monitor.open_state([ev(ConditionResult.HOLDING), ev(ConditionResult.HOLDING)])
        is None
    ), "nothing decisive has ever happened"


# ============================================================ the rule itself


def test_a_disabled_rule_is_recorded_and_does_not_fire():
    evaluation, alert = run(rule(enabled=False), 0.90, prior=False)
    assert evaluation.status is EvaluationStatus.RULE_DISABLED
    assert alert is None
    assert evaluation.condition is ConditionResult.UNAVAILABLE


def test_an_invalid_rule_reports_why_rather_than_evaluating():
    evaluation, alert = run(rule(threshold=float("nan")), 0.3, prior=False)
    assert evaluation.status is EvaluationStatus.RULE_INVALID
    assert alert is None
    assert "finite" in evaluation.note


def test_a_pinned_rule_must_name_a_version():
    assert rule(version_mode="pinned").validate()[0] is RuleStatus.INVALID
    assert (
        rule(version_mode="pinned", pinned_version_id="v").validate()[0]
        is RuleStatus.VALID
    )


def test_the_rule_label_is_generated_from_its_fields():
    """§16 forbids identifying a rule by prose, so the prose must be derived."""
    assert rule(threshold=0.25).label == "Modeled volatility above 25.00%"
    points = rule(metric=MonitorMetric.ALIGNMENT_GAP, threshold=15)
    assert points.label == "Alignment gap above +15 points"


def test_moving_a_threshold_moves_the_rules_fingerprint():
    assert rule(threshold=0.25).config_hash() != rule(threshold=0.26).config_hash()
    assert rule(threshold=0.25).config_hash() == rule(threshold=0.25).config_hash()
    # The name is not part of what the rule means.
    assert rule(name="a").config_hash() == rule(name="b").config_hash()


def test_the_alert_message_is_generated_and_carries_the_numbers():
    r = rule(threshold=0.25)
    opened = monitor.message(r, AlertTransition.OPENED, 0.3055)
    assert "30.55%" in opened and "25.00%" in opened and "above" in opened

    cleared = monitor.message(rule(threshold=0.25, clear_threshold=0.20),
                              AlertTransition.CLEARED, 0.19)
    assert "19.00%" in cleared and "20.00%" in cleared


def test_an_evaluation_records_the_version_it_actually_used():
    """§50. A rule may follow "current"; an evaluation may not."""
    evaluation, _ = monitor.evaluate(
        rule(version_mode="current"),
        reading(0.30),
        evaluated_at=AT,
        prior_open=False,
        portfolio_version_id="ver-7",
        portfolio_version_no=7,
        snapshot_id="snap-1",
    )
    assert evaluation.portfolio_version_id == "ver-7"
    assert evaluation.portfolio_version_no == 7
    assert evaluation.snapshot_id == "snap-1"


def test_an_alert_copies_the_threshold_rather_than_referring_to_it():
    """§25. The event must stay true after the rule is edited."""
    _, alert = run(rule(threshold=0.25, rule_version=3), 0.30, prior=False)
    assert alert is not None
    assert alert.threshold == 0.25
    assert alert.rule_version == 3
    assert alert.value == 0.30
    assert "25.00%" in alert.message
