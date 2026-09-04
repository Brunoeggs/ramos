"""Modeled risk, MCTR/CCTR, the factor split, and conditional correlation.

Two disciplines run through this file.

**Every headline is validated through a second, independent path.** Modeled
volatility from `sqrt(wᵀΣw)` is checked against the sample standard deviation of a
fixed-weight return series built longhand in the fixtures. The two are the same
quantity by an algebraic identity, so any disagreement is a bug in one of them, and
neither is computed from the other.

**Long/short and leverage are tested first, not last.** Phase 2's one critical
defect appeared only in a leveraged long/short book, and Phase 3's appeared only in
a levered one. Phase 4 touches signed weights in more formulas than either phase,
so the hedged, levered and market-neutral cases are treated as the normal case
here rather than as edge cases appended at the end.
"""

from __future__ import annotations

import math

import pytest

from ramos.analytics.stats import stdev, variance
from ramos.risk.conditional import (
    MATERIAL_ASYMMETRY,
    MIN_CONDITIONAL_SAMPLE,
    conditional_correlation,
    stressed_days,
)
from ramos.risk.decomposition import (
    RECONCILIATION_TOLERANCE,
    decompose,
    volatility_of,
)
from ramos.risk.factor import factor_split, portfolio_series
from ramos.risk.matrix import RiskMatrix, validity
from ramos.risk.types import FamilyStatus, RiskConventions, RiskState
from tests.risk_fixtures import (
    HAND_MATRIX,
    HAND_VOLATILITY,
    factor_returns,
    fixed_weight_series,
    loaded_on,
    sessions,
    state_from,
)

ANNUAL = math.sqrt(252)


def hand_state():
    """A state over the hand-checkable matrix.

    `validity` is computed rather than defaulted: `decompose` refuses to report
    from a matrix nothing has inspected, which is the behaviour under test
    elsewhere and would otherwise make these two assertions silently vacuous.
    """
    matrix = RiskMatrix(tickers=("A", "B"), cells=HAND_MATRIX, annualized=True)
    return RiskState(
        tickers=("A", "B"),
        days=tuple(sessions(400)),
        columns={"A": (0.0,), "B": (0.0,)},
        weights=(0.5, 0.5),
        covariance=matrix,
        validity=validity(matrix),
        conventions=RiskConventions(),
    )


def two_asset_state(**weights):
    factor = factor_returns(600)
    columns = {
        "A": loaded_on(factor, 1.2, noise=0.007, seed=1),
        "B": loaded_on(factor, 0.8, noise=0.004, seed=2),
    }
    return state_from(columns, weights)


def hedged_state(weights, *, cash=0.0):
    """Three securities that share a factor, so a short in one genuinely offsets."""
    factor = factor_returns(750, seed=11)
    columns = {
        "A": loaded_on(factor, 1.1, noise=0.006, seed=1),
        "B": loaded_on(factor, 0.9, noise=0.005, seed=2),
        "H": loaded_on(factor, 1.0, noise=0.002, seed=3),
    }
    return state_from(columns, weights, cash=cash)


# ============================================================ modeled volatility


def test_modeled_volatility_equals_the_fixed_weight_series_standard_deviation():
    """The independent check. `sqrt(wᵀΣw)` and the sample standard deviation of
    `Σ wᵢ rᵢ(t)` are the same quantity by identity; the fixture builds the series
    longhand so this is not the engine agreeing with itself."""
    state = two_asset_state(A=0.6, B=0.4)
    result = decompose(state)

    direct = stdev(fixed_weight_series(state)) * ANNUAL
    assert result.volatility.value == pytest.approx(direct, abs=1e-15)


def test_modeled_variance_matches_a_hand_computed_quadratic_form():
    """Σ = [[0.04, 0.006], [0.006, 0.09]], w = (0.5, 0.5) → wᵀΣw = 0.0355."""
    result = decompose(hand_state())

    assert result.variance.value == pytest.approx(0.0355, abs=1e-15)
    assert result.volatility.value == pytest.approx(HAND_VOLATILITY, abs=1e-15)


def test_the_contributions_match_a_hand_computed_decomposition():
    """MCTR₁ = 0.023/σₚ, MCTR₂ = 0.048/σₚ, CCTRᵢ = wᵢ·MCTRᵢ, all on paper."""
    result = decompose(hand_state())
    by_ticker = {c.ticker: c for c in result.contributions}

    assert by_ticker["A"].marginal == pytest.approx(0.023 / HAND_VOLATILITY, abs=1e-14)
    assert by_ticker["B"].marginal == pytest.approx(0.048 / HAND_VOLATILITY, abs=1e-14)
    assert by_ticker["A"].component == pytest.approx(
        0.5 * 0.023 / HAND_VOLATILITY, abs=1e-14
    )


def test_contributions_sum_to_modeled_volatility_exactly():
    """Euler's identity, and the reason a risk decomposition is worth reporting:
    the parts add to the whole without anyone forcing them to."""
    state = two_asset_state(A=0.7, B=0.3)
    result = decompose(state)

    total = math.fsum(c.component for c in result.contributions)
    assert total == pytest.approx(result.volatility.value, abs=RECONCILIATION_TOLERANCE)
    assert result.reconciled
    assert abs(result.residual) < RECONCILIATION_TOLERANCE


def test_shares_sum_to_one():
    state = hedged_state({"A": 0.8, "B": 0.5, "H": -0.3})
    result = decompose(state)

    assert math.fsum(c.share for c in result.contributions) == pytest.approx(
        1.0, abs=1e-12
    )


# ============================================================ long/short, leverage


@pytest.mark.parametrize(
    "label,weights,cash",
    [
        ("long only", {"A": 0.6, "B": 0.4}, 0.0),
        ("leveraged long", {"A": 0.9, "B": 0.6}, -0.5),
        ("130/30", {"A": 0.8, "B": 0.5, "H": -0.3}, 0.0),
        ("market neutral", {"A": 0.5, "B": 0.5, "H": -1.0}, 1.0),
        ("high gross low net", {"A": 1.2, "B": 1.0, "H": -2.0}, 0.8),
        ("large cash residual", {"A": 0.2, "B": 0.1}, 0.7),
        ("concentrated short", {"A": 0.2, "H": -0.8}, 1.6),
    ],
)
def test_every_exposure_shape_reconciles_and_matches_the_direct_path(
    label, weights, cash
):
    """One parametrized guarantee across every book shape Phase 5 will score.
    A decomposition that only holds for long-only portfolios is the defect
    Phases 2 and 3 each shipped once."""
    state = hedged_state(weights, cash=cash)
    result = decompose(state)

    direct = stdev(fixed_weight_series(state)) * ANNUAL
    assert result.volatility.value == pytest.approx(direct, abs=1e-14), label
    assert result.reconciled, label
    assert math.fsum(c.component for c in result.contributions) == pytest.approx(
        result.volatility.value, abs=RECONCILIATION_TOLERANCE
    ), label


def test_a_hedge_contributes_negative_risk():
    """Not "a small amount of risk" — risk removed. Taking absolute values to keep
    the chart tidy would report the hedge as a second long position."""
    state = hedged_state({"A": 0.8, "B": 0.5, "H": -0.3})
    result = decompose(state)
    hedge = next(c for c in result.contributions if c.ticker == "H")

    assert hedge.weight < 0
    assert hedge.component < 0
    assert hedge.share < 0


def test_a_share_may_exceed_one_hundred_percent_when_a_hedge_offsets_it():
    """If one leg carries 130% of the risk and a hedge carries −30%, both are
    correct and they reconcile. Clamping into 0–100 would be a lie that adds up."""
    state = hedged_state({"A": 1.0, "H": -0.5}, cash=0.5)
    result = decompose(state)
    by_ticker = {c.ticker: c for c in result.contributions}

    assert by_ticker["A"].share > 1.0
    assert by_ticker["H"].share < 0.0
    assert math.fsum(c.share for c in result.contributions) == pytest.approx(
        1.0, abs=1e-12
    )


def test_a_hedged_book_can_carry_more_gross_and_less_risk():
    """The case a naive risk model gets backwards: four times the gross exposure
    and lower modeled volatility, because the legs offset."""
    plain = decompose(hedged_state({"A": 0.6, "B": 0.4}))
    hedged = decompose(hedged_state({"A": 1.2, "B": 1.0, "H": -2.0}, cash=0.8))

    assert hedged.volatility.value < plain.volatility.value


def test_exposure_is_reported_on_both_gross_and_net():
    state = hedged_state({"A": 1.2, "B": 1.0, "H": -2.0}, cash=0.8)

    assert state.net_exposure == pytest.approx(0.2, abs=1e-12)
    assert state.gross_exposure == pytest.approx(4.2, abs=1e-12)
    assert state.long_exposure == pytest.approx(2.2, abs=1e-12)
    assert state.short_exposure == pytest.approx(-2.0, abs=1e-12)


def test_a_market_neutral_book_has_no_leverage_ratio_rather_than_an_infinite_one():
    """Gross over a net of zero is the infinity Starlette then refuses to encode.
    The gross exposure is the number that matters and is reported directly."""
    state = hedged_state({"A": 0.5, "B": 0.5, "H": -1.0}, cash=1.0)

    assert abs(state.net_exposure) < 1e-12
    assert state.leverage_ratio is None
    assert state.gross_exposure == pytest.approx(2.0, abs=1e-12)


def test_excess_contribution_compares_risk_share_against_gross_weight_share():
    """The architecture calls ranking by risk rather than by weight "the insight".
    The weight share is taken on gross so a short's share is not negative, which
    would make the comparison meaningless."""
    state = hedged_state({"A": 0.8, "B": 0.5, "H": -0.3})
    result = decompose(state)
    gross = state.gross_exposure

    for contribution in result.contributions:
        expected = contribution.share - abs(contribution.weight) / gross
        assert contribution.excess == pytest.approx(expected, abs=1e-12)


# ============================================================ degenerate cases


def test_a_perfectly_hedged_book_reports_its_total_but_not_its_split():
    """σₚ is genuinely zero, so every marginal contribution divides by nothing.
    The total is real and reportable; the split is not."""
    factor = factor_returns(400, seed=21)
    columns = {"A": list(factor), "B": list(factor)}
    state = state_from(columns, {"A": 1.0, "B": -1.0}, cash=1.0)
    result = decompose(state)

    assert result.volatility.value == pytest.approx(0.0, abs=1e-12)
    assert result.status is FamilyStatus.NOT_APPLICABLE
    assert result.contributions == ()
    assert "offset each other" in result.note


def test_an_unusable_matrix_yields_no_risk_figures_rather_than_zero():
    """Never a zero standing in for a number nobody computed."""
    state = RiskState(
        tickers=("A", "B"),
        days=tuple(sessions(100)),
        columns={"A": (0.0,), "B": (0.0,)},
        weights=(0.5, 0.5),
        covariance=RiskMatrix(tickers=("A", "B"), cells=((0.04, 0.30), (0.30, 0.09))),
        conventions=RiskConventions(),
    )
    from ramos.risk.matrix import validity

    state = RiskState(
        tickers=state.tickers,
        days=state.days,
        columns=state.columns,
        weights=state.weights,
        covariance=state.covariance,
        validity=validity(state.covariance),
        conventions=RiskConventions(),
    )
    result = decompose(state)

    assert not result.available
    assert result.volatility.value is None
    assert result.contributions == ()


def test_the_diversification_ratio_is_one_when_nothing_diversifies():
    """Two copies of the same security diversify nothing, so the undiversified
    sum and the modeled volatility coincide."""
    factor = factor_returns(300, seed=31)
    state = state_from({"A": list(factor), "B": list(factor)}, {"A": 0.5, "B": 0.5})
    result = decompose(state)

    assert result.diversification_ratio.value == pytest.approx(1.0, abs=1e-9)


def test_the_diversification_ratio_exceeds_one_when_holdings_offset():
    state = two_asset_state(A=0.5, B=0.5)
    assert decompose(state).diversification_ratio.value > 1.0


def test_volatility_of_agrees_with_the_full_decomposition():
    """The what-if engine calls the cheap path thousands of times; it must not be
    a second opinion about the same number."""
    state = hedged_state({"A": 0.8, "B": 0.5, "H": -0.3})

    assert volatility_of(state) == pytest.approx(
        decompose(state).volatility.value, abs=1e-15
    )


# ============================================================ factor split


def test_the_factor_split_reconciles_to_modeled_variance_exactly():
    """OLS decomposes variance exactly: var(y) = β²var(x) + var(ε). Assembling the
    portfolio split from per-security residual variances instead would assume
    residuals are uncorrelated, and the shortfall would have to be normalized away."""
    factor = factor_returns(800, seed=41)
    columns = {
        "A": loaded_on(factor, 1.2, noise=0.007, seed=1),
        "B": loaded_on(factor, 0.8, noise=0.004, seed=2),
    }
    state = state_from(columns, {"A": 0.6, "B": 0.4})
    split = factor_split(state, factor, benchmark_label="Market")

    total = split.systematic_variance.value + split.idiosyncratic_variance.value
    assert total == pytest.approx(split.total_variance.value, abs=1e-15)
    assert split.reconciled
    assert abs(split.residual) < 1e-12


def test_the_factor_splits_total_is_the_same_number_the_decomposition_reports():
    """Two paths to modeled variance — through Σ and through the series — must not
    be two opinions."""
    factor = factor_returns(800, seed=43)
    columns = {
        "A": loaded_on(factor, 1.1, seed=1),
        "B": loaded_on(factor, 0.6, seed=2),
    }
    state = state_from(columns, {"A": 0.55, "B": 0.45})

    assert factor_split(state, factor).total_variance.value == pytest.approx(
        decompose(state).variance.value, abs=1e-15
    )


def test_known_betas_are_recovered():
    factor = factor_returns(2000, seed=47)
    columns = {
        "A": loaded_on(factor, 1.2, noise=0.003, seed=1),
        "B": loaded_on(factor, 0.8, noise=0.003, seed=2),
    }
    split = factor_split(state_from(columns, {"A": 0.5, "B": 0.5}), factor)
    by_ticker = {s.ticker: s for s in split.securities}

    assert by_ticker["A"].beta == pytest.approx(1.2, abs=0.05)
    assert by_ticker["B"].beta == pytest.approx(0.8, abs=0.05)


def test_portfolio_beta_is_the_weighted_sum_of_security_betas():
    """An identity, not a coincidence: β_p = cov(Σwᵢrᵢ, m)/var(m) = Σwᵢβᵢ."""
    factor = factor_returns(900, seed=53)
    columns = {
        "A": loaded_on(factor, 1.3, seed=1),
        "B": loaded_on(factor, 0.5, seed=2),
    }
    weights = {"A": 0.7, "B": 0.3}
    state = state_from(columns, weights)
    split = factor_split(state, factor)
    by_ticker = {s.ticker: s for s in split.securities}

    expected = math.fsum(weights[t] * by_ticker[t].beta for t in weights)
    assert split.beta.value == pytest.approx(expected, abs=1e-12)


def test_a_book_that_is_all_market_is_almost_all_systematic():
    factor = factor_returns(900, seed=59)
    columns = {"A": loaded_on(factor, 1.0, noise=1e-6, seed=1),
               "B": loaded_on(factor, 1.0, noise=1e-6, seed=2)}
    split = factor_split(state_from(columns, {"A": 0.5, "B": 0.5}), factor)

    assert split.systematic_share.value > 0.99


def test_a_book_uncorrelated_with_the_factor_is_almost_all_idiosyncratic():
    factor = factor_returns(900, seed=61)
    columns = {
        "A": loaded_on(factor, 0.0, noise=0.010, seed=1),
        "B": loaded_on(factor, 0.0, noise=0.010, seed=2),
    }
    split = factor_split(state_from(columns, {"A": 0.5, "B": 0.5}), factor)

    assert split.systematic_share.value < 0.05


def test_a_flat_factor_explains_nothing_rather_than_dividing_by_zero():
    factor = [0.0] * 400
    columns = {"A": factor_returns(400, seed=67), "B": factor_returns(400, seed=71)}
    split = factor_split(state_from(columns, {"A": 0.5, "B": 0.5}), factor)

    assert split.status is FamilyStatus.NOT_APPLICABLE
    assert "never moved" in split.note


def test_a_mismatched_factor_calendar_is_refused():
    columns = {"A": factor_returns(300, seed=73), "B": factor_returns(300, seed=79)}
    split = factor_split(state_from(columns, {"A": 0.5, "B": 0.5}), [0.01] * 299)

    assert not split.available
    assert "same calendar" in split.note


def test_too_little_history_withholds_the_regression():
    factor = factor_returns(40, seed=83)
    columns = {"A": loaded_on(factor, 1.0, seed=1), "B": loaded_on(factor, 0.5, seed=2)}
    split = factor_split(state_from(columns, {"A": 0.5, "B": 0.5}), factor)

    assert split.status is FamilyStatus.INSUFFICIENT_HISTORY


def test_the_fixed_weight_series_is_the_one_the_variance_identity_needs():
    """The engine's own series helper must agree with the longhand fixture."""
    state = hedged_state({"A": 0.8, "B": 0.5, "H": -0.3})
    engine = portfolio_series(state)
    longhand = fixed_weight_series(state)

    assert engine == pytest.approx(longhand, abs=1e-18)
    assert variance(engine) * 252 == pytest.approx(
        decompose(state).variance.value, abs=1e-15
    )


# ============================================================ conditional


def test_the_stressed_bucket_is_a_decile_of_the_window():
    benchmark = factor_returns(1000, seed=89)
    low, high, threshold = stressed_days(benchmark)

    assert len(low) == pytest.approx(100, abs=2)
    assert len(high) == pytest.approx(100, abs=2)
    assert all(benchmark[i] <= threshold for i in low)


def test_days_are_assigned_by_their_own_return_so_nothing_looks_ahead():
    """A day's bucket depends on that day's reference return and on nothing after
    it. Shuffling the future must not move a past day between buckets."""
    benchmark = factor_returns(500, seed=97)
    low_first, _, _ = stressed_days(benchmark)
    truncated = benchmark[:300]
    low_truncated, _, _ = stressed_days(truncated)

    # The threshold moves with the sample, but membership is still decided by each
    # day's own value against that threshold — never by a later day's return.
    for i in low_truncated:
        assert truncated[i] <= sorted(truncated)[max(0, int(300 * 0.10) - 1)]


def test_a_short_conditioned_sample_reports_no_correlation_at_all():
    """A correlation from eight observations should not appear as a confident risk
    statistic."""
    benchmark = factor_returns(120, seed=101)
    columns = {
        "A": loaded_on(benchmark, 1.0, seed=1),
        "B": loaded_on(benchmark, 0.6, seed=2),
    }
    result = conditional_correlation(state_from(columns, {"A": 0.5, "B": 0.5}), benchmark)

    assert result.status is FamilyStatus.INSUFFICIENT_SAMPLE
    assert result.average_stressed is None
    assert result.stressed_observations < MIN_CONDITIONAL_SAMPLE


def test_constant_correlation_data_shows_no_downside_asymmetry():
    """The disclosure that matters. Returns generated with a deliberately constant
    correlation structure must not produce a downside finding — and the raw shift
    against the all-session average *does*, which is why the summary is written
    from the asymmetry instead."""
    benchmark = factor_returns(1500, seed=103)
    columns = {
        "A": loaded_on(benchmark, 1.2, noise=0.007, seed=1),
        "B": loaded_on(benchmark, 0.8, noise=0.004, seed=2),
    }
    result = conditional_correlation(
        state_from(columns, {"A": 0.6, "B": 0.4}), benchmark, benchmark_label="Market"
    )

    assert result.available
    assert abs(result.downside_asymmetry) < 0.15
    # The confounded measure is materially negative on data where nothing changed.
    assert result.average_shift < -0.2


def test_a_book_that_genuinely_converges_when_falling_is_detected():
    """Built to converge on down days. The asymmetry finds it; the raw shift
    reports the opposite sign, which is the whole reason for the distinction."""
    benchmark = factor_returns(1500, seed=107)
    # Idiosyncratic noise matters here: without it both securities are a
    # deterministic function of the same reference and correlate at 0.99 in every
    # bucket, leaving no room for an asymmetry to show up either way.
    noise_a = factor_returns(1500, sigma=0.004, seed=211)
    noise_b = factor_returns(1500, sigma=0.004, seed=223)
    columns = {
        "A": [
            (1.6 if r < 0 else 0.9) * r + noise_a[i] for i, r in enumerate(benchmark)
        ],
        "B": [
            (1.5 if r < 0 else 0.5) * r + noise_b[i] for i, r in enumerate(benchmark)
        ],
    }
    result = conditional_correlation(
        state_from(columns, {"A": 0.5, "B": 0.5}), benchmark, benchmark_label="Market"
    )

    assert result.downside_asymmetry > MATERIAL_ASYMMETRY
    assert "more when the reference falls" in result.note


def test_a_mismatched_benchmark_calendar_is_refused():
    benchmark = factor_returns(400, seed=109)
    columns = {"A": loaded_on(benchmark, 1.0, seed=1), "B": loaded_on(benchmark, 0.5, seed=2)}
    result = conditional_correlation(
        state_from(columns, {"A": 0.5, "B": 0.5}), benchmark[:399]
    )

    assert not result.available
    assert "same calendar" in result.note


def test_one_holding_has_no_correlation_structure():
    benchmark = factor_returns(500, seed=113)
    result = conditional_correlation(
        state_from({"A": loaded_on(benchmark, 1.0, seed=1)}, {"A": 1.0}), benchmark
    )

    assert result.status is FamilyStatus.NOT_APPLICABLE


def test_the_sample_counts_are_always_reported_beside_the_number():
    benchmark = factor_returns(1200, seed=127)
    columns = {
        "A": loaded_on(benchmark, 1.0, seed=1),
        "B": loaded_on(benchmark, 0.5, seed=2),
    }
    result = conditional_correlation(state_from(columns, {"A": 0.5, "B": 0.5}), benchmark)

    assert result.stressed_observations >= MIN_CONDITIONAL_SAMPLE
    assert result.total_observations == 1200
    assert result.stress_threshold is not None


# ================================ found by review


def test_a_near_hedge_reconciles_perfectly_while_its_split_is_meaningless():
    """The Phase 4 analogue of Phase 3's Brinson defect, and the reason
    `AMPLIFIED_SPLIT` exists.

    Two near-identical securities at +1.00 and −0.98 produce shares of +192% and
    −92%. Every number is arithmetically correct, they sum to exactly 100%, and
    the covariance matrix is not even flagged near-singular — it sits at a
    condition number around 300. Read without a label, "this holding carries 192%
    of the risk" says something false about the book.
    """
    from ramos.risk.matrix import MatrixStatus, validity

    factor = factor_returns(800, seed=17)
    columns = {
        "A": loaded_on(factor, 1.000, noise=0.0008, seed=1),
        "B": loaded_on(factor, 0.995, noise=0.0008, seed=2),
    }
    state = state_from(columns, {"A": 1.0, "B": -0.98}, cash=0.98)
    result = decompose(state)

    # The matrix itself is fine, which is the point: matrix stability and split
    # stability are different questions.
    assert validity(state.covariance).status is MatrixStatus.OK

    # It reconciles exactly...
    assert result.reconciled
    assert math.fsum(c.share for c in result.contributions) == pytest.approx(
        1.0, abs=1e-12
    )
    # ...and the split is still too fragile to read, and says so.
    assert result.fragile
    assert result.diversification_ratio.value > 10.0
    assert "the split, which is not" in result.note


def test_an_ordinary_long_only_book_is_never_flagged_fragile():
    """The baseline. A long-only book diversifies a little and its split is
    perfectly readable."""
    result = decompose(two_asset_state(A=0.6, B=0.4))

    assert result.share_dispersion == pytest.approx(1.0, abs=1e-12)
    assert result.diversification_ratio.value < 2.0
    assert not result.fragile


@pytest.mark.parametrize(
    "label,weights,cash",
    [
        ("130/30", {"A": 0.8, "B": 0.5, "H": -0.3}, 0.0),
        ("market neutral", {"A": 0.5, "B": 0.5, "H": -1.0}, 1.0),
        ("high gross low net", {"A": 1.2, "B": 1.0, "H": -2.0}, 0.8),
    ],
)
def test_genuine_long_short_shapes_are_not_flagged_as_fragile(label, weights, cash):
    """The threshold must not cry wolf on the books this engine exists to report
    on. A real long/short strategy diversifies a lot — a market-neutral book
    measures 5.0 — and only a near-cancelling pair reaches ten."""
    result = decompose(hedged_state(weights, cash=cash))
    ratio = result.diversification_ratio.value

    assert not result.fragile, f"{label} ratio {ratio}"
    assert ratio < 10.0, label


def test_a_book_with_essentially_no_risk_gets_no_factor_narrative():
    """`factor_split` had no equivalent of `MIN_VOLATILITY`, so a book whose
    positions cancel almost entirely still received a confident "68% market, 32%
    specific" sentence about an amount too small to act on."""
    factor = factor_returns(800, seed=19)
    columns = {
        "A": loaded_on(factor, 1.0, noise=1e-7, seed=1),
        "B": loaded_on(factor, 1.0, noise=1e-7, seed=2),
    }
    state = state_from(columns, {"A": 1.0, "B": -1.0}, cash=1.0)
    split = factor_split(state, factor, benchmark_label="Market")

    assert split.status is FamilyStatus.NOT_APPLICABLE
    assert split.systematic_share is None or split.systematic_share.value is None
    assert "too small to act on" in split.note


def test_a_near_singular_matrix_names_the_holdings_that_collided():
    """A reader told their matrix is near-singular and not told which holdings
    caused it cannot act on the sentence."""
    from ramos.risk.matrix import covariance_matrix, validity

    factor = factor_returns(400, seed=23)
    base = loaded_on(factor, 1.0, seed=1)
    columns = {
        "TWINA": base,
        "TWINB": [r + 1e-11 * i for i, r in enumerate(base)],
        "OTHER": loaded_on(factor, 0.2, noise=0.02, seed=3),
    }
    report = validity(covariance_matrix(columns, ("OTHER", "TWINA", "TWINB")))

    assert "TWINA" in report.note and "TWINB" in report.note
    assert "correlation" in report.note
