"""The cockpit's disclosure layer. Pure, no database, no HTTP.

Deliberately not a second copy of `test_alignment_scoring.py`. The Ramos Risk
Score's own properties — monotonicity, bounds, concentration, leverage, hedges,
unusable matrices, withheld scores — are proven there, forty-odd tests of them,
because the score already existed before this phase and this phase surfaced it
rather than inventing it. Re-asserting them here would be duplication that makes
the suite slower and no safer.

What is new, and what this file covers, is the contract that keeps a *simplified*
screen honest: a figure that cannot state its own basis must not be
constructible, an absence must not be able to masquerade as a value, and a
scenario kind that contains no recovery must refuse to report one.
"""

from __future__ import annotations

import math

import pytest

from ramos.cockpit import assumptions, columns, scale
from ramos.cockpit.recovery import Recovery, RecoveryKind, from_replay, not_modeled
from ramos.cockpit.types import Evidence, NotAReading, Reading, ReadingStatus

# ============================================================ the Reading type


def test_a_figure_cannot_be_built_without_naming_its_evidence_and_source():
    """The refusal that makes "real data only" structural rather than a promise."""
    with pytest.raises(TypeError):
        Reading.of("k", "K", 1.0)  # type: ignore[call-arg]
    with pytest.raises(NotAReading):
        Reading.of("k", "K", 1.0, evidence=Evidence.MODELED, source="")


def test_a_value_cannot_be_absent_evidence():
    """`ABSENT` is for absences. A number that claims it is one is a bug."""
    with pytest.raises(NotAReading):
        Reading.of("k", "K", 1.0, evidence=Evidence.ABSENT, source="s")


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_a_non_finite_figure_is_refused_rather_than_encoded(bad):
    """Starlette encodes with `allow_nan=False`, so an escapee is a bare 500."""
    with pytest.raises(NotAReading):
        Reading.of("k", "K", bad, evidence=Evidence.MODELED, source="s")


@pytest.mark.parametrize("bad", [None, True, False, [], {}, object()])
def test_only_a_number_or_a_labelled_string_is_a_figure(bad):
    with pytest.raises(NotAReading):
        Reading.of("k", "K", bad, evidence=Evidence.MODELED, source="s")


def test_a_string_figure_has_to_say_it_is_text():
    with pytest.raises(NotAReading):
        Reading.of("k", "K", "n/a", evidence=Evidence.MODELED, source="s")
    ok = Reading.of(
        "k", "K", "quarterly", unit="text", evidence=Evidence.ASSUMED, source="s"
    )
    assert ok.value == "quarterly"


def test_an_unavailable_status_cannot_carry_a_value():
    """The single most important refusal in the file.

    A figure that is both present and unavailable is how a stale number survives
    a data outage: the status says one thing to a reviewer and the value says
    another to a reader.
    """
    for status in (ReadingStatus.UNAVAILABLE, ReadingStatus.FAILED):
        with pytest.raises(NotAReading):
            Reading.of(
                "k", "K", 1.0, evidence=Evidence.MODELED, source="s", status=status
            )


def test_an_absence_has_to_say_what_is_missing():
    with pytest.raises(NotAReading):
        Reading.unavailable("k", "K", why="")


def test_an_absence_carries_no_value_and_no_evidence():
    absent = Reading.unavailable("k", "K", why="No options data is stored.")
    assert absent.value is None
    assert absent.evidence is Evidence.ABSENT
    assert not absent.available
    assert "options" in absent.note


def test_an_absence_cannot_claim_to_be_available():
    for status in (ReadingStatus.AVAILABLE, ReadingStatus.PARTIAL):
        with pytest.raises(NotAReading):
            Reading.unavailable("k", "K", why="gone", status=status)


def test_partial_coverage_is_derived_and_not_left_to_a_caller():
    """A caller cannot accidentally present a 40%-covered figure as complete."""
    partial = Reading.of(
        "k", "K", 0.01, evidence=Evidence.OBSERVED, source="s", coverage=0.4
    )
    full = Reading.of(
        "k", "K", 0.01, evidence=Evidence.OBSERVED, source="s", coverage=1.0
    )
    none = Reading.of("k", "K", 0.01, evidence=Evidence.OBSERVED, source="s")
    assert partial.status is ReadingStatus.PARTIAL
    assert full.status is ReadingStatus.AVAILABLE
    assert none.status is ReadingStatus.AVAILABLE
    assert none.coverage is None, "no coverage is not the same as full coverage"


def test_not_applicable_is_a_third_thing():
    """A fund fee on a book of shares is not missing data."""
    reading = Reading.unavailable(
        "expense",
        "Fund expense",
        why="This book holds no funds.",
        status=ReadingStatus.NOT_APPLICABLE,
    )
    assert reading.status is ReadingStatus.NOT_APPLICABLE
    assert not reading.available


def test_a_reading_serializes_every_field_it_promises():
    payload = Reading.of(
        "k",
        "K",
        0.5,
        evidence=Evidence.OBSERVED,
        source="Phase 2",
        window="a to b",
        as_of="2026-01-01",
        coverage=0.9,
        method="how",
        note="n",
    ).as_dict()
    assert set(payload) == {
        "key", "label", "value", "unit", "evidence", "status", "source",
        "window", "as_of", "coverage", "method", "note",
    }
    assert payload["evidence"] == "observed"
    assert payload["status"] == "partial"


# ================================================================== recovery


def _replay(**over):
    base = {
        "kind": "historical_replay",
        "trough_day": "2020-03-23",
        "recovered_on": "2020-07-06",
        "path_days": ["2020-03-20", "2020-03-23", "2020-05-01", "2020-07-06"],
        "max_drawdown": -0.31,
        "effective_end": "2020-08-18",
    }
    base.update(over)
    return base


def test_a_recovered_replay_reports_sessions_and_calendar_time():
    rec = from_replay(_replay())
    assert rec.kind is RecoveryKind.RECOVERED
    assert rec.answered
    assert rec.sessions == 2, "sessions after the trough, up to and including recovery"
    assert rec.calendar_days == 105
    assert rec.months == pytest.approx(105 / 30.436875)


def test_a_window_that_ends_underwater_refuses_to_extrapolate():
    rec = from_replay(_replay(recovered_on=None))
    assert rec.kind is RecoveryKind.NOT_RECOVERED
    assert rec.sessions is None and rec.calendar_days is None and rec.months is None
    assert rec.window_end == "2020-08-18"
    assert "not estimated" in rec.note


def test_a_replay_with_no_path_is_not_measurable_rather_than_flat():
    rec = from_replay(_replay(path_days=[], trough_day=""))
    assert rec.kind is RecoveryKind.NOT_MEASURABLE
    assert rec.sessions is None
    assert "uncovered" in rec.note


def test_an_immediate_shock_never_invents_a_recovery():
    """A one-off move has a size and no duration, so it contains no path."""
    rec = not_modeled("immediate_shock")
    assert rec.kind is RecoveryKind.NOT_MODELED
    assert rec.sessions is None
    assert "no future return path" in rec.note


def test_a_risk_stress_has_nothing_to_recover_from():
    """Raising covariance says a book could move more, and nothing about direction."""
    rec = not_modeled("risk_stress")
    assert rec.kind is RecoveryKind.NOT_MODELED
    assert "no loss here to recover from" in rec.note


def test_a_non_replay_payload_is_routed_to_the_refusal():
    for kind in ("immediate_shock", "risk_stress"):
        assert from_replay({"kind": kind}).kind is RecoveryKind.NOT_MODELED


def test_a_malformed_date_does_not_raise():
    rec = from_replay(_replay(trough_day="not-a-date"))
    assert rec.kind is RecoveryKind.NOT_MEASURABLE


def test_recovery_is_never_negative():
    """Recovery before the trough would be a sign error, not a fast recovery."""
    rec = from_replay(_replay(trough_day="2020-07-06", recovered_on="2020-07-06"))
    assert rec.calendar_days == 0
    assert rec.months == 0.0
    assert rec.sessions == 0


# =============================================================== assumptions


def test_every_assumption_explains_how_it_was_produced():
    """The condition the brief set on the selector, asserted as a property."""
    for item in assumptions.assumptions_for(252):
        assert item.label and item.summary and item.method and item.rationale
        assert len(item.method) > 60, f"{item.key}: method is not an explanation"


def test_the_default_assumption_is_the_engine_default():
    """An unrecognized key must not select a shorter, flattering window."""
    catalogue = assumptions.assumptions_for(252)
    assert catalogue[0].key == assumptions.DEFAULT_KEY
    assert catalogue[0].lookback is None
    assert assumptions.assumption("nonsense").key == assumptions.DEFAULT_KEY
    assert assumptions.assumption("").lookback is None


def test_the_window_labels_are_derived_from_the_trading_day_convention():
    """So a label can never drift from the session count it names."""
    for days in (252, 260):
        by_key = {a.key: a for a in assumptions.assumptions_for(days)}
        assert by_key["trailing_1y"].lookback == days
        assert by_key["trailing_3y"].lookback == days * 3
        assert by_key["trailing_5y"].lookback == days * 5
        assert str(days * 3) in by_key["trailing_3y"].summary


def test_the_windows_are_strictly_ordered_shortest_last():
    lookbacks = [
        a.lookback
        for a in assumptions.assumptions_for(252)
        if a.basis is assumptions.AssumptionBasis.REALIZED and a.lookback
    ]
    assert lookbacks == sorted(lookbacks, reverse=True)


def test_there_is_no_forward_expected_return_assumption():
    """Nothing in this system produces one, so nothing may offer one.

    Asserted by name rather than by taste: an assumption whose text promises an
    expected return, a forecast or a capital market assumption would be offering
    a number no engine here can supply.
    """
    banned = ("expected return", "capital market", "forecast", "projected return")
    for item in assumptions.assumptions_for(252):
        haystack = f"{item.key} {item.label} {item.summary}".lower()
        for word in banned:
            assert word not in haystack, f"{item.key} offers {word!r}"


def test_the_implied_basis_is_offered_rather_than_hidden():
    keys = {a.key: a for a in assumptions.assumptions_for(252)}
    assert keys["implied"].basis is assumptions.AssumptionBasis.IMPLIED


# ==================================================================== columns


def test_every_holdings_column_names_the_engine_it_quotes():
    for column in columns.COLUMNS:
        assert column.label and column.short and column.source and column.method
        assert column.unit in ("fraction", "ratio", "count")
        assert column.evidence is not Evidence.ABSENT


def test_column_keys_are_unique_and_the_default_exists():
    keys = [c.key for c in columns.COLUMNS]
    assert len(keys) == len(set(keys))
    assert columns.DEFAULT_KEY in keys
    assert columns.column("nonsense").key == columns.DEFAULT_KEY


def test_no_column_is_a_ratio_this_system_does_not_compute():
    """The brief's "risk/reward" per holding is deliberately not a column.

    No engine produces a return-over-volatility ratio, so forming one here would
    be the invented metric the whole catalogue exists to prevent. It appears as a
    two-axis plot of two real numbers instead.
    """
    assert "risk_reward" not in {c.key for c in columns.COLUMNS}


def test_the_signed_columns_are_the_ones_whose_sign_carries_meaning():
    signed = {c.key for c in columns.COLUMNS if c.signed}
    assert {"weight", "risk_share", "effective", "contribution"} <= signed
    # A volatility and a fee are magnitudes; a negative one would be a bug, and
    # printing a plus sign in front of them suggests a direction they lack.
    assert not any(c.signed for c in columns.COLUMNS if c.key in ("volatility", "expense"))


# ====================================================================== scale


def test_the_axis_is_built_from_the_scoring_function_not_a_copy_of_it():
    """Every tick sits where `score_for_downside` puts it."""
    from ramos.alignment.scale import ANCHORS, score_for_downside

    axis = scale.axis()
    assert len(axis) == len(ANCHORS)
    for anchor, (downside, _score) in zip(axis, ANCHORS):
        assert anchor.downside == pytest.approx(downside)
        assert anchor.score == score_for_downside(downside)


def test_the_axis_ascends_and_spans_the_whole_track():
    axis = scale.axis()
    offsets = [a.offset for a in axis]
    assert offsets == sorted(offsets)
    assert offsets[0] == pytest.approx(0.0)
    assert offsets[-1] == pytest.approx(100.0)


def test_a_score_outside_the_scale_cannot_place_a_mark_outside_the_track():
    for value in (-50, 0, 1, 50, 99, 200):
        assert 0.0 <= scale.position(value) <= 100.0


def test_position_is_monotone_in_the_score():
    previous = -1.0
    for value in range(1, 100):
        here = scale.position(value)
        assert here > previous
        previous = here


def test_an_unrecognized_anchor_is_drawn_unlabelled_rather_than_mislabelled():
    """Adding an anchor upstream must not silently borrow a neighbour's name."""
    assert scale.ANCHOR_LABELS.get(0.37) is None
    labelled = [a for a in scale.axis() if a.label]
    assert len(labelled) == len(scale.ANCHOR_LABELS)


def test_the_major_ticks_are_a_subset_of_the_anchors():
    downsides = {a.downside for a in scale.axis()}
    assert scale.MAJOR <= downsides
    assert all(a.label for a in scale.axis() if a.major), "a major tick needs a name"
