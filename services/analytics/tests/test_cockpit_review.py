"""One regression per review finding on the cockpit.

Following the house pattern of `test_security_review.py`, `test_alignment_review.py`
and `test_scenario_review.py`: a finding that was fixed without a test is a finding
that comes back.

Five reviewers read this work in parallel. The two that mattered most both found
the same defect independently — the readings hardcoded `FAILED`, so a book with no
holdings was told an engine had crashed, and a crash inside the scoring model was
announced as "the risk model did not run". Everything below is a fix that was
actually applied, asserted at the level the mistake was made.
"""

from __future__ import annotations

import math

import pytest

from ramos.cockpit.types import (
    Evidence,
    NotAReading,
    Reading,
    ReadingStatus,
)

# ============================================ the type, not just its constructors


def test_a_reading_cannot_be_built_invalid_even_by_the_plain_constructor():
    """The module claimed a Reading "cannot be constructed" without its basis.

    That was true of `Reading.of` and `Reading.unavailable` and false of
    `Reading(...)`, which bypassed every check. The claim is now the type's.
    """
    with pytest.raises(NotAReading):
        Reading(
            key="x",
            label="X",
            value=float("inf"),
            evidence=Evidence.MODELED,
            status=ReadingStatus.AVAILABLE,
            source="s",
        )


def test_the_plain_constructor_refuses_a_value_under_an_unavailable_status():
    """The shape a stale number takes when a data source goes away."""
    for status in (ReadingStatus.UNAVAILABLE, ReadingStatus.FAILED, ReadingStatus.NOT_APPLICABLE):
        with pytest.raises(NotAReading):
            Reading(
                key="x",
                label="X",
                value=1.0,
                evidence=Evidence.MODELED,
                status=status,
                source="s",
            )


def test_the_plain_constructor_refuses_a_value_with_no_source():
    with pytest.raises(NotAReading):
        Reading(
            key="x",
            label="X",
            value=1.0,
            evidence=Evidence.MODELED,
            status=ReadingStatus.AVAILABLE,
            source="",
        )


def test_the_plain_constructor_refuses_a_status_that_promises_a_missing_value():
    with pytest.raises(NotAReading):
        Reading(
            key="x",
            label="X",
            value=None,
            status=ReadingStatus.AVAILABLE,
            source="s",
        )


def test_the_default_construction_is_still_a_valid_absence():
    """The dataclass defaults must not themselves trip the new validation."""
    empty = Reading(key="x", label="X")
    assert not empty.available
    assert empty.value is None
    assert empty.evidence is Evidence.ABSENT


# ================================== a failure, an absence, and a crash are three


def _risk_payload(*, volatility: float = 0.18) -> dict:
    """The minimum shape `score_portfolio` reads, with an available volatility."""
    return {
        "status": "ok",
        "config_hash": "deadbeef",
        "portfolio": {"id": "p", "name": "P", "version_no": 1},
        "conventions": {"portfolio_version_id": "v"},
        "decomposition": {
            "volatility": {
                "key": "volatility",
                "value": volatility,
                "status": "available",
                "note": "",
                "unit": "fraction",
            }
        },
    }


def test_a_crash_in_the_scoring_model_is_not_reported_as_a_missing_model():
    """The HIGH finding two reviewers reached independently.

    `_score_readings` was only ever told whether the *risk* engine failed. When
    scoring itself raised, the reader was told "the risk model did not run" — a
    false statement about the one figure the screen is built around.
    """
    from ramos.pipeline.cockpit import _score_readings
    from ramos.cockpit.assumptions import assumption

    readings = _score_readings(
        None,
        assumption("stored_history"),
        risk_window="a to b",
        as_of="2026-01-01",
        risk_failed=False,
        scoring_failed=True,
    )
    score = readings["risk_score"]
    assert score.status is ReadingStatus.FAILED
    assert "did not run" not in score.note
    assert "failed" in score.note.lower()
    # The range is the same measurement, so it must carry the same story.
    assert readings["probable_range"].status is ReadingStatus.FAILED


def test_a_book_with_no_risk_model_is_an_absence_and_not_a_failure():
    from ramos.pipeline.cockpit import _score_readings
    from ramos.cockpit.assumptions import assumption

    readings = _score_readings(
        None,
        assumption("stored_history"),
        risk_window="",
        as_of="",
        risk_failed=False,
        scoring_failed=False,
    )
    score = readings["risk_score"]
    assert score.status is ReadingStatus.UNAVAILABLE, (
        "an unscoreable book was being reported to the reader as a crash"
    )
    assert "not a low one" in score.note


def test_a_risk_engine_that_raised_is_reported_as_a_failure():
    from ramos.pipeline.cockpit import _score_readings
    from ramos.cockpit.assumptions import assumption

    readings = _score_readings(
        None,
        assumption("stored_history"),
        risk_window="",
        as_of="",
        risk_failed=True,
        scoring_failed=False,
    )
    assert readings["risk_score"].status is ReadingStatus.FAILED


def test_an_empty_book_is_not_told_its_income_engine_crashed():
    """`summary is None` covered both "nothing to price" and "something raised"."""
    from ramos.pipeline.cockpit import _income_readings

    absent = _income_readings(None, as_of="", window="", failed=False)
    assert absent["dividend"].status is ReadingStatus.UNAVAILABLE
    assert absent["expense"].status is ReadingStatus.UNAVAILABLE
    assert "no priced holdings" in absent["dividend"].note

    crashed = _income_readings(None, as_of="", window="", failed=True)
    assert crashed["dividend"].status is ReadingStatus.FAILED
    assert "failed" in crashed["dividend"].note.lower()


# ================================================ notes describe their own figure


def test_the_dividend_note_is_never_a_note_about_fund_fees():
    """`IncomeCostSummary.notes` is one ordered list shared by two sections.

    Taking `notes[:1]` captioned the dividend figure with whatever happened to be
    first, and a missing fund fee puts an expense warning in exactly that slot.
    """
    from ramos.pipeline.cockpit import _income_note

    notes = (
        "No expense ratio is stored for any fund in this book, so the fund "
        "expense drag is not estimated.",
        "15.0% of the book by gross weight is held in securities whose stored "
        "closes already include their dividends.",
        "Advisor fees, trading commissions, spreads and tax are not included.",
    )
    chosen = _income_note(notes)
    assert "expense" not in chosen.lower()
    assert "dividend" in chosen.lower()


def test_the_income_note_is_empty_rather_than_wrong_when_nothing_fits():
    from ramos.pipeline.cockpit import _income_note

    assert _income_note(()) == ""
    assert _income_note(("No expense ratio is stored for any fund.",)) == ""


# ============================================= nothing disappears without saying


def test_a_holding_the_plot_cannot_place_is_named_rather_than_dropped():
    """The scatter silently dropped holdings, then vanished with no explanation.

    A missing section is harder to notice than a missing number, because there is
    nothing left on the screen to look at.
    """
    from ramos.pipeline.cockpit import _scatter

    analytics = {
        "holdings": [
            {"ticker": "AAA", "own_return": 0.4, "target_weight": 0.5, "name": "A"},
            {"ticker": "BBB", "own_return": 0.2, "target_weight": 0.5, "name": "B"},
        ]
    }
    # Only one of the two has a modelled volatility.
    risk = {
        "decomposition": {
            "contributions": [{"ticker": "AAA", "standalone_volatility": 0.2}]
        }
    }
    points, excluded = _scatter(analytics, risk)
    assert [p["ticker"] for p in points] == ["AAA"]
    assert excluded == ("BBB",), "the dropped holding has to be named"


def test_a_holding_with_no_return_is_also_named():
    from ramos.pipeline.cockpit import _scatter

    analytics = {
        "holdings": [
            {"ticker": "AAA", "own_return": None, "target_weight": 0.5, "name": "A"},
        ]
    }
    risk = {
        "decomposition": {
            "contributions": [{"ticker": "AAA", "standalone_volatility": 0.2}]
        }
    }
    points, excluded = _scatter(analytics, risk)
    assert points == ()
    assert excluded == ("AAA",)


def test_the_weight_column_says_why_a_cell_is_blank():
    """Every other column branch set a note; this one produced a bare dash."""
    from ramos.cockpit import columns
    from ramos.pipeline.cockpit import _rows

    analytics = {"holdings": [{"ticker": "AAA", "target_weight": None, "name": "A"}]}
    rows = _rows(columns.column("weight"), analytics=analytics, risk=None, income=None)
    assert len(rows) == 1
    assert rows[0].metric is None
    assert rows[0].metric_note, "a blank cell with no reason is an unexplained dash"


def test_an_unreadable_weight_refuses_the_income_estimate_rather_than_zeroing_it():
    """`float(x or 0.0)` turned "we do not know this weight" into "this is 0%".

    That silently drops a holding out of every income figure while the figure goes
    on looking complete, which is the pattern `pipeline.transition` already
    refuses by name.
    """
    import ramos.pipeline.cockpit as pipeline
    import inspect

    source = inspect.getsource(pipeline.build)
    assert 'target_weight") or 0.0' not in source
    assert "no readable weight" in source


# ======================================================== the constant is not a lie


def test_the_quick_stats_order_lives_in_one_place():
    """A constant claimed to own the band's order and was never read."""
    import inspect

    from ramos.api import cockpit as screen
    from ramos.pipeline.cockpit import QUICK_STATS

    assert "risk_score" not in QUICK_STATS, (
        "the score is the focal object, not one figure in a band"
    )
    assert "probable_range" not in QUICK_STATS
    source = inspect.getsource(screen.render)
    assert "QUICK_STATS" in source, "the screen must read the constant that claims to own it"


def test_the_benchmark_absence_has_words_for_every_status_it_can_carry():
    """`benchmark_status` was computed and never rendered, so a leg showed a dash."""
    from ramos.api.cockpit import _BENCHMARK_WHY

    for status in ("insufficient_history", "engine_error", "unavailable"):
        assert _BENCHMARK_WHY.get(status), status
