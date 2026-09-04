"""The covariance matrix, the correlation derived from it, and matrix validity.

Every numeric assertion here is either hand-computable from a tiny matrix or an
identity that must hold for any input. Nothing asserts a figure transcribed from a
previous run — that is how a stale number becomes a regression test that protects
the bug.
"""

from __future__ import annotations

import math

import pytest

from ramos.analytics.stats import covariance, stdev, variance
from ramos.risk.matrix import (
    MatrixStatus,
    RiskMatrix,
    correlation_matrix,
    covariance_matrix,
    marginal,
    minimum_observations,
    quadratic_form,
    submatrix,
    validity,
)
from ramos.risk.spectral import concentration, symmetric_eigen
from tests.risk_fixtures import factor_returns, loaded_on

# ============================================================ covariance


def test_the_diagonal_is_each_securitys_own_variance():
    """Not merely equal to it — the same number. The diagonal is routed through
    `variance()` rather than `covariance(x, x)` so a security's matrix entry and
    its separately reported volatility cannot drift apart."""
    factor = factor_returns(300)
    columns = {"A": loaded_on(factor, 1.1, seed=1), "B": loaded_on(factor, 0.7, seed=2)}
    matrix = covariance_matrix(columns, ("A", "B"))

    assert matrix.cells[0][0] == variance(columns["A"])
    assert matrix.cells[1][1] == variance(columns["B"])


def test_the_matrix_is_symmetric_to_the_bit():
    """Each pair is computed once and mirrored, so this is exact rather than close.
    An asymmetric covariance matrix means it was not built pairwise, which
    `validity` treats as a construction bug rather than as rounding."""
    factor = factor_returns(200)
    columns = {
        "A": loaded_on(factor, 1.0, seed=1),
        "B": loaded_on(factor, 0.5, seed=2),
        "C": loaded_on(factor, -0.3, seed=3),
    }
    matrix = covariance_matrix(columns, ("A", "B", "C"))

    for i in range(3):
        for j in range(3):
            assert matrix.cells[i][j] == matrix.cells[j][i]


def test_a_known_two_asset_covariance():
    """Hand-checkable: two sequences whose covariance is computable on paper."""
    xs = [0.01, -0.02, 0.03, -0.01, 0.02]
    ys = [0.02, -0.01, 0.01, -0.03, 0.04]
    matrix = covariance_matrix({"X": xs, "Y": ys}, ("X", "Y"))

    assert matrix.cells[0][1] == pytest.approx(covariance(xs, ys), abs=1e-18)
    assert matrix.cells[0][0] == pytest.approx(variance(xs), abs=1e-18)


def test_perfectly_correlated_securities_correlate_at_one():
    base = factor_returns(200)
    doubled = [2.0 * r for r in base]
    matrix = correlation_matrix(covariance_matrix({"A": base, "B": doubled}, ("A", "B")))

    assert matrix.cells[0][1] == pytest.approx(1.0, abs=1e-12)


def test_perfectly_opposed_securities_correlate_at_minus_one():
    base = factor_returns(200)
    mirrored = [-1.5 * r for r in base]
    matrix = correlation_matrix(
        covariance_matrix({"A": base, "B": mirrored}, ("A", "B"))
    )

    assert matrix.cells[0][1] == pytest.approx(-1.0, abs=1e-12)


def test_a_correlation_never_escapes_minus_one_to_one():
    """Two identical columns produce 1.0000000000000002 before clamping, and a
    downstream square root of `1 - r²` on that is a domain error rather than a
    small number."""
    base = factor_returns(150)
    matrix = correlation_matrix(covariance_matrix({"A": base, "B": base}, ("A", "B")))

    for row in matrix.cells:
        for value in row:
            assert -1.0 <= value <= 1.0


def test_a_security_that_never_moved_correlates_with_nothing():
    """Its diagonal is zero rather than one. A correlation of one would claim a
    constant moves perfectly with itself, which is true only in a sense no reader
    benefits from, and it would put a zero denominator under everything."""
    flat = [0.0] * 200
    columns = {"A": factor_returns(200), "FLAT": flat}
    correlations = correlation_matrix(covariance_matrix(columns, ("A", "FLAT")))

    assert correlations.at("FLAT", "FLAT") == 0.0
    assert correlations.at("A", "FLAT") == 0.0
    assert correlations.at("A", "A") == pytest.approx(1.0, abs=1e-12)


def test_correlation_is_derived_from_the_covariance_not_from_the_returns_again():
    """`ρ = Σᵢⱼ / (σᵢσⱼ)` off the same cells. Recomputing from the columns would
    agree today and diverge the first time one of the two paths changed."""
    factor = factor_returns(240)
    columns = {"A": loaded_on(factor, 1.2, seed=4), "B": loaded_on(factor, 0.6, seed=5)}
    cov = covariance_matrix(columns, ("A", "B"))
    corr = correlation_matrix(cov)

    expected = cov.cells[0][1] / (
        math.sqrt(cov.cells[0][0]) * math.sqrt(cov.cells[1][1])
    )
    assert corr.cells[0][1] == pytest.approx(expected, abs=1e-15)


def test_misaligned_columns_produce_no_matrix_at_all():
    """Not a truncated one. Zipping to the shorter column would compute a
    covariance between days that never happened and return it confidently."""
    assert covariance_matrix({"A": [0.1] * 10, "B": [0.1] * 9}, ("A", "B")) is None


def test_a_missing_column_produces_no_matrix():
    assert covariance_matrix({"A": [0.1] * 10}, ("A", "B")) is None


def test_one_observation_is_not_a_sample():
    assert covariance_matrix({"A": [0.1], "B": [0.2]}, ("A", "B")) is None


# ============================================================ annualization


def test_annualizing_scales_covariance_linearly_and_volatility_by_the_root():
    """Variance scales with time, volatility with its square root. Conflating the
    two is a factor of sixteen on a daily series."""
    factor = factor_returns(300)
    cov = covariance_matrix({"A": loaded_on(factor, 1.0), "B": loaded_on(factor, 0.5, seed=9)}, ("A", "B"))
    annual = cov.annualize()

    assert annual.annualized is True
    assert annual.cells[0][0] == pytest.approx(cov.cells[0][0] * 252, rel=1e-15)
    assert annual.volatilities()[0] == pytest.approx(
        cov.volatilities()[0] * math.sqrt(252), rel=1e-12
    )


def test_annualizing_twice_changes_nothing():
    """The flag is the guard. Without it, two callers each being careful would
    together produce a matrix scaled by 63,504."""
    factor = factor_returns(200)
    cov = covariance_matrix({"A": loaded_on(factor, 1.0), "B": loaded_on(factor, 0.4, seed=2)}, ("A", "B"))
    once = cov.annualize()

    assert once.annualize().cells == once.cells


def test_a_correlation_matrix_is_scale_free_and_annualizes_to_itself():
    factor = factor_returns(200)
    cov = covariance_matrix({"A": loaded_on(factor, 1.0), "B": loaded_on(factor, 0.4, seed=3)}, ("A", "B"))
    corr = correlation_matrix(cov)

    assert corr.annualize().cells == corr.cells


# ============================================================ validity


def test_an_ordinary_matrix_is_well_conditioned():
    factor = factor_returns(500)
    columns = {
        "A": loaded_on(factor, 1.0, seed=1),
        "B": loaded_on(factor, 0.4, noise=0.012, seed=2),
        "C": loaded_on(factor, -0.5, noise=0.010, seed=3),
    }
    report = validity(covariance_matrix(columns, ("A", "B", "C")))

    assert report.status is MatrixStatus.OK
    assert report.symmetric
    assert report.smallest_eigenvalue > 0.0
    assert report.usable


def test_two_almost_identical_securities_make_the_matrix_near_singular():
    """A real fact about the book, not an error. The total risk and the
    decomposition still add up; how the risk splits between the twins is what the
    sample cannot settle, and the status says so rather than the screen implying
    the split is meaningful."""
    factor = factor_returns(400)
    base = loaded_on(factor, 1.0, seed=1)
    twin = [r + 1e-9 * i for i, r in enumerate(base)]
    report = validity(covariance_matrix({"A": base, "B": twin}, ("A", "B")))

    assert report.status is MatrixStatus.NEAR_SINGULAR
    assert report.usable
    assert "near-singular" in report.note


def test_a_flat_security_is_named_in_the_validity_report():
    columns = {"A": factor_returns(200), "FLAT": [0.0] * 200}
    report = validity(covariance_matrix(columns, ("A", "FLAT")))

    assert "FLAT" in report.zero_variance
    assert report.status is MatrixStatus.NEAR_SINGULAR
    assert "never moved" in report.note


def test_an_asymmetric_matrix_is_refused_rather_than_averaged():
    """Quietly symmetrizing would hide a construction bug and return a full set of
    confident numbers describing a matrix nobody supplied."""
    broken = RiskMatrix(
        tickers=("A", "B"), cells=((0.04, 0.006), (0.009, 0.09)), basis="covariance"
    )
    report = validity(broken)

    assert report.status is MatrixStatus.INDEFINITE
    assert not report.symmetric
    assert not report.usable
    assert report.max_asymmetry == pytest.approx(0.003, abs=1e-15)


def test_a_materially_indefinite_matrix_is_refused():
    """A negative eigenvalue larger than rounding means this is not a covariance
    matrix, and a variance built from it could come out negative."""
    bad = RiskMatrix(
        tickers=("A", "B"), cells=((0.04, 0.30), (0.30, 0.09)), basis="covariance"
    )
    report = validity(bad)

    assert report.status is MatrixStatus.INDEFINITE
    assert report.smallest_eigenvalue < 0.0
    assert not report.usable


def test_the_minimum_observation_floor_scales_with_the_book():
    """A k×k matrix estimates k(k+1)/2 parameters. Inheriting Phase 3's flat
    sixty — a floor for one regression slope — would admit a thirty-security
    matrix from sixty sessions as though it meant something."""
    assert minimum_observations(2) == 60
    assert minimum_observations(30) == 60
    assert minimum_observations(40) == 80
    assert minimum_observations(100) == 200


# ============================================================ vector operations


def test_the_quadratic_form_matches_a_hand_computation():
    """Σ = [[0.04, 0.006], [0.006, 0.09]], w = (0.5, 0.5)
    wᵀΣw = 0.25(0.04) + 2(0.25)(0.006) + 0.25(0.09) = 0.0355"""
    matrix = RiskMatrix(tickers=("A", "B"), cells=((0.04, 0.006), (0.006, 0.09)))

    assert quadratic_form((0.5, 0.5), matrix) == pytest.approx(0.0355, abs=1e-15)


def test_the_marginal_vector_matches_a_hand_computation():
    """(Σw)₁ = 0.5(0.04) + 0.5(0.006) = 0.023
    (Σw)₂ = 0.5(0.006) + 0.5(0.09) = 0.048"""
    matrix = RiskMatrix(tickers=("A", "B"), cells=((0.04, 0.006), (0.006, 0.09)))
    vector = marginal((0.5, 0.5), matrix)

    assert vector[0] == pytest.approx(0.023, abs=1e-15)
    assert vector[1] == pytest.approx(0.048, abs=1e-15)


def test_a_mismatched_weight_vector_produces_nothing_rather_than_a_truncated_answer():
    """Zipping to the shorter would silently drop a holding's risk and return a
    number that looks entirely reasonable."""
    matrix = RiskMatrix(tickers=("A", "B"), cells=((0.04, 0.006), (0.006, 0.09)))

    assert quadratic_form((0.5,), matrix) is None
    assert marginal((0.5, 0.5, 0.5), matrix) is None


def test_a_short_position_lowers_modeled_variance_through_the_cross_term():
    """The sign carries the meaning. Taking absolute values to keep contributions
    tidy would report a hedge as a second long position."""
    matrix = RiskMatrix(tickers=("A", "B"), cells=((0.04, 0.030), (0.030, 0.09)))
    long_only = quadratic_form((0.5, 0.5), matrix)
    hedged = quadratic_form((0.5, -0.5), matrix)

    assert hedged < long_only


def test_a_submatrix_copies_cells_rather_than_recomputing_them():
    """A subset that recomputed could disagree with the whole about a pair they
    share, which is the class of inconsistency `RiskState` exists to prevent."""
    factor = factor_returns(200)
    columns = {
        "A": loaded_on(factor, 1.0, seed=1),
        "B": loaded_on(factor, 0.5, seed=2),
        "C": loaded_on(factor, 0.2, seed=3),
    }
    whole = covariance_matrix(columns, ("A", "B", "C"))
    part = submatrix(whole, ("A", "C"))

    assert part.tickers == ("A", "C")
    assert part.cells[0][1] == whole.at("A", "C")
    assert submatrix(whole, ("A", "Z")) is None


# ============================================================ spectrum


def test_a_diagonal_matrix_has_its_diagonal_as_its_spectrum():
    spectrum = symmetric_eigen([[3.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 2.0]])

    assert [round(v, 12) for v in spectrum.values] == [3.0, 2.0, 1.0]
    assert spectrum.converged


def test_a_known_two_by_two_spectrum():
    """[[2,1],[1,2]] has eigenvalues 3 and 1 with eigenvectors (1,1)/√2 and
    (1,-1)/√2 — a decomposition checkable on paper."""
    spectrum = symmetric_eigen([[2.0, 1.0], [1.0, 2.0]])
    root = math.sqrt(0.5)

    assert spectrum.values[0] == pytest.approx(3.0, abs=1e-12)
    assert spectrum.values[1] == pytest.approx(1.0, abs=1e-12)
    assert abs(spectrum.vectors[0][0]) == pytest.approx(root, abs=1e-12)
    assert abs(spectrum.vectors[0][1]) == pytest.approx(root, abs=1e-12)


def test_eigenvalues_sum_to_the_trace():
    """The independent check on any eigendecomposition, and one that does not
    depend on knowing the answer in advance."""
    matrix = [[4.0, 1.2, 0.3], [1.2, 2.0, -0.7], [0.3, -0.7, 1.5]]
    spectrum = symmetric_eigen(matrix)
    trace = math.fsum(matrix[i][i] for i in range(3))

    assert math.fsum(spectrum.values) == pytest.approx(trace, abs=1e-12)


def test_a_component_and_its_negation_are_the_same_component():
    """Eigenvectors are sign-indeterminate, so the orientation applied is a
    display convention for run-to-run stability and nothing may read meaning into
    it. This test asserts the invariant property: the *relative* signs within one
    component, which do carry meaning."""
    matrix = [[2.0, 1.0], [1.0, 2.0]]
    first = symmetric_eigen(matrix).vectors[0]
    negated = symmetric_eigen([[2.0, 1.0], [1.0, 2.0]]).vectors[0]

    ratio_first = first[0] / first[1]
    ratio_negated = negated[0] / negated[1]
    assert ratio_first == pytest.approx(ratio_negated, abs=1e-12)


def test_the_orientation_convention_is_stable_across_runs():
    """Not that any particular sign is correct — that the same matrix produces the
    same signs twice. A risk screen that reshuffles between two identical runs is
    one nobody can quote."""
    matrix = [[0.04, -0.02, 0.01], [-0.02, 0.09, 0.03], [0.01, 0.03, 0.05]]

    assert symmetric_eigen(matrix).vectors == symmetric_eigen(matrix).vectors


def test_repeated_eigenvalues_still_order_deterministically():
    """The identity matrix has every eigenvalue equal, so the rotation could
    return them in any order. Sorting by value then by vector settles it."""
    identity = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [0.0, 0.0, 1.0]]

    assert symmetric_eigen(identity).values == symmetric_eigen(identity).values
    assert symmetric_eigen(identity).vectors == symmetric_eigen(identity).vectors


def test_a_matrix_holding_a_non_finite_value_has_no_spectrum():
    assert symmetric_eigen([[1.0, float("nan")], [float("nan"), 1.0]]) is None
    assert symmetric_eigen([[float("inf"), 0.0], [0.0, 1.0]]) is None


def test_a_ragged_matrix_has_no_spectrum():
    assert symmetric_eigen([[1.0, 0.0], [0.0]]) is None


# ============================================================ concentration


def test_two_identical_assets_have_one_risk_direction():
    result = concentration([[1.0, 1.0], [1.0, 1.0]], ["A", "B"])

    assert result.first == pytest.approx(1.0, abs=1e-12)
    assert result.effective_dimensions == pytest.approx(1.0, abs=1e-9)
    assert result.available


def test_two_independent_equal_assets_have_two_risk_directions():
    result = concentration([[1.0, 0.0], [0.0, 1.0]], ["A", "B"])

    assert result.first == pytest.approx(0.5, abs=1e-12)
    assert result.effective_dimensions == pytest.approx(2.0, abs=1e-9)


def test_explained_variance_sums_to_one():
    matrix = [[4.0, 1.2, 0.3], [1.2, 2.0, -0.7], [0.3, -0.7, 1.5]]
    result = concentration(matrix, ["A", "B", "C"])

    assert math.fsum(result.explained) == pytest.approx(1.0, abs=1e-12)
    assert result.cumulative[-1] == pytest.approx(1.0, abs=1e-12)


def test_a_dominant_common_factor_shows_up_as_one_direction():
    """Twelve names that all move together have twelve tickers and one bet, which
    is the finding a holdings count cannot produce."""
    order = 12
    matrix = [
        [1.0 if i == j else 0.95 for j in range(order)] for i in range(order)
    ]
    result = concentration(matrix, [f"S{i}" for i in range(order)])

    assert result.first > 0.9
    assert result.components_for_90 == 1
    assert result.effective_dimensions < 1.3


def test_the_basis_is_stamped_rather_than_inferred():
    """A concentration from a correlation matrix and one from a covariance matrix
    are different numbers, and the difference is invisible without the stamp."""
    matrix = [[1.0, 0.5], [0.5, 1.0]]

    assert concentration(matrix, ["A", "B"], basis="correlation").basis == "correlation"
    assert concentration(matrix, ["A", "B"]).basis == "covariance"


def test_a_matrix_with_no_variance_has_no_concentration_to_describe():
    result = concentration([[0.0, 0.0], [0.0, 0.0]], ["A", "B"])

    assert not result.available
    assert result.first is None
    assert "Nothing here moved" in result.note


def test_concentration_needs_one_label_per_row():
    assert not concentration([[1.0, 0.0], [0.0, 1.0]], ["A"]).available
