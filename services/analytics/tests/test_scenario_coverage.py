"""The coverage policy, the registry, and the result types. Pure, no database.

Coverage is where a historical replay is most likely to lie, because every wrong
answer here still produces a plausible number. The adversarial case that shaped
the policy is `test_a_long_short_book_can_be_fully_covered_on_net_and_barely_on_gross`.
"""

from __future__ import annotations

from datetime import date

import pytest

from ramos.scenarios import (
    COMPLETE_COVERAGE,
    HISTORICAL_WINDOWS,
    MINIMUM_GROSS_COVERAGE,
    SPINE_FLOOR,
    Coverage,
    Evidence,
    HistoricalReplay,
    HoldingCoverage,
    ScenarioKind,
    ScenarioStatus,
    definition,
    historical_scenarios,
    scenario,
    window,
)


def coverage_of(*holdings: tuple[str, float, bool], cash: float = 0.0) -> Coverage:
    rows = tuple(
        HoldingCoverage(ticker=t, weight=w, covered=c) for t, w, c in holdings
    )
    return Coverage(
        holdings=rows,
        net_covered=sum(w for _, w, c in holdings if c),
        gross_covered=sum(abs(w) for _, w, c in holdings if c),
        net_total=sum(w for _, w, _ in holdings),
        gross_total=sum(abs(w) for _, w, _ in holdings),
        cash_weight=cash,
    )


# ============================================================ the coverage policy


def test_a_fully_covered_book_is_complete():
    coverage = coverage_of(("A", 0.6, True), ("B", 0.4, True))
    assert coverage.complete
    assert coverage.status() is ScenarioStatus.AVAILABLE
    assert coverage.gross_share == pytest.approx(1.0)


def test_one_uncovered_holding_makes_the_result_partial():
    coverage = coverage_of(("A", 0.85, True), ("B", 0.15, False))
    assert not coverage.complete
    assert coverage.status() is ScenarioStatus.PARTIAL_COVERAGE
    assert coverage.gross_share == pytest.approx(0.85)
    assert [h.ticker for h in coverage.uncovered] == ["B"]


def test_too_little_coverage_reports_no_figure_at_all():
    coverage = coverage_of(("A", 0.5, True), ("B", 0.5, False))
    assert coverage.status() is ScenarioStatus.INSUFFICIENT_COVERAGE
    assert coverage.gross_share == pytest.approx(0.5)
    assert coverage.gross_share < MINIMUM_GROSS_COVERAGE


def test_an_empty_book_has_no_history_rather_than_no_coverage():
    assert Coverage().status() is ScenarioStatus.INSUFFICIENT_HISTORY


def test_a_long_short_book_can_be_fully_covered_on_net_and_barely_on_gross():
    """The coverage illusion, and the reason the threshold is set on gross.

    A book long 1.30 and short 0.30 where the short leg is a recent listing has
    100% of its *net* exposure covered — the two uncovered legs cancel — while a
    fifth of its gross exposure, and most of what makes it interesting, is
    missing. Reporting "100% covered" here would be true and useless.
    """
    coverage = coverage_of(
        ("LONG_OLD", 1.00, True),
        ("LONG_NEW", 0.30, False),
        ("SHORT_NEW", -0.30, False),
    )
    assert coverage.net_share == pytest.approx(1.0)
    assert coverage.gross_share == pytest.approx(1.00 / 1.60)
    assert coverage.status() is ScenarioStatus.INSUFFICIENT_COVERAGE, (
        "net coverage said the book was fully represented; gross must decide"
    )


def test_both_shares_are_always_reported():
    coverage = coverage_of(("A", 1.2, True), ("B", -0.2, False))
    payload = coverage.as_dict()
    assert "net_share" in payload and "gross_share" in payload
    assert payload["minimum_gross_coverage"] == MINIMUM_GROSS_COVERAGE


def test_the_thresholds_are_stated_rather_than_implied():
    assert 0.0 < MINIMUM_GROSS_COVERAGE < 1.0
    assert COMPLETE_COVERAGE < 1.0


def test_an_uncovered_holding_carries_its_reason():
    coverage = Coverage(
        holdings=(
            HoldingCoverage(
                ticker="NEW", weight=0.2, covered=False, reason="No stored session."
            ),
        ),
        gross_total=0.2,
    )
    assert coverage.uncovered[0].reason
    assert coverage.as_dict()["holdings"][0]["reason"]


# ================================================================== the registry


def test_every_shipped_window_starts_inside_the_stored_history():
    for w in HISTORICAL_WINDOWS:
        assert w.start >= SPINE_FLOOR, f"{w.key} begins before the spine does"
        assert w.start < w.end


def test_every_shipped_window_documents_its_dates():
    """A window whose boundaries are not justified is folklore with a date on it."""
    for w in HISTORICAL_WINDOWS:
        assert w.rationale, f"{w.key} does not say why its dates are its dates"
        assert w.description
        assert w.recovery_note, f"{w.key} does not say what happened after it"


def test_window_keys_are_unique():
    keys = [w.key for w in HISTORICAL_WINDOWS]
    assert len(keys) == len(set(keys))


def test_the_registry_names_what_it_cannot_replay():
    """An omission a reader cannot see is indistinguishable from an oversight."""
    payload = definition()
    names = [u["name"] for u in payload["unavailable_events"]]
    assert any("Dot-com" in n for n in names)
    for entry in payload["unavailable_events"]:
        assert entry["reason"]


def test_every_shipped_scenario_is_a_historical_replay():
    for s in historical_scenarios():
        assert s.kind is ScenarioKind.HISTORICAL_REPLAY
        assert s.evidence is Evidence.OBSERVED
        assert s.is_system
        assert s.validate() == ""


def test_a_scenario_can_be_looked_up_by_key():
    assert scenario("gfc_2008") is not None
    assert scenario("nope") is None
    assert window("covid_crash_2020") is not None


def test_two_windows_with_different_dates_are_different_scenarios():
    """The dates are the identity; the name is a label."""
    import dataclasses

    original = scenario("gfc_2008")
    moved = dataclasses.replace(
        original,
        window=dataclasses.replace(original.window, end=date(2009, 3, 10)),
    )
    assert original.config_hash() != moved.config_hash()


def test_renaming_a_scenario_does_not_change_its_identity():
    import dataclasses

    original = scenario("gfc_2008")
    renamed = dataclasses.replace(original, name="The Crash")
    assert original.config_hash() == renamed.config_hash()


# ================================================================ result types


def test_a_replay_carries_no_propagation_and_no_stressed_risk():
    """The type system separates observed from modeled; this checks it stayed that way."""
    fields = set(HistoricalReplay.__dataclass_fields__)
    assert not fields & {"propagation", "stressed_volatility", "moves", "assumptions"}
    assert "coverage" in fields and "path" in fields


def test_a_replay_is_always_observed():
    assert HistoricalReplay(scenario_key="k", portfolio_id="p").evidence is Evidence.OBSERVED


def test_a_replay_with_no_expectation_does_not_claim_to_be_narrowed():
    """The flag reads sessions, not dates, so an empty result is not a shortfall."""
    replay = HistoricalReplay(scenario_key="k", portfolio_id="p")
    assert replay.window_narrowed is False


def test_a_replay_is_narrowed_only_when_sessions_fall_short():
    complete = HistoricalReplay(
        scenario_key="k", portfolio_id="p", sessions=100, expected_sessions=100
    )
    short = HistoricalReplay(
        scenario_key="k", portfolio_id="p", sessions=97, expected_sessions=100
    )
    assert not complete.window_narrowed
    assert short.window_narrowed


def test_no_status_that_failed_is_ever_usable():
    """§48: a failure must never be readable as a result."""
    failures = [
        ScenarioStatus.INSUFFICIENT_COVERAGE,
        ScenarioStatus.INSUFFICIENT_HISTORY,
        ScenarioStatus.ILL_CONDITIONED,
        ScenarioStatus.INVALID_MATRIX,
        ScenarioStatus.INVALID_SCENARIO,
        ScenarioStatus.MISSING_SECURITY,
        ScenarioStatus.UNSUPPORTED,
        ScenarioStatus.ENGINE_ERROR,
    ]
    for status in failures:
        assert not status.usable
    assert ScenarioStatus.AVAILABLE.usable
    assert ScenarioStatus.PARTIAL_COVERAGE.usable
