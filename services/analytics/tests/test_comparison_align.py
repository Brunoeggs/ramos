"""The canonical alignment layer, and the benchmark registry that feeds it.

Alignment is where a comparison tool misleads if it is going to, so these are the
tests that matter most in Phase 3. Each one pins a rule the methodology states:
intersection not forward fill, the latest start floors the window, the binding
subject is named, and incompatible conventions fail rather than being papered over.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from ramos.analytics.types import AnalyticsConventions
from ramos.benchmarks import (
    SYSTEM_BENCHMARKS,
    BenchmarkComponent,
    BenchmarkDefinition,
    BenchmarkKind,
    system_benchmark,
)
from ramos.comparison import (
    MIN_COMPARISON_SESSIONS,
    ComparisonStatus,
    align_subjects,
    convention_conflicts,
    restrict_series,
)
from ramos.portfolio.types import RebalancePolicy, Severity
from tests.subjects import sessions, subject_from_benchmark, subject_from_weights


def two_subjects(n: int = 300, *, days_a=None, days_b=None):
    days_a = days_a or sessions(n)
    days_b = days_b or days_a
    portfolio = subject_from_weights(
        "p1",
        "Balanced",
        {"AAA": 0.6, "BBB": 0.4},
        {"AAA": [0.0006] * len(days_a), "BBB": [0.0004] * len(days_a)},
        days=days_a,
    )
    benchmark = subject_from_weights(
        "sp500",
        "S&P 500",
        {"SPY": 1.0},
        {"SPY": [0.0005] * len(days_b)},
        days=days_b,
        benchmark=True,
    )
    return portfolio, benchmark


# ============================================================ benchmark registry


def test_every_shipped_benchmark_validates():
    for definition in SYSTEM_BENCHMARKS:
        assert definition.is_valid, (definition.key, definition.validate())
        assert abs(definition.weight_total - 1.0) < 1e-9
        assert definition.is_system
        assert definition.proxy_note, f"{definition.key} claims no proxy disclosure"


def test_every_shipped_benchmark_discloses_that_it_is_a_proxy():
    """Index symbols are not available from the vendor, so each of these is an ETF
    standing in for an index. Saying so is the honest alternative to implying the
    tracking difference is zero."""
    for definition in SYSTEM_BENCHMARKS:
        assert definition.is_proxy
        assert len(definition.proxy_note) > 40


def test_a_benchmark_becomes_a_model_portfolio():
    """The design in one assertion: a benchmark converts to a draft the Phase 2
    engine already knows how to analyse, so there is no second return engine."""
    blend = system_benchmark("us-market-blend")
    draft = blend.as_draft()

    assert {h.ticker: h.target_weight for h in draft.holdings} == {
        "SPY": 0.80,
        "IWM": 0.20,
    }
    assert draft.rebalance_policy is RebalancePolicy.QUARTERLY
    assert draft.cash == 0.0


def test_weights_that_do_not_total_one_are_refused():
    broken = BenchmarkDefinition(
        key="broken",
        name="Broken",
        kind=BenchmarkKind.BLEND,
        components=(BenchmarkComponent("SPY", 0.6), BenchmarkComponent("IWM", 0.3)),
    )
    codes = {i.code for i in broken.validate()}
    assert "weights_unbalanced" in codes
    assert not broken.is_valid


def test_a_negative_benchmark_weight_is_refused():
    """Benchmarks are long-only by construction. A short leg in an index proxy is
    a strategy, not a benchmark, and would put a negative denominator under every
    capture ratio."""
    shorted = BenchmarkDefinition(
        key="short",
        name="Shorted",
        kind=BenchmarkKind.BLEND,
        components=(BenchmarkComponent("SPY", 1.3), BenchmarkComponent("IWM", -0.3)),
    )
    issues = {i.code: i for i in shorted.validate()}
    assert "weight_not_positive" in issues
    assert issues["weight_not_positive"].severity is Severity.ERROR


def test_a_duplicated_constituent_is_refused_rather_than_summed_silently():
    doubled = BenchmarkDefinition(
        key="dup",
        name="Doubled",
        kind=BenchmarkKind.BLEND,
        components=(BenchmarkComponent("SPY", 0.5), BenchmarkComponent("SPY", 0.5)),
    )
    assert "duplicate_component" in {i.code for i in doubled.validate()}


def test_a_single_benchmark_cannot_carry_several_constituents():
    confused = BenchmarkDefinition(
        key="confused",
        name="Confused",
        kind=BenchmarkKind.SINGLE,
        components=(BenchmarkComponent("SPY", 0.5), BenchmarkComponent("IWM", 0.5)),
    )
    assert "single_with_many" in {i.code for i in confused.validate()}


# ============================================================ blends


def test_a_blend_is_not_the_weighted_average_of_its_constituents_returns():
    """The trap the methodology names. A 60/40 blend's compounded return is not
    0.6*R_a + 0.4*R_b, because the blend rebalances and the components compound
    separately. Getting this wrong is the classic benchmark error."""
    days = sessions(300)
    a = [0.002 if i % 2 else -0.001 for i in range(300)]
    b = [-0.0005 if i % 3 else 0.0015 for i in range(300)]

    blend = subject_from_benchmark(
        BenchmarkDefinition(
            key="b6040",
            name="Sixty forty",
            kind=BenchmarkKind.BLEND,
            components=(BenchmarkComponent("AAA", 0.6), BenchmarkComponent("BBB", 0.4)),
            rebalance_policy=RebalancePolicy.QUARTERLY,
        ),
        {"AAA": a, "BBB": b},
        days=days,
    )

    from ramos.analytics.stats import compound

    naive = 0.6 * compound(a) + 0.4 * compound(b)
    real = blend.result.returns.cumulative.value

    assert real is not None
    assert real != pytest.approx(naive, abs=1e-9), (
        "a blend computed as a weighted average of cumulative returns would be "
        "indistinguishable from one built properly, which is the whole problem"
    )


def test_a_blend_of_one_asset_reproduces_that_asset():
    """A single-security benchmark must be exactly its security, with no
    rebalancing artefact."""
    days = sessions(300)
    returns = [0.001, -0.002, 0.0015] * 100

    single = subject_from_benchmark(
        BenchmarkDefinition(
            key="sp500",
            name="S&P 500",
            kind=BenchmarkKind.SINGLE,
            components=(BenchmarkComponent("SPY", 1.0),),
        ),
        {"SPY": returns},
        days=days,
    )
    assert single.result.series.returns == pytest.approx(returns, abs=1e-15)


def test_a_blends_weights_drift_between_rebalances_and_reset_on_them():
    days = sessions(300)
    winner = [0.004] * 300
    flat = [0.0] * 300

    definition = BenchmarkDefinition(
        key="drift",
        name="Drifting blend",
        kind=BenchmarkKind.BLEND,
        components=(BenchmarkComponent("AAA", 0.5), BenchmarkComponent("BBB", 0.5)),
        rebalance_policy=RebalancePolicy.QUARTERLY,
    )
    held = subject_from_benchmark(
        replace(definition, rebalance_policy=RebalancePolicy.NONE),
        {"AAA": winner, "BBB": flat},
        days=days,
    )
    rebalanced = subject_from_benchmark(
        definition, {"AAA": winner, "BBB": flat}, days=days
    )

    assert rebalanced.result.series.rebalance_days
    assert not held.result.series.rebalance_days
    assert (
        rebalanced.result.series.weights["AAA"][-1]
        < held.result.series.weights["AAA"][-1]
    )
    # And the two produce genuinely different benchmark histories.
    assert rebalanced.result.returns.cumulative.value != pytest.approx(
        held.result.returns.cumulative.value, abs=1e-9
    )


def test_a_blend_missing_a_component_is_blocked_by_name():
    """A benchmark quietly computed from one of its two legs would be a different
    benchmark wearing the right name."""
    days = sessions(300)
    subject = subject_from_benchmark(
        BenchmarkDefinition(
            key="partial",
            name="Partial blend",
            kind=BenchmarkKind.BLEND,
            components=(BenchmarkComponent("AAA", 0.6), BenchmarkComponent("GONE", 0.4)),
        ),
        {"AAA": [0.001] * 300},
        days=days,
    )
    assert not subject.result.status.is_ok
    assert "GONE" in subject.result.message


# ============================================================ alignment


def test_two_subjects_on_one_calendar_align_to_every_shared_day():
    portfolio, benchmark = two_subjects(300)
    comparison = align_subjects([portfolio, benchmark])

    assert comparison.status is ComparisonStatus.OK
    assert len(comparison.days) == 300
    assert set(comparison.returns) == {portfolio.key, benchmark.key}
    assert len(comparison.returns[portfolio.key]) == 300
    assert comparison.conventions.effective_start == comparison.days[0]
    assert comparison.conventions.effective_end == comparison.days[-1]


def test_the_window_floor_is_the_latest_subject_start_and_names_it():
    """A subject that started later shortens the comparison for everyone, and the
    reader has to be able to see which one."""
    full = sessions(300)
    late = full[120:]
    portfolio, _ = two_subjects(days_a=full)
    benchmark = subject_from_weights(
        "late", "Late listing", {"SPY": 1.0}, {"SPY": [0.0005] * len(late)},
        days=late, benchmark=True,
    )

    comparison = align_subjects([portfolio, benchmark])

    assert comparison.days[0] == late[0]
    assert len(comparison.days) == len(late)
    assert comparison.constraining == (benchmark.key,)


def test_sessions_only_one_subject_traded_are_dropped_never_filled():
    """No forward fill at the comparison level either. A filled day would add a
    zero-return session that did not happen, flattering whichever subject had the
    gap."""
    full = sessions(300)
    gappy = full[:150] + full[151:]

    portfolio = subject_from_weights(
        "p", "Full", {"AAA": 1.0}, {"AAA": [0.001] * len(full)}, days=full
    )
    benchmark = subject_from_weights(
        "b", "Gappy", {"SPY": 1.0}, {"SPY": [0.0005] * len(gappy)},
        days=gappy, benchmark=True,
    )

    comparison = align_subjects([portfolio, benchmark])

    assert len(comparison.days) == 299
    assert full[150] not in comparison.days
    assert comparison.conventions.dropped_sessions == 1


def test_three_subjects_with_different_starts_intersect_to_the_latest():
    """N-subject alignment: the window is the intersection of all of them, not of
    the first two."""
    full = sessions(300)
    portfolio = subject_from_weights(
        "a", "A", {"AAA": 1.0}, {"AAA": [0.001] * 300}, days=full
    )
    middle = subject_from_weights(
        "b", "B", {"BBB": 1.0}, {"BBB": [0.001] * 200}, days=full[100:]
    )
    latest = subject_from_weights(
        "c", "C", {"SPY": 1.0}, {"SPY": [0.001] * 100}, days=full[200:], benchmark=True
    )

    comparison = align_subjects([portfolio, middle, latest])

    assert len(comparison.days) == 100
    assert comparison.days[0] == full[200]
    assert comparison.constraining == (latest.key,)
    assert len(comparison.returns) == 3


def test_subjects_with_no_shared_day_are_refused_rather_than_compared():
    early = sessions(120, date(2010, 1, 4))
    late = sessions(120, date(2020, 1, 6))

    comparison = align_subjects(
        [
            subject_from_weights("a", "Early", {"AAA": 1.0}, {"AAA": [0.001] * 120}, days=early),
            subject_from_weights(
                "b", "Late", {"SPY": 1.0}, {"SPY": [0.001] * 120}, days=late, benchmark=True
            ),
        ]
    )

    assert comparison.status is ComparisonStatus.NO_OVERLAP_WINDOW
    assert comparison.days == ()
    assert "share no trading day" in comparison.message


def test_a_window_too_short_to_mean_anything_says_so():
    days = sessions(MIN_COMPARISON_SESSIONS - 5)
    portfolio, benchmark = two_subjects(days_a=days)
    comparison = align_subjects([portfolio, benchmark])

    assert comparison.status is ComparisonStatus.INSUFFICIENT_HISTORY
    # The matrices are still built, because a short chart is still a real chart.
    assert len(comparison.days) == len(days)
    assert comparison.wealth[portfolio.key]


def test_one_subject_is_not_a_comparison():
    portfolio, _ = two_subjects()
    comparison = align_subjects([portfolio])
    assert comparison.status is ComparisonStatus.NOT_ENOUGH_SUBJECTS


def test_a_requested_window_narrows_the_comparison_and_is_recorded():
    days = sessions(300)
    portfolio, benchmark = two_subjects(days_a=days)
    start, end = days[50], days[200]

    comparison = align_subjects(
        [portfolio, benchmark], requested_start=start, requested_end=end
    )

    assert comparison.days[0] == start
    assert comparison.days[-1] == end
    assert comparison.conventions.requested_start == start
    assert comparison.conventions.requested_end == end


# ============================================================ the matrices


def test_wealth_starts_at_the_same_place_for_every_subject():
    """Charts normalize to a common start so the lines are comparable. This is
    presentation only and changes no computed return."""
    portfolio, benchmark = two_subjects(300)
    comparison = align_subjects([portfolio, benchmark])

    for key, path in comparison.wealth.items():
        first = comparison.returns[key][0]
        assert path[0] == pytest.approx(1.0 + first, abs=1e-15), key


def test_wealth_is_the_compounding_of_the_aligned_returns():
    portfolio, benchmark = two_subjects(300)
    comparison = align_subjects([portfolio, benchmark])

    for key, path in comparison.wealth.items():
        expected = 1.0
        for i, r in enumerate(comparison.returns[key]):
            expected *= 1.0 + r
            assert path[i] == pytest.approx(expected, rel=1e-12)


def test_each_subject_keeps_its_own_drawdown_path_on_a_shared_calendar():
    """The overlay is temporal alignment, not episode identity. Two subjects that
    fell at different times keep their own troughs."""
    days = sessions(300)
    early_fall = [-0.02] * 30 + [0.001] * 270
    late_fall = [0.001] * 270 + [-0.02] * 30

    comparison = align_subjects(
        [
            subject_from_weights("a", "Early faller", {"AAA": 1.0}, {"AAA": early_fall}, days=days),
            subject_from_weights(
                "b", "Late faller", {"SPY": 1.0}, {"SPY": late_fall}, days=days, benchmark=True
            ),
        ]
    )

    a_curve = comparison.drawdown["portfolio:a"]
    b_curve = comparison.drawdown["benchmark:b"]

    assert a_curve.index(min(a_curve)) < 40
    assert b_curve.index(min(b_curve)) > 260
    assert max(a_curve) <= 0.0 and max(b_curve) <= 0.0


def test_the_paired_accessor_never_pairs_the_benchmark_with_itself():
    portfolio, benchmark = two_subjects(300)
    comparison = align_subjects([portfolio, benchmark])

    assert comparison.paired(benchmark.key) is None
    subject_returns, benchmark_returns = comparison.paired(portfolio.key)
    assert len(subject_returns) == len(benchmark_returns) == len(comparison.days)


def test_the_matrices_cannot_be_mutated_by_a_caller():
    """Every relative family reads these, so one caller changing a vector in place
    would silently move numbers another family already reported."""
    portfolio, benchmark = two_subjects(60)
    comparison = align_subjects([portfolio, benchmark])

    with pytest.raises(TypeError):
        comparison.returns["portfolio:p1"] = ()
    with pytest.raises(TypeError):
        comparison.wealth["anything"] = ()


# ============================================================ conventions


def _with(**overrides) -> AnalyticsConventions:
    return AnalyticsConventions(**overrides)


def test_subjects_computed_on_different_return_bases_cannot_be_compared():
    """One subject including dividends and the other not is not a difference in
    performance, and a tracking error across it would measure the convention."""
    portfolio, benchmark = two_subjects(300)
    object.__setattr__(
        benchmark.result, "conventions", _with(return_basis="price_return")
    )

    comparison = align_subjects([portfolio, benchmark])

    assert comparison.status is ComparisonStatus.INCOMPATIBLE_CONVENTIONS
    assert any(c.field == "return_basis" and c.blocking for c in comparison.conflicts)
    assert comparison.days == ()


def test_a_different_annualization_factor_also_blocks():
    portfolio, benchmark = two_subjects(300)
    object.__setattr__(
        benchmark.result, "conventions", _with(trading_days_per_year=260)
    )
    comparison = align_subjects([portfolio, benchmark])
    assert comparison.status is ComparisonStatus.INCOMPATIBLE_CONVENTIONS


def test_a_different_rebalance_policy_is_reported_but_does_not_block():
    """Rebalancing differently is the most consequential thing a comparison can
    reveal. Normalizing it away would delete the finding."""
    portfolio, benchmark = two_subjects(300)
    object.__setattr__(
        benchmark.result, "conventions", _with(rebalance_policy="none")
    )

    comparison = align_subjects([portfolio, benchmark])

    assert comparison.status is ComparisonStatus.OK
    conflict = next(c for c in comparison.conflicts if c.field == "rebalance_policy")
    assert conflict.blocking is False
    assert "real difference" in conflict.message


def test_identical_conventions_produce_no_conflicts():
    portfolio, benchmark = two_subjects(300)
    assert convention_conflicts([portfolio, benchmark]) == ()


def test_the_comparison_hash_changes_when_a_subject_changes():
    portfolio, benchmark = two_subjects(300)
    comparison = align_subjects([portfolio, benchmark])
    first = comparison.conventions.config_hash(comparison.subjects)

    object.__setattr__(
        portfolio.result, "conventions", _with(portfolio_version_no=99)
    )
    second = comparison.conventions.config_hash(comparison.subjects)

    assert first != second, "a stored comparison must not outlive its subjects"


def test_the_comparison_hash_is_stable_for_identical_inputs():
    portfolio, benchmark = two_subjects(300)
    a = align_subjects([portfolio, benchmark])
    b = align_subjects([portfolio, benchmark])
    assert a.conventions.config_hash(a.subjects) == b.conventions.config_hash(b.subjects)


# ============================================================ projection


def test_restricting_a_series_keeps_its_values_and_drops_the_other_days():
    portfolio, benchmark = two_subjects(300)
    comparison = align_subjects([portfolio, benchmark])
    kept = comparison.days[10:20]

    projected = restrict_series(portfolio.result.series, kept)

    assert projected.days == tuple(kept)
    assert len(projected.returns) == 10
    assert projected.tickers == portfolio.result.series.tickers
    # Values are carried across, never recomputed.
    original = {d: i for i, d in enumerate(portfolio.result.series.days)}
    for i, day in enumerate(kept):
        assert projected.returns[i] == portfolio.result.series.returns[original[day]]
        for ticker in projected.tickers:
            assert (
                projected.weights[ticker][i]
                == portfolio.result.series.weights[ticker][original[day]]
            )


def test_a_projected_series_matches_the_aligned_return_matrix_exactly():
    """This is what makes attribution reconcile against the same active return
    every other metric measured."""
    full = sessions(300)
    gappy = full[:150] + full[151:]
    portfolio = subject_from_weights(
        "p", "Full", {"AAA": 1.0}, {"AAA": [0.001] * len(full)}, days=full
    )
    benchmark = subject_from_weights(
        "b", "Gappy", {"SPY": 1.0}, {"SPY": [0.0005] * len(gappy)},
        days=gappy, benchmark=True,
    )
    comparison = align_subjects([portfolio, benchmark])

    projected = restrict_series(portfolio.result.series, comparison.days)
    assert projected.returns == comparison.returns[portfolio.key]


# ============================================================ review regressions


def test_a_benchmark_that_cannot_be_built_is_its_own_failure():
    """Without this the comparison proceeds with an OK status while every
    benchmark-relative metric silently reports "no benchmark" — and overlap and
    the verdict read the failed benchmark's stale weights as though real."""
    days = sessions(300)
    portfolio = subject_from_weights(
        "p", "Mine", {"AAA": 1.0}, {"AAA": [0.001] * 300}, days=days
    )
    other = subject_from_weights(
        "q", "Also mine", {"BBB": 1.0}, {"BBB": [0.0008] * 300}, days=days
    )
    # A benchmark whose only constituent has no loaded history.
    broken = subject_from_weights(
        "gone", "Broken index", {"SPY": 1.0}, {}, days=days, benchmark=True
    )

    comparison = align_subjects([portfolio, other, broken])

    assert comparison.status is ComparisonStatus.BENCHMARK_UNAVAILABLE
    assert "Broken index" in comparison.message
    assert comparison.days == ()


def test_a_comparison_with_a_broken_benchmark_computes_no_relative_family():
    from ramos.comparison import compare
    from tests.subjects import flat_curve

    days = sessions(300)
    portfolio = subject_from_weights(
        "p", "Mine", {"AAA": 1.0}, {"AAA": [0.001] * 300}, days=days
    )
    other = subject_from_weights(
        "q", "Also mine", {"BBB": 1.0}, {"BBB": [0.0008] * 300}, days=days
    )
    broken = subject_from_weights(
        "gone", "Broken index", {"SPY": 1.0}, {}, days=days, benchmark=True
    )

    result = compare([portfolio, other, broken], risk_free=flat_curve())

    assert result.status is ComparisonStatus.BENCHMARK_UNAVAILABLE
    assert result.overlap == {}
    assert result.verdicts == {}
    assert result.attribution == {}


def test_subjects_computed_under_different_engine_versions_cannot_be_compared():
    """A version bump is exactly when a metric definition is most likely to have
    changed, so matching every other convention is not enough."""
    portfolio, benchmark = two_subjects(300)
    object.__setattr__(benchmark.result, "conventions", _with(engine_version="9.9.9"))

    comparison = align_subjects([portfolio, benchmark])

    assert comparison.status is ComparisonStatus.INCOMPATIBLE_CONVENTIONS
    assert any(c.field == "engine_version" and c.blocking for c in comparison.conflicts)


def test_a_different_drift_tolerance_is_reported_even_under_the_same_policy():
    portfolio, benchmark = two_subjects(300)
    object.__setattr__(
        benchmark.result,
        "conventions",
        _with(rebalance_policy="threshold", rebalance_threshold_bps=500),
    )
    comparison = align_subjects([portfolio, benchmark])
    fields = {c.field for c in comparison.conflicts}
    assert "rebalance_threshold_bps" in fields


def test_narrowing_a_window_after_the_fact_is_disclosed():
    """`requested_start` is only sound because the caller analysed every subject
    over that window first. When it narrows a wider analysis instead, the weights
    on the first day carry drift a fresh analysis would not have — so the
    comparison says so rather than letting the reader assume otherwise."""
    days = sessions(300)
    portfolio, benchmark = two_subjects(days_a=days)

    comparison = align_subjects(
        [portfolio, benchmark], requested_start=days[100], requested_end=days[250]
    )

    conflict = next(c for c in comparison.conflicts if c.field == "requested_window")
    assert conflict.blocking is False
    assert "narrowed after" in conflict.message


def test_a_correctly_windowed_comparison_is_not_flagged_as_narrowed():
    days = sessions(300)
    portfolio, benchmark = two_subjects(days_a=days)
    comparison = align_subjects(
        [portfolio, benchmark], requested_start=days[0], requested_end=days[-1]
    )
    assert all(c.field != "requested_window" for c in comparison.conflicts)
