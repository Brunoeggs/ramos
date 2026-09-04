"""Brinson-Fachler attribution, overlap and the verdict engine.

The attribution tests use portfolios small enough to check on paper, and assert
the reconciliation exactly rather than approximately: allocation plus selection
plus interaction must equal the compounded active return, because Carino linking
is what makes that true and a linking bug is otherwise invisible.
"""

from __future__ import annotations

import math
from types import SimpleNamespace

import pytest

from ramos.comparison import (
    align_subjects,
    brinson_fachler,
    compare,
    overlap,
    restrict_series,
    sector_panel,
)
from ramos.comparison.attribution import UNATTRIBUTED_MATERIAL, Attribution
from ramos.comparison.relative import RelativeMetrics
from ramos.comparison.verdict import (
    MATERIAL_DRAWDOWN,
    OFFSETTING_SHARE,
    active_contribution_table,
    build_verdict,
)
from ramos.portfolio.types import RebalancePolicy
from tests.subjects import flat_curve, sessions, subject_from_weights

TECH = "Information Technology"
HEALTH = "Health Care"

#: The reconciliation must hold to floating-point precision, not to a rounding
#: tolerance. Carino linking is exact; a looser bound would hide a real error.
RECONCILIATION = 1e-12


def two_sector_pair(n: int = 300, policy=RebalancePolicy.QUARTERLY):
    """A portfolio overweight technology against a benchmark that is not.

    Small enough to reason about: two sectors, two securities each, and the
    portfolio tilts toward the one that performs differently.
    """
    days = sessions(n)
    returns = {
        "TECHA": [0.0012 if i % 3 else -0.0008 for i in range(n)],
        "TECHB": [0.0009 if i % 4 else -0.0011 for i in range(n)],
        "MEDA": [0.0004 if i % 2 else -0.0002 for i in range(n)],
        "MEDB": [0.0006 if i % 5 else -0.0003 for i in range(n)],
    }
    sectors = {"TECHA": TECH, "TECHB": TECH, "MEDA": HEALTH, "MEDB": HEALTH}

    portfolio = subject_from_weights(
        "p", "Tech tilt",
        {"TECHA": 0.45, "TECHB": 0.25, "MEDA": 0.20, "MEDB": 0.10},
        returns, days=days, policy=policy, sectors=sectors,
    )
    benchmark = subject_from_weights(
        "b", "Balanced index",
        {"TECHA": 0.20, "TECHB": 0.20, "MEDA": 0.30, "MEDB": 0.30},
        returns, days=days, policy=policy, sectors=sectors, benchmark=True,
    )
    return portfolio, benchmark, sectors, days


def attribution_for(portfolio, benchmark, sectors):
    aligned = align_subjects([portfolio, benchmark])
    return (
        brinson_fachler(
            restrict_series(portfolio.result.series, aligned.days),
            restrict_series(benchmark.result.series, aligned.days),
            sectors,
        ),
        aligned,
    )


# ============================================================ the sector panel


def test_sector_weights_and_cash_always_total_one():
    """The identity the whole reconciliation rests on. If sector weights did not
    total one on both sides, the three effects would not sum to the active return
    and no amount of linking would fix it."""
    portfolio, _, sectors, _ = two_sector_pair(120)
    series = portfolio.result.series
    names, weights, _, _ = sector_panel(series, sectors)

    for i in range(len(series.returns)):
        total = sum(weights[s][i] for s in names)
        assert total == pytest.approx(1.0, abs=1e-12)


def test_a_sector_return_is_its_holdings_weighted_average():
    portfolio, _, sectors, _ = two_sector_pair(60)
    series = portfolio.result.series
    _, weights, returns, _ = sector_panel(series, sectors)

    for i in (0, 17, 40):
        expected = (
            series.weights["TECHA"][i] * series.asset_returns["TECHA"][i]
            + series.weights["TECHB"][i] * series.asset_returns["TECHB"][i]
        ) / weights[TECH][i]
        assert returns[TECH][i] == pytest.approx(expected, rel=1e-12)


def test_cash_is_carried_as_its_own_sector_at_a_zero_return():
    """A model portfolio's weights must total one, so its cash bucket is empty.
    A book that is only nine-tenths invested is built here at the series level,
    which is where the engine's cash residual actually lives."""
    from ramos.analytics.series import build_portfolio_series

    series = build_portfolio_series(
        days=sessions(120),
        asset_returns={"AAA": [0.001] * 120},
        target_weights={"AAA": 0.9},
        policy=RebalancePolicy.NONE,
    )
    names, weights, returns, _ = sector_panel(series, {"AAA": TECH})

    assert "Cash" in names
    assert weights["Cash"][0] == pytest.approx(0.10, abs=1e-12)
    assert returns["Cash"][0] == 0.0
    # And the sector weights still total one, which is what the reconciliation
    # identity depends on.
    assert sum(weights[s][0] for s in names) == pytest.approx(1.0, abs=1e-12)


# ============================================================ reconciliation


@pytest.mark.parametrize(
    "policy",
    [RebalancePolicy.NONE, RebalancePolicy.MONTHLY, RebalancePolicy.QUARTERLY],
)
def test_the_three_effects_reconcile_to_the_active_return_exactly(policy):
    """The guarantee. Allocation plus selection plus interaction equals the
    compounded difference in return, to floating-point precision."""
    portfolio, benchmark, sectors, _ = two_sector_pair(300, policy)
    attribution, aligned = attribution_for(portfolio, benchmark, sectors)

    assert attribution.available
    assert attribution.linked
    assert attribution.total == pytest.approx(
        attribution.active_return, abs=RECONCILIATION
    )
    assert abs(attribution.residual) < RECONCILIATION


def test_the_active_return_the_attribution_explains_is_the_one_measured():
    """Attribution must reconcile against the same active return every other
    metric saw, not against a differently windowed one."""
    portfolio, benchmark, sectors, _ = two_sector_pair(300)
    attribution, aligned = attribution_for(portfolio, benchmark, sectors)

    from ramos.analytics.stats import compound

    expected = compound(aligned.returns[portfolio.key]) - compound(
        aligned.returns[benchmark.key]
    )
    assert attribution.active_return == pytest.approx(expected, abs=RECONCILIATION)


def test_the_per_sector_effects_sum_to_the_reported_totals():
    portfolio, benchmark, sectors, _ = two_sector_pair(300)
    attribution, _ = attribution_for(portfolio, benchmark, sectors)

    assert math.fsum(e.allocation for e in attribution.effects) == pytest.approx(
        attribution.allocation, abs=RECONCILIATION
    )
    assert math.fsum(e.selection for e in attribution.effects) == pytest.approx(
        attribution.selection, abs=RECONCILIATION
    )
    assert math.fsum(e.interaction for e in attribution.effects) == pytest.approx(
        attribution.interaction, abs=RECONCILIATION
    )


def test_a_portfolio_identical_to_its_benchmark_has_no_effects_at_all():
    days = sessions(200)
    returns = {"AAA": [0.001, -0.002] * 100, "BBB": [0.0005, 0.0015] * 100}
    sectors = {"AAA": TECH, "BBB": HEALTH}
    weights = {"AAA": 0.5, "BBB": 0.5}

    portfolio = subject_from_weights("p", "A", weights, returns, days=days, sectors=sectors)
    benchmark = subject_from_weights(
        "b", "B", weights, returns, days=days, sectors=sectors, benchmark=True
    )
    attribution, _ = attribution_for(portfolio, benchmark, sectors)

    assert attribution.allocation == pytest.approx(0.0, abs=RECONCILIATION)
    assert attribution.selection == pytest.approx(0.0, abs=RECONCILIATION)
    assert attribution.interaction == pytest.approx(0.0, abs=RECONCILIATION)
    assert attribution.active_return == pytest.approx(0.0, abs=RECONCILIATION)


def test_pure_allocation_shows_as_allocation_and_not_as_selection():
    """Same securities, same returns, different sector weights. Every effect must
    land in allocation: the manager picked sectors, not stocks."""
    days = sessions(200)
    returns = {"TECHA": [0.002] * 200, "MEDA": [0.0005] * 200}
    sectors = {"TECHA": TECH, "MEDA": HEALTH}

    portfolio = subject_from_weights(
        "p", "Tech heavy", {"TECHA": 0.8, "MEDA": 0.2}, returns,
        days=days, sectors=sectors,
    )
    benchmark = subject_from_weights(
        "b", "Even", {"TECHA": 0.5, "MEDA": 0.5}, returns,
        days=days, sectors=sectors, benchmark=True,
    )
    attribution, _ = attribution_for(portfolio, benchmark, sectors)

    assert attribution.allocation == pytest.approx(
        attribution.active_return, abs=RECONCILIATION
    )
    assert attribution.selection == pytest.approx(0.0, abs=RECONCILIATION)
    assert attribution.interaction == pytest.approx(0.0, abs=RECONCILIATION)
    # And overweighting the sector that did better is a positive decision.
    assert attribution.allocation > 0


def test_pure_selection_shows_as_selection_and_not_as_allocation():
    """Same sector weights, different securities inside them. Every effect must
    land in selection."""
    days = sessions(200)
    returns = {
        "TECHA": [0.002] * 200,
        "TECHB": [0.001] * 200,
        "MEDA": [0.0005] * 200,
    }
    sectors = {"TECHA": TECH, "TECHB": TECH, "MEDA": HEALTH}

    portfolio = subject_from_weights(
        "p", "Better tech pick", {"TECHA": 0.5, "MEDA": 0.5}, returns,
        days=days, sectors=sectors,
    )
    benchmark = subject_from_weights(
        "b", "Worse tech pick", {"TECHB": 0.5, "MEDA": 0.5}, returns,
        days=days, sectors=sectors, benchmark=True,
    )
    attribution, _ = attribution_for(portfolio, benchmark, sectors)

    # Selection dominates, which is the point. Allocation is not exactly zero
    # because the better pick compounds faster, so the portfolio's technology
    # weight drifts above the benchmark's between rebalances — a real effect the
    # engine is right to report rather than an error in the decomposition.
    assert abs(attribution.allocation) < abs(attribution.selection) / 5
    assert attribution.selection > 0
    assert attribution.total == pytest.approx(
        attribution.active_return, abs=RECONCILIATION
    )


def test_the_fachler_variant_judges_a_sector_against_the_whole_benchmark():
    """The difference between Fachler and Hood-Beebower, asserted.

    Overweighting a sector that rose while the benchmark rose *more* is a bad
    allocation decision — the money would have done better elsewhere. Under
    Hood-Beebower it would score positive because the sector's return was
    positive. Under Fachler it scores negative, which is correct.
    """
    days = sessions(200)
    returns = {"SLOW": [0.0002] * 200, "FAST": [0.003] * 200}
    sectors = {"SLOW": HEALTH, "FAST": TECH}

    portfolio = subject_from_weights(
        "p", "Overweight the laggard", {"SLOW": 0.8, "FAST": 0.2}, returns,
        days=days, sectors=sectors,
    )
    benchmark = subject_from_weights(
        "b", "Even", {"SLOW": 0.5, "FAST": 0.5}, returns,
        days=days, sectors=sectors, benchmark=True,
    )
    attribution, _ = attribution_for(portfolio, benchmark, sectors)

    health = next(e for e in attribution.effects if e.sector == HEALTH)
    assert health.allocation < 0, (
        "overweighting a sector that trailed the benchmark must score negative"
    )


def test_a_sector_only_one_side_holds_lands_entirely_in_allocation():
    """Holding a sector the benchmark does not is an allocation decision, and the
    substitution rule puts the whole effect there rather than splitting it into a
    selection term against a return the other side never had."""
    days = sessions(200)
    returns = {"TECHA": [0.002] * 200, "MEDA": [0.0005] * 200}
    sectors = {"TECHA": TECH, "MEDA": HEALTH}

    portfolio = subject_from_weights(
        "p", "Holds both", {"TECHA": 0.5, "MEDA": 0.5}, returns,
        days=days, sectors=sectors,
    )
    benchmark = subject_from_weights(
        "b", "Health only", {"MEDA": 1.0}, {"MEDA": returns["MEDA"]},
        days=days, sectors=sectors, benchmark=True,
    )
    attribution, _ = attribution_for(portfolio, benchmark, sectors)

    tech = next(e for e in attribution.effects if e.sector == TECH)
    assert tech.selection == pytest.approx(0.0, abs=RECONCILIATION)
    assert tech.interaction == pytest.approx(0.0, abs=RECONCILIATION)
    assert tech.allocation != pytest.approx(0.0, abs=1e-9)
    assert attribution.total == pytest.approx(
        attribution.active_return, abs=RECONCILIATION
    )


def test_a_long_short_book_still_reconciles():
    """The case Phase 2's critical defect only ever appeared in. Sector weights
    still total one because the value path guarantees it, so the identity holds."""
    days = sessions(300)
    returns = {
        "LONG": [0.0012 if i % 3 else -0.0008 for i in range(300)],
        "SHORT": [0.0009 if i % 4 else -0.0011 for i in range(300)],
    }
    sectors = {"LONG": TECH, "SHORT": HEALTH}

    portfolio = subject_from_weights(
        "p", "Long short", {"LONG": 1.3, "SHORT": -0.3}, returns,
        days=days, sectors=sectors, policy=RebalancePolicy.MONTHLY,
    )
    benchmark = subject_from_weights(
        "b", "Long only", {"LONG": 0.5, "SHORT": 0.5}, returns,
        days=days, sectors=sectors, benchmark=True,
    )
    attribution, _ = attribution_for(portfolio, benchmark, sectors)

    assert attribution.available and attribution.linked
    assert abs(attribution.residual) < RECONCILIATION


def test_the_attribution_discloses_that_sector_labels_are_not_point_in_time():
    portfolio, benchmark, sectors, _ = two_sector_pair(120)
    attribution, _ = attribution_for(portfolio, benchmark, sectors)
    assert "point-in-time" in attribution.note


def test_attribution_of_an_empty_window_is_unavailable_rather_than_zero():
    portfolio, benchmark, sectors, _ = two_sector_pair(120)
    empty = restrict_series(portfolio.result.series, [])
    attribution = brinson_fachler(empty, empty, sectors)
    assert not attribution.available
    assert attribution.note


# ============================================================ overlap


def test_identical_books_overlap_completely():
    weights = {"AAA": 0.5, "BBB": 0.3, "CCC": 0.2}
    result = overlap(weights, weights)

    assert result.weight_overlap == pytest.approx(1.0, abs=1e-12)
    assert result.distinctness == pytest.approx(0.0, abs=1e-12)
    assert result.shared_names == 3
    assert result.subject_only == 0 and result.benchmark_only == 0


def test_disjoint_books_overlap_not_at_all():
    result = overlap({"AAA": 0.6, "BBB": 0.4}, {"XXX": 0.5, "YYY": 0.5})

    assert result.weight_overlap == pytest.approx(0.0, abs=1e-12)
    assert result.distinctness == pytest.approx(1.0, abs=1e-12)
    assert result.shared_names == 0
    assert result.subject_only == 2
    assert result.benchmark_only == 2


def test_partial_overlap_is_the_sum_of_the_smaller_weights():
    """Hand-computed: AAA min(0.5, 0.2) = 0.2, BBB min(0.3, 0.3) = 0.3,
    CCC is subject-only, DDD is benchmark-only. Total 0.5."""
    result = overlap(
        {"AAA": 0.5, "BBB": 0.3, "CCC": 0.2},
        {"AAA": 0.2, "BBB": 0.3, "DDD": 0.5},
    )

    assert result.weight_overlap == pytest.approx(0.5, abs=1e-12)
    assert result.shared_names == 2
    assert result.subject_only == 1
    assert result.benchmark_only == 1


def test_a_long_and_a_short_in_the_same_name_share_nothing():
    """Signs are not taken absolutely. Being long a name the benchmark is short is
    the opposite position, not shared exposure."""
    result = overlap({"AAA": 0.5, "BBB": 0.5}, {"AAA": -0.5, "BBB": 0.5})

    assert result.opposed_names == 1
    assert result.weight_overlap == pytest.approx(0.5, abs=1e-12)
    entry = next(e for e in result.entries if e.ticker == "AAA")
    assert entry.opposed is True
    assert entry.shared == 0.0


def test_two_shorts_in_the_same_name_do_overlap():
    result = overlap({"AAA": -0.4}, {"AAA": -0.6})
    assert result.weight_overlap == pytest.approx(0.4, abs=1e-12)
    assert result.shared_names == 1
    assert result.opposed_names == 0


def test_a_portfolio_holding_the_benchmarks_own_fund_overlaps_completely():
    """No look-through in Phase 3: an index fund counts as itself. A portfolio
    that is entirely SPY, against a benchmark that is SPY, is the same thing."""
    result = overlap({"SPY": 1.0}, {"SPY": 1.0})
    assert result.weight_overlap == pytest.approx(1.0, abs=1e-12)
    assert "Phase 4" in result.note


def test_overlap_of_two_empty_books_is_unavailable():
    assert overlap({}, {}).available is False


# ============================================================ verdict


def full_comparison(n: int = 300, policy=RebalancePolicy.QUARTERLY):
    portfolio, benchmark, _, _ = two_sector_pair(n, policy)
    return compare([portfolio, benchmark], risk_free=flat_curve(0.02))


def test_the_verdict_names_the_subject_the_benchmark_and_a_headline():
    result = full_comparison()
    verdict = result.verdicts["portfolio:p"]

    assert verdict.subject_label == "Tech tilt"
    assert verdict.benchmark_label == "Balanced index"
    assert verdict.headline
    assert verdict.summary
    assert verdict.available


def test_the_verdict_is_byte_identical_across_runs():
    """Determinism, including the order of the clauses. A verdict that reshuffles
    between two identical runs is one nobody can quote."""
    first = full_comparison().verdicts["portfolio:p"]
    second = full_comparison().verdicts["portfolio:p"]

    assert first.headline == second.headline
    assert first.summary == second.summary
    assert [f.code for f in first.drivers] == [f.code for f in second.drivers]
    assert [f.code for f in first.tradeoffs] == [f.code for f in second.tradeoffs]
    assert [f.text for f in first.cautions] == [f.text for f in second.cautions]


def test_findings_are_ordered_by_magnitude_not_by_insertion():
    result = full_comparison()
    for verdict in result.verdicts.values():
        for group in (verdict.drivers, verdict.tradeoffs, verdict.cautions):
            magnitudes = [abs(f.magnitude or 0.0) for f in group]
            assert magnitudes == sorted(magnitudes, reverse=True)


def test_a_subject_identical_to_its_benchmark_gets_a_level_verdict():
    days = sessions(300)
    returns = {"AAA": [0.001, -0.002] * 150}
    weights = {"AAA": 1.0}
    portfolio = subject_from_weights("p", "Mine", weights, returns, days=days)
    benchmark = subject_from_weights(
        "b", "Index", weights, returns, days=days, benchmark=True
    )

    verdict = compare(
        [portfolio, benchmark], risk_free=flat_curve()
    ).verdicts["portfolio:p"]

    assert "matched" in verdict.headline
    assert verdict.drivers == ()
    assert verdict.tradeoffs == ()


def test_a_riskier_subject_that_wins_reports_both_the_gain_and_the_cost():
    """The tradeoff a comparison exists to surface. A book that returns more and
    falls further has not been shown to be better, and the verdict must not say
    it has."""
    days = sessions(400)
    market = [0.0015 if i % 3 else -0.0025 for i in range(400)]
    hot = [3.0 * r for r in market]

    portfolio = subject_from_weights("p", "Aggressive", {"AAA": 1.0}, {"AAA": hot}, days=days)
    benchmark = subject_from_weights(
        "b", "Index", {"BBB": 1.0}, {"BBB": market}, days=days, benchmark=True
    )
    result = compare([portfolio, benchmark], risk_free=flat_curve())
    verdict = result.verdicts["portfolio:p"]

    codes = {f.code for f in verdict.drivers} | {f.code for f in verdict.tradeoffs}
    assert "volatility" in codes
    assert any(f.code == "volatility" and f.direction == "worse" for f in verdict.tradeoffs)


def test_the_verdict_never_states_a_driver_the_metrics_do_not_support():
    """Every finding must carry a magnitude that clears its own threshold. A
    verdict clause with no number behind it is the failure this engine exists to
    make impossible."""
    result = full_comparison()
    for verdict in result.verdicts.values():
        for finding in verdict.drivers + verdict.tradeoffs + verdict.cautions:
            assert finding.text
            assert finding.dimension in {
                "return", "risk", "downside", "benchmark", "composition", "attribution",
            }
            assert finding.direction in {"better", "worse", "neutral"}
            if finding.code == "max_drawdown":
                assert abs(finding.magnitude) >= MATERIAL_DRAWDOWN


def test_active_contributions_reconcile_to_the_difference_in_return():
    """"Seventy-eight percent of the gap is NVDA" has to be a measured share.

    Each subject's contributions are Carino-linked to its own compounded return,
    so the difference of the two sums is the active return exactly. Both are read
    from the aligned panels, not from either subject's own window.
    """
    result = full_comparison(300)
    key = "portfolio:p"
    rows = result.active_contributions[key]

    total = math.fsum(r["active"] for r in rows)
    expected = (
        result.panels[key].returns.cumulative.value
        - result.panels["benchmark:b"].returns.cumulative.value
    )
    assert total == pytest.approx(expected, abs=1e-9)


def test_every_quoted_figure_is_measured_over_the_shared_window():
    """The defect a review of the real data exposed.

    Each subject arrives with an `AnalyticsResult` covering its own window; the
    comparison window is the intersection and is usually shorter. Quoting a
    subject's own figure against another's is the unaligned comparison this whole
    layer exists to prevent — and on real data it put the benchmark's cumulative
    return twenty points above the line the chart drew for it.
    """
    days = sessions(300)
    gappy = days[:150] + days[151:]

    portfolio = subject_from_weights(
        "p", "Mine", {"AAA": 1.0}, {"AAA": [0.001] * len(days)}, days=days
    )
    benchmark = subject_from_weights(
        "b", "Index", {"SPY": 1.0}, {"SPY": [0.0008] * len(gappy)},
        days=gappy, benchmark=True,
    )
    result = compare([portfolio, benchmark], risk_free=flat_curve())

    # The subjects really do disagree about their own windows.
    assert len(portfolio.result.series.days) != len(result.aligned.days)

    for key, panel in result.panels.items():
        assert panel.returns.cumulative.value == pytest.approx(
            result.cumulative[key], abs=1e-12
        ), f"{key}'s quoted return is not the one its chart line ends at"

    # And the verdict quotes those, not the subjects' own.
    verdict = result.verdicts["portfolio:p"]
    assert f"{result.panels['portfolio:p'].returns.annualized.value * 100:.2f}%" in (
        verdict.summary
    )


def test_the_attribution_explains_the_gap_between_the_aligned_panels():
    """Attribution, the panels and the chart must all describe one difference."""
    result = full_comparison(300)
    attribution = result.attribution["portfolio:p"]

    expected = (
        result.panels["portfolio:p"].returns.cumulative.value
        - result.panels["benchmark:b"].returns.cumulative.value
    )
    assert attribution.active_return == pytest.approx(expected, abs=RECONCILIATION)


def test_the_comparison_result_carries_every_family_once():
    result = full_comparison()

    assert result.status.is_ok
    assert set(result.relative) == {"portfolio:p", "benchmark:b"}
    assert set(result.attribution) == {"portfolio:p"}
    assert set(result.overlap) == {"portfolio:p"}
    assert set(result.verdicts) == {"portfolio:p"}
    assert result.cumulative["portfolio:p"] is not None
    assert result.compute_ms >= 0


def test_no_comparison_figure_is_ever_nan_or_infinite():
    result = full_comparison()

    for relative in result.relative.values():
        for metric in relative.all():
            assert metric.value is None or math.isfinite(metric.value), metric
    for attribution in result.attribution.values():
        for effect in attribution.effects:
            assert math.isfinite(effect.total)
        assert math.isfinite(attribution.residual)
    for value in result.cumulative.values():
        assert math.isfinite(value)


# ============================================================ review regressions


def test_a_sector_that_nets_to_no_weight_does_not_lose_its_return():
    """The defect a review caught: a long and a short in the *same* sector net to
    zero weight while still moving, so the sector has no weighted-average return —
    the quotient is 0/0.

    Reporting that as a return of zero silently discarded the sector's entire
    contribution and broke the reconciliation by a material amount while still
    claiming `linked=True`. The amount is now carried as `unattributed`, so the
    decomposition adds up and the gap is visible instead of gone.
    """
    days = sessions(300)
    returns = {
        "LONG": [0.002 if i % 3 else -0.001 for i in range(300)],
        "SHORT": [0.001 if i % 4 else -0.002 for i in range(300)],
        "OTHER": [0.0005] * 300,
    }
    # Both legs in one sector, netting to zero exposure there.
    sectors = {"LONG": TECH, "SHORT": TECH, "OTHER": HEALTH}

    portfolio = subject_from_weights(
        "p", "Market neutral pair", {"LONG": 0.5, "SHORT": -0.5, "OTHER": 1.0},
        returns, days=days, sectors=sectors, policy=RebalancePolicy.MONTHLY,
    )
    benchmark = subject_from_weights(
        "b", "Long only", {"OTHER": 1.0}, {"OTHER": returns["OTHER"]},
        days=days, sectors=sectors, benchmark=True,
    )
    attribution, _ = attribution_for(portfolio, benchmark, sectors)

    assert attribution.available and attribution.linked
    # The guarantee holds regardless: everything is accounted for.
    assert attribution.total == pytest.approx(
        attribution.active_return, abs=RECONCILIATION
    )
    assert abs(attribution.residual) < RECONCILIATION
    # And the part no sector could explain is stated rather than dropped.
    assert attribution.unattributed != 0.0
    assert "could not be assigned" in attribution.note


def test_a_long_only_book_has_nothing_unattributed():
    """The remainder exists for one specific degenerate case and must be exactly
    zero everywhere else, or it would be a dumping ground for arithmetic error."""
    portfolio, benchmark, sectors, _ = two_sector_pair(300)
    attribution, _ = attribution_for(portfolio, benchmark, sectors)
    assert attribution.unattributed == pytest.approx(0.0, abs=RECONCILIATION)
    assert "could not be assigned" not in attribution.note


def test_attribution_refuses_two_series_on_different_calendars():
    """Equal lengths are not the same calendar. Pairing day i of one with day i of
    another would produce confidently wrong numbers, so the dates are checked."""
    portfolio, benchmark, sectors, _ = two_sector_pair(300)
    aligned = align_subjects([portfolio, benchmark])

    shifted = restrict_series(portfolio.result.series, aligned.days[1:])
    same_length = restrict_series(benchmark.result.series, aligned.days[:-1])
    assert len(shifted.returns) == len(same_length.returns)

    attribution = brinson_fachler(shifted, same_length, sectors)
    assert not attribution.available
    assert "same calendar" in attribution.note


def test_a_position_both_sides_closed_is_neither_shared_nor_opposed():
    result = overlap({"AAA": 0.0, "BBB": 1.0}, {"AAA": 0.0, "BBB": 1.0})
    assert result.opposed_names == 0
    assert result.shared_names == 1
    assert result.weight_overlap == pytest.approx(1.0, abs=1e-12)


def test_the_comparison_result_cannot_be_mutated_by_a_caller():
    """It is the object the API serializes and the screen renders, so a caller
    rewriting a family in place would change numbers already reported."""
    result = full_comparison(120)
    for family in ("relative", "attribution", "overlap", "verdicts", "cumulative"):
        with pytest.raises(TypeError):
            getattr(result, family)["anything"] = None


def test_a_relative_family_copies_the_metrics_it_is_given():
    from ramos.analytics.types import Metric
    from ramos.comparison.relative import RelativeMetrics

    source = {"beta": Metric.of("beta", 1.0, unit="ratio")}
    family = RelativeMetrics("k", source)
    source["beta"] = Metric.of("beta", 99.0, unit="ratio")

    assert family.value("beta") == pytest.approx(1.0)


def test_an_unclassified_benchmark_is_disclosed_rather_than_left_to_be_noticed():
    """An index fund is one security to the data source, not the companies inside
    it, so its whole weight lands in one unclassified bucket. The decomposition is
    then measuring classified holdings against an unclassified fund rather than
    sector against sector, and the reader has to be told before reading the
    allocation column."""
    days = sessions(300)
    returns = {
        "TECHA": [0.0012 if i % 3 else -0.0008 for i in range(300)],
        "SPY": [0.0006] * 300,
    }
    sectors = {"TECHA": TECH, "SPY": "Unclassified"}

    portfolio = subject_from_weights(
        "p", "Stock picker", {"TECHA": 1.0}, returns, days=days, sectors=sectors
    )
    benchmark = subject_from_weights(
        "b", "Index fund", {"SPY": 1.0}, {"SPY": returns["SPY"]},
        days=days, sectors=sectors, benchmark=True,
    )
    attribution, _ = attribution_for(portfolio, benchmark, sectors)

    assert "no sector classification" in attribution.note
    # And it still reconciles, because the identity does not depend on the labels.
    assert attribution.total == pytest.approx(
        attribution.active_return, abs=RECONCILIATION
    )


def test_a_classified_benchmark_carries_no_such_disclosure():
    portfolio, benchmark, sectors, _ = two_sector_pair(300)
    attribution, _ = attribution_for(portfolio, benchmark, sectors)
    assert "no sector classification" not in attribution.note


# ================================ a sector whose legs cancel


def sector_neutral_pair(n: int = 300, policy=RebalancePolicy.QUARTERLY):
    """A book that is deliberately flat in one sector while still trading it.

    Long half of one technology name against short half of another, plus a full
    weight in health care. The technology sector nets to nothing and moves every
    day, which is the state a sector-neutral pair spends its whole life in.
    """
    days = sessions(n)
    returns = {
        "TECHA": [0.0030 if i % 3 else -0.0025 for i in range(n)],
        "TECHB": [-0.0020 if i % 3 else 0.0035 for i in range(n)],
        "MEDA": [0.0006 if i % 2 else -0.0002 for i in range(n)],
    }
    sectors = {"TECHA": TECH, "TECHB": TECH, "MEDA": HEALTH}
    portfolio = subject_from_weights(
        "p", "Sector neutral pair",
        {"TECHA": 0.50, "TECHB": -0.50, "MEDA": 1.00},
        returns, days=days, policy=policy, sectors=sectors,
    )
    benchmark = subject_from_weights(
        "b", "Balanced index",
        {"TECHA": 0.30, "MEDA": 0.70},
        returns, days=days, policy=policy, sectors=sectors, benchmark=True,
    )
    return portfolio, benchmark, sectors


def test_a_cancelled_sector_invents_no_selection_or_interaction_effect():
    """The bug this exists to prevent, in the case that produced it.

    A sector return is its contribution over its **net** weight, but the
    contribution is bounded by *gross*. When the legs cancel, that quotient is an
    amplification rather than an average: it produced a selection effect of +1.60
    and an interaction effect of -1.59 on an active return of 0.017 — equal and
    opposite, so the reconciliation still held and nothing looked wrong until the
    verdict said "selection explains 9350% of it".

    Guarding on exactly zero was not enough. A sector-neutral pair is only exactly
    flat on a rebalance day; every day in between it drifts to a small non-zero
    net, which is the state this covers.
    """
    portfolio, benchmark, sectors = sector_neutral_pair()
    attribution, _ = attribution_for(portfolio, benchmark, sectors)

    tech = next(e for e in attribution.effects if e.sector == TECH)

    # No weighted-average return exists for the sector, so none is claimed.
    assert tech.subject_return is None
    assert tech.selection == 0.0
    assert tech.interaction == 0.0

    # Nothing is lost: what the sector could not explain is carried explicitly.
    assert abs(attribution.unattributed) > UNATTRIBUTED_MATERIAL
    assert "could not be assigned" in attribution.note
    assert attribution.total == pytest.approx(
        attribution.active_return, abs=RECONCILIATION
    )


def test_the_verdict_over_a_cancelled_sector_claims_no_selection_effect():
    """The sentence a reader actually sees. No term may explain a share of the gap
    that came out of a division by a weight two legs had cancelled."""
    portfolio, benchmark, _ = sector_neutral_pair()
    verdict = compare(
        [portfolio, benchmark], risk_free=flat_curve(0.02)
    ).verdicts["portfolio:p"]

    every = verdict.drivers + verdict.tradeoffs + verdict.cautions
    assert not any(f.code == "attribution_selection" for f in every)
    for finding in every:
        if finding.dimension == "attribution" and finding.unit == "ratio":
            assert abs(finding.magnitude) <= OFFSETTING_SHARE


def test_a_long_only_sector_is_unaffected_by_the_floor():
    """The guard fires where the quotient stops being an average and nowhere else.
    A long-only sector has net weight equal to gross, so its return is reported
    exactly as before."""
    portfolio, _, sectors, _ = two_sector_pair(120)
    series = portfolio.result.series
    _, weights, returns, gross = sector_panel(series, sectors)

    for i in (0, 40, 90):
        assert weights[TECH][i] == pytest.approx(gross[TECH][i], abs=1e-12)
        expected = (
            series.weights["TECHA"][i] * series.asset_returns["TECHA"][i]
            + series.weights["TECHB"][i] * series.asset_returns["TECHB"][i]
        ) / weights[TECH][i]
        assert returns[TECH][i] == pytest.approx(expected, rel=1e-12)


@pytest.mark.parametrize(
    "policy",
    [RebalancePolicy.NONE, RebalancePolicy.MONTHLY, RebalancePolicy.QUARTERLY],
)
def test_a_cancelled_sector_reconciles_under_every_policy(policy):
    """Whatever the floor suppresses is carried, not lost. The policy decides how
    far the legs drift between resets, so it decides how much lands in
    `unattributed` — but never whether the decomposition adds up."""
    portfolio, benchmark, sectors = sector_neutral_pair(300, policy)
    attribution, _ = attribution_for(portfolio, benchmark, sectors)

    assert attribution.linked
    assert attribution.total == pytest.approx(
        attribution.active_return, abs=RECONCILIATION
    )
    tech = next(e for e in attribution.effects if e.sector == TECH)
    assert tech.subject_return is None


@pytest.mark.parametrize(
    "policy", [RebalancePolicy.MONTHLY, RebalancePolicy.QUARTERLY]
)
def test_a_sector_held_flat_all_window_gets_no_selection_effect(policy):
    """Rebalancing keeps the pair inside the floor on every session, so the sector
    never has a weighted-average return and none is invented for it."""
    portfolio, benchmark, sectors = sector_neutral_pair(300, policy)
    attribution, _ = attribution_for(portfolio, benchmark, sectors)

    tech = next(e for e in attribution.effects if e.sector == TECH)
    assert tech.selection == 0.0
    assert tech.interaction == 0.0
    assert abs(attribution.unattributed) > UNATTRIBUTED_MATERIAL


def test_a_pair_left_to_drift_recovers_a_real_selection_effect():
    """The floor suppresses a degenerate quotient, not a legitimate one.

    Held without rebalancing the legs drift to a net weight worth up to a fifth of
    the sector's gross, and on those sessions the sector's return is a genuine
    weighted average again. The effect that produces is real but large — 397% of
    the difference here — so the honest output is that no single term explains the
    gap, which is what the verdict says instead of naming one."""
    portfolio, benchmark, sectors = sector_neutral_pair(300, RebalancePolicy.NONE)
    attribution, _ = attribution_for(portfolio, benchmark, sectors)

    tech = next(e for e in attribution.effects if e.sector == TECH)
    assert tech.selection != 0.0
    assert attribution.total == pytest.approx(
        attribution.active_return, abs=RECONCILIATION
    )

    verdict = compare(
        [portfolio, benchmark], risk_free=flat_curve(0.02)
    ).verdicts["portfolio:p"]
    named = [
        f
        for f in verdict.drivers + verdict.tradeoffs
        if f.dimension == "attribution" and not f.code.startswith("contributor")
    ]
    assert named == []
    caution = next(
        f for f in verdict.cautions if f.code == "attribution_offsetting"
    )
    assert "No single sector effect explains this gap" in caution.text


def test_a_leveraged_long_short_book_reconciles_end_to_end():
    """Phase 2's one critical defect appeared only in a leveraged long/short book,
    so the whole comparison path is exercised on one: gross 200%, net 100%."""
    n = 300
    days = sessions(n)
    returns = {
        "TECHA": [0.0030 if i % 3 else -0.0025 for i in range(n)],
        "TECHB": [-0.0020 if i % 3 else 0.0035 for i in range(n)],
        "MEDA": [0.0006 if i % 2 else -0.0002 for i in range(n)],
        "MEDB": [0.0011 if i % 5 else -0.0007 for i in range(n)],
    }
    sectors = {"TECHA": TECH, "TECHB": TECH, "MEDA": HEALTH, "MEDB": HEALTH}
    portfolio = subject_from_weights(
        "p", "Levered long short",
        {"TECHA": 0.90, "TECHB": -0.50, "MEDA": 0.80, "MEDB": -0.20},
        returns, days=days, sectors=sectors,
    )
    benchmark = subject_from_weights(
        "b", "Balanced index",
        {"TECHA": 0.30, "MEDA": 0.70},
        returns, days=days, sectors=sectors, benchmark=True,
    )

    result = compare([portfolio, benchmark], risk_free=flat_curve(0.02))
    attribution = result.attribution["portfolio:p"]
    over = result.overlap["portfolio:p"]

    assert attribution.total == pytest.approx(
        attribution.active_return, abs=RECONCILIATION
    )
    # Gross is 2.4, so the shared weight is not readable as a percentage of one.
    assert over.subject_gross == pytest.approx(2.4, abs=1e-9)
    assert over.subject_share < over.weight_overlap
    assert 0.0 <= over.subject_share <= 1.0

    verdict = result.verdicts["portfolio:p"]
    for finding in verdict.drivers + verdict.tradeoffs + verdict.cautions:
        assert math.isfinite(finding.magnitude if finding.magnitude is not None else 0.0)


def test_a_sector_neither_side_can_measure_is_dropped_from_both_sides():
    """The branch no other test reaches: both books run cancelling pairs in the
    same sector, so neither has a weighted-average return there.

    The sector is dropped to the benchmark's own return for the day, which makes
    all three effects exactly zero — the same float subtracted from itself, not
    floating noise — and the whole amount reaches `unattributed`. The
    reconciliation is a residual by construction and holds either way; what this
    protects is the branch, so a later simplification into one of the one-sided
    formulas cannot pass unnoticed."""
    n = 300
    days = sessions(n)
    returns = {
        "TECHA": [0.0030 if i % 3 else -0.0025 for i in range(n)],
        "TECHB": [-0.0020 if i % 3 else 0.0035 for i in range(n)],
        "TECHC": [0.0018 if i % 4 else -0.0031 for i in range(n)],
        "TECHD": [-0.0012 if i % 4 else 0.0026 for i in range(n)],
        "MEDA": [0.0006 if i % 2 else -0.0002 for i in range(n)],
    }
    sectors = {t: TECH for t in ("TECHA", "TECHB", "TECHC", "TECHD")}
    sectors["MEDA"] = HEALTH

    portfolio = subject_from_weights(
        "p", "Cancelling pair",
        {"TECHA": 0.50, "TECHB": -0.50, "MEDA": 1.00},
        returns, days=days, sectors=sectors,
    )
    benchmark = subject_from_weights(
        "b", "Cancelling index",
        {"TECHC": 0.40, "TECHD": -0.40, "MEDA": 1.00},
        returns, days=days, sectors=sectors, benchmark=True,
    )
    attribution, _ = attribution_for(portfolio, benchmark, sectors)

    tech = next(e for e in attribution.effects if e.sector == TECH)
    assert tech.subject_return is None
    assert tech.benchmark_return is None
    assert (tech.allocation, tech.selection, tech.interaction) == (0.0, 0.0, 0.0)

    assert attribution.linked
    assert abs(attribution.unattributed) > UNATTRIBUTED_MATERIAL
    assert attribution.total == pytest.approx(
        attribution.active_return, abs=RECONCILIATION
    )

# ================================ the share a verdict is allowed to claim


class _SilentPanel:
    """A panel with no metrics, so only the attribution branch can speak.

    Stands in for a `SubjectPanel` at the two points the verdict touches one: the
    `metric` lookup and the holdings count. Everything else it would report is
    absent, which is what isolates the sentence under test.
    """

    contribution = SimpleNamespace(entries=())

    def metric(self, family, key):
        return None


def verdict_over(attribution):
    return build_verdict(
        subject_key="portfolio:p",
        subject_label="Mine",
        benchmark_label="Index",
        subject_panel=_SilentPanel(),
        benchmark_panel=_SilentPanel(),
        relative=RelativeMetrics("portfolio:p", {}),
        attribution=attribution,
        overlap=None,
    )


def attribution_of(*, allocation, selection, active):
    """A decomposition with chosen totals. The individual effects are not the
    subject of these tests; the sentence built from them is."""
    return Attribution(
        allocation=allocation,
        selection=selection,
        interaction=active - allocation - selection,
        total=active,
        active_return=active,
        available=True,
    )


def test_a_tiny_attribution_share_claims_nothing():
    """Clearing MATERIAL_RETURN says an effect is large in absolute terms. It says
    nothing about whether the effect is most of the gap, and emitting "most of the
    gap" regardless produced "Most of the gap comes from which sectors it weighted
    differently: allocation explains 0% of it" — a sentence contradicting itself
    inside one clause."""
    verdict = verdict_over(
        attribution_of(allocation=0.01, selection=0.004, active=2.0)
    )

    every = verdict.drivers + verdict.tradeoffs + verdict.cautions
    assert not any(f.dimension == "attribution" for f in every)


def test_a_majority_share_is_called_most_of_the_gap():
    verdict = verdict_over(
        attribution_of(allocation=0.08, selection=0.01, active=0.10)
    )
    finding = next(f for f in verdict.drivers if f.dimension == "attribution")

    assert finding.text.startswith("Most of the gap comes from")
    assert "80%" in finding.text


def test_a_minority_share_is_called_a_meaningful_part():
    verdict = verdict_over(
        attribution_of(allocation=0.03, selection=0.01, active=0.10)
    )
    finding = next(f for f in verdict.drivers if f.dimension == "attribution")

    assert finding.text.startswith("A meaningful part of the gap comes from")
    assert "30%" in finding.text


def test_an_effect_pushing_the_other_way_is_stated_as_such():
    """A result achieved *despite* its sector weighting is a different fact about
    a book than one achieved because of it, and both are worth saying."""
    verdict = verdict_over(
        attribution_of(allocation=-0.05, selection=0.02, active=0.10)
    )
    finding = next(f for f in verdict.tradeoffs if f.dimension == "attribution")

    assert "despite" in finding.text
    assert "50%" in finding.text


def test_effects_larger_than_the_gap_are_reported_as_offsetting():
    """An effect bigger than the difference it decomposes is being cancelled by
    the other terms. No single one explains anything, and the sentence says that
    rather than picking one and quoting a four-figure percentage."""
    verdict = verdict_over(
        attribution_of(allocation=0.90, selection=-0.10, active=0.10)
    )
    finding = next(f for f in verdict.cautions if f.dimension == "attribution")

    assert "No single sector effect explains this gap" in finding.text
    assert finding.direction == "neutral"


# ================================ overlap against a levered book


def test_overlap_is_measured_against_the_books_own_gross_exposure():
    """`weight_overlap` is an absolute weight, not a percentage of anything. A
    book long 150% and short 50% that contains the whole benchmark reads 1.0
    there and is half benchmark, not all of it — reported as 100% it produced
    "100% of this book is the same holdings as the benchmark" beside an
    eleven-point-a-year difference, and "the difference comes from the remaining
    0%" beneath it."""
    result = overlap(
        {"AAA": 0.5, "BBB": -0.5, "CCC": 1.0},
        {"AAA": 0.3, "CCC": 0.7},
    )

    assert result.weight_overlap == pytest.approx(1.0, abs=1e-12)
    assert result.subject_gross == pytest.approx(2.0, abs=1e-12)
    assert result.subject_share == pytest.approx(0.5, abs=1e-12)
    assert result.distinctness == pytest.approx(0.5, abs=1e-12)


def test_a_long_only_book_reads_the_same_either_way():
    """The distinction only exists for a levered or short book. An ordinary one
    sums to a gross of one, and the share equals the weight."""
    result = overlap({"AAA": 0.5, "BBB": 0.5}, {"AAA": 0.5, "CCC": 0.5})

    assert result.subject_gross == pytest.approx(1.0, abs=1e-12)
    assert result.subject_share == pytest.approx(result.weight_overlap, abs=1e-12)
