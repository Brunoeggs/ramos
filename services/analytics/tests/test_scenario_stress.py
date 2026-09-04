"""Volatility and correlation stress. Pure, no database.

The two claims this file exists to pin:

1. Multiplying volatility by `m` multiplies covariance by `m^2`. Getting this
   wrong understates a 2x stress by half and passes every test that does not
   check it specifically.
2. The correlation transformation produces a valid matrix at every setting, by
   construction rather than by repair. Phase 4's rule is that validity is
   measured and never silently fixed; this transformation is chosen so that
   nothing needs fixing.
"""

from __future__ import annotations

import math
import random

import pytest

from ramos.risk.decomposition import decompose
from ramos.risk.matrix import correlation_matrix, validity
from ramos.risk.spectral import symmetric_eigen
from ramos.scenarios import (
    Evidence,
    ScenarioDefinition,
    ScenarioKind,
    ScenarioStatus,
    StressAssumptions,
    converge_correlation,
    run_stress,
    stress_state,
    stressed_covariance,
    volatilities,
)
from tests.scenario_fixtures import state

SIGMAS = [0.20, 0.30, 0.15]
CORRELATIONS = [
    [1.0, 0.5, -0.3],
    [0.5, 1.0, 0.2],
    [-0.3, 0.2, 1.0],
]


def book(weights=(0.4, 0.35, 0.25)):
    return state(["A", "B", "C"], list(weights), SIGMAS, CORRELATIONS)


def stress(**kwargs) -> ScenarioDefinition:
    return ScenarioDefinition(
        key="t",
        name="t",
        kind=ScenarioKind.RISK_STRESS,
        stress=StressAssumptions(**kwargs),
    )


# ======================================================== volatility vs variance


@pytest.mark.parametrize("multiplier", [1.25, 1.5, 2.0, 3.0, 0.5])
def test_scaling_volatility_scales_covariance_by_the_square(multiplier):
    base = book().covariance
    stressed = stressed_covariance(base, volatility_multiplier=multiplier)

    for i in range(len(base.tickers)):
        for j in range(len(base.tickers)):
            assert stressed.cells[i][j] == pytest.approx(
                base.cells[i][j] * multiplier * multiplier, rel=1e-12
            )


@pytest.mark.parametrize("multiplier", [1.5, 2.0])
def test_the_per_security_volatilities_scale_linearly(multiplier):
    base = book().covariance
    stressed = stressed_covariance(base, volatility_multiplier=multiplier)
    before, after = volatilities(base), volatilities(stressed)
    for b, a in zip(before, after):
        assert a == pytest.approx(b * multiplier, rel=1e-12)


def test_the_assumptions_object_states_the_square_itself():
    """So no call site has to remember to square it."""
    assumptions = StressAssumptions(volatility_multiplier=2.0)
    assert assumptions.covariance_multiplier == 4.0


def test_portfolio_volatility_scales_linearly_with_the_multiplier():
    """`sqrt(w' (m^2 Sigma) w) = m sqrt(w' Sigma w)` — the end-to-end check."""
    st = book()
    base = decompose(st).volatility.value
    child = stress_state(st, volatility_multiplier=2.0)
    stressed = decompose(child).volatility.value
    assert stressed == pytest.approx(base * 2.0, rel=1e-12)


def test_scaling_volatility_leaves_correlations_untouched():
    base = book().covariance
    stressed = stressed_covariance(base, volatility_multiplier=2.5)
    before = correlation_matrix(base)
    after = correlation_matrix(stressed)
    for i in range(3):
        for j in range(3):
            assert after.cells[i][j] == pytest.approx(before.cells[i][j], abs=1e-12)


# ========================================================== correlation validity


@pytest.mark.parametrize("convergence", [0.0, 0.1, 0.25, 0.5, 0.75, 0.9, 1.0])
def test_the_stressed_correlation_matrix_stays_valid(convergence):
    base = correlation_matrix(book().covariance)
    stressed = converge_correlation(base, convergence)

    n = len(stressed.tickers)
    for i in range(n):
        assert stressed.cells[i][i] == pytest.approx(1.0, abs=1e-15)
        for j in range(n):
            assert stressed.cells[i][j] == pytest.approx(stressed.cells[j][i], abs=1e-15)
            assert -1.0 - 1e-12 <= stressed.cells[i][j] <= 1.0 + 1e-12

    spectrum = symmetric_eigen(stressed.cells)
    assert spectrum is not None and spectrum.converged
    assert min(spectrum.values) > -1e-9, "the transformation produced a non-PSD matrix"


def test_convergence_of_zero_returns_the_original_bit_for_bit():
    base = correlation_matrix(book().covariance)
    assert converge_correlation(base, 0.0).cells == base.cells


def test_a_full_stress_and_no_stress_are_the_same_object():
    """`m=1, lambda=0` short-circuits rather than rebuilding an identical matrix."""
    base = book().covariance
    assert stressed_covariance(base) is base


def test_negative_correlations_converge_upward():
    """A hedge that stops working is what a correlation stress means."""
    base = correlation_matrix(book().covariance)
    assert base.cells[0][2] < 0
    for convergence in (0.25, 0.5, 1.0):
        stressed = converge_correlation(base, convergence)
        assert stressed.cells[0][2] > base.cells[0][2]
    assert converge_correlation(base, 1.0).cells[0][2] == pytest.approx(1.0)


def test_full_convergence_reaches_a_single_factor():
    base = correlation_matrix(book().covariance)
    stressed = converge_correlation(base, 1.0)
    n = len(stressed.tickers)
    for i in range(n):
        for j in range(n):
            assert stressed.cells[i][j] == pytest.approx(1.0, abs=1e-15)


def test_the_transformation_is_valid_on_arbitrary_valid_matrices():
    """Randomised, because a single hand-built matrix proves nothing general."""
    rng = random.Random(20260819)
    for _ in range(60):
        n = rng.randint(2, 7)
        factors = [[rng.gauss(0, 1) for _ in range(n)] for _ in range(n)]
        gram = [
            [math.fsum(factors[i][k] * factors[j][k] for k in range(n)) for j in range(n)]
            for i in range(n)
        ]
        scale = [math.sqrt(gram[i][i]) for i in range(n)]
        cells = [[gram[i][j] / (scale[i] * scale[j]) for j in range(n)] for i in range(n)]

        from ramos.risk.matrix import RiskMatrix

        base = RiskMatrix(
            tickers=tuple(f"S{i}" for i in range(n)),
            cells=tuple(tuple(row) for row in cells),
            basis="correlation",
        )
        for convergence in (0.0, 0.3, 0.6, 1.0):
            stressed = converge_correlation(base, convergence)
            spectrum = symmetric_eigen(stressed.cells)
            assert spectrum is not None
            assert min(spectrum.values) > -1e-9


def test_a_naive_additive_stress_would_not_have_been_valid():
    """Recorded as the reason the transformation is a convergence and not a sum."""
    base = correlation_matrix(book().covariance)
    n = len(base.tickers)
    naive = [
        [1.0 if i == j else max(-1.0, min(1.0, base.cells[i][j] + 0.6)) for j in range(n)]
        for i in range(n)
    ]
    spectrum = symmetric_eigen(naive)
    assert spectrum is not None
    assert min(spectrum.values) < -1e-6, (
        "if this ever passes, the example no longer demonstrates the hazard"
    )


# ============================================================= combined stress


def test_combined_stress_composes_both_assumptions():
    base = book().covariance
    combined = stressed_covariance(
        base, volatility_multiplier=1.5, correlation_convergence=0.4
    )
    only_correlation = stressed_covariance(base, correlation_convergence=0.4)

    # Correlations come from the convergence alone; the multiplier does not touch them.
    a = correlation_matrix(combined)
    b = correlation_matrix(only_correlation)
    for i in range(3):
        for j in range(3):
            assert a.cells[i][j] == pytest.approx(b.cells[i][j], abs=1e-12)

    # Volatilities come from the multiplier alone.
    for before, after in zip(volatilities(base), volatilities(combined)):
        assert after == pytest.approx(before * 1.5, rel=1e-12)


def test_combined_stress_has_no_order():
    """One formula, `D' R' D'`, so there is no sequence that could differ."""
    base = book().covariance
    once = stressed_covariance(
        base, volatility_multiplier=1.5, correlation_convergence=0.4
    )
    # Applying them in either sequence must reach the same matrix.
    then_vol = stressed_covariance(
        stressed_covariance(base, correlation_convergence=0.4),
        volatility_multiplier=1.5,
    )
    then_corr = stressed_covariance(
        stressed_covariance(base, volatility_multiplier=1.5),
        correlation_convergence=0.4,
    )
    for i in range(3):
        for j in range(3):
            assert once.cells[i][j] == pytest.approx(then_vol.cells[i][j], rel=1e-12)
            assert once.cells[i][j] == pytest.approx(then_corr.cells[i][j], rel=1e-12)


# ============================================================== the base state


def test_the_base_state_is_never_mutated():
    st = book()
    before = (st.covariance.cells, st.correlation.cells, st.weights, st.derived_from)
    stress_state(st, volatility_multiplier=3.0, correlation_convergence=1.0)
    run_stress(
        stress(volatility_multiplier=3.0, correlation_convergence=1.0),
        st,
        portfolio_id="p",
    )
    after = (st.covariance.cells, st.correlation.cells, st.weights, st.derived_from)
    assert before == after


def test_the_derived_state_says_it_is_derived():
    child = stress_state(book(), volatility_multiplier=1.5)
    assert child.derived_from == "risk_stress"
    assert book().derived_from is None


# ============================================================= risk, not return


def test_a_risk_stress_has_no_field_for_a_loss():
    """The structural guarantee behind §34, checked rather than assumed."""
    result = run_stress(
        stress(volatility_multiplier=2.0), book(), portfolio_id="p"
    )
    payload = result.as_dict()
    assert not [k for k in payload if "impact" in k or "loss" in k or "return" in k]
    assert result.evidence is Evidence.MODELED


def test_a_stress_reports_what_it_did_to_risk():
    result = run_stress(
        stress(volatility_multiplier=1.5, correlation_convergence=0.4),
        book(),
        portfolio_id="p",
    )
    assert result.status is ScenarioStatus.AVAILABLE
    assert result.stressed_volatility > result.base_volatility
    assert result.volatility_change == pytest.approx(
        result.stressed_volatility - result.base_volatility
    )
    assert result.stressed_effective_dimensions <= result.base_effective_dimensions


def test_correlation_convergence_alone_raises_risk_without_touching_volatilities():
    """Diversification is what collapses; the individual securities are unchanged."""
    st = book()
    result = run_stress(stress(correlation_convergence=0.6), st, portfolio_id="p")
    child = stress_state(st, correlation_convergence=0.6)

    for before, after in zip(volatilities(st.covariance), volatilities(child.covariance)):
        assert after == pytest.approx(before, rel=1e-12)
    assert result.stressed_volatility > result.base_volatility
    assert result.stressed_diversification < result.base_diversification


def test_full_convergence_is_reported_as_near_singular_rather_than_hidden():
    """Perfect correlation is genuinely rank one, and saying so is the honest answer."""
    result = run_stress(stress(correlation_convergence=1.0), book(), portfolio_id="p")
    assert result.status is ScenarioStatus.AVAILABLE
    assert result.stressed_matrix_status == "near_singular"
    assert any("near-singular" in w for w in result.warnings)


# ================================================================== validation


@pytest.mark.parametrize(
    "kwargs",
    [
        {"volatility_multiplier": 0.0},
        {"volatility_multiplier": -1.0},
        {"volatility_multiplier": float("nan")},
        {"volatility_multiplier": float("inf")},
        {"correlation_convergence": -0.1},
        {"correlation_convergence": 1.5},
        {"correlation_convergence": float("nan")},
    ],
)
def test_an_impossible_stress_is_refused(kwargs):
    assert stressed_covariance(book().covariance, **kwargs) is None
    result = run_stress(stress(**kwargs), book(), portfolio_id="p")
    assert result.status is ScenarioStatus.INVALID_SCENARIO
    assert result.stressed_volatility is None


def test_a_stress_that_changes_nothing_is_refused():
    result = run_stress(stress(), book(), portfolio_id="p")
    assert result.status is ScenarioStatus.INVALID_SCENARIO


def test_the_stress_parameters_are_in_the_fingerprint():
    a = stress(volatility_multiplier=1.5)
    b = stress(volatility_multiplier=2.0)
    c = stress(volatility_multiplier=1.5, correlation_convergence=0.2)
    assert len({a.config_hash(), b.config_hash(), c.config_hash()}) == 3
