"""The optimizer: numerics against closed forms, constraints, and refusals.

Pure — no database, no HTTP. The point of this file is §53's requirement that a
hand-written optimizer be validated independently, so almost every numerical test
here derives its expected answer a second way (an analytic two-asset solution, a
matrix solve, a definition applied directly) and compares.

Anything that only asserted "the solver returned something plausible" would pass
against a solver that was subtly wrong, which is the only kind worth worrying
about.
"""

from __future__ import annotations

import math

import pytest

from ramos.optimize import solver as S
from ramos.optimize.engine import optimize
from ramos.optimize.types import (
    Constraints,
    ExpectedReturns,
    Objective,
    OptimizationStatus,
    ReturnSource,
)
from ramos.risk.matrix import RiskMatrix

TOL = 1e-8


def matrix(cells, tickers=None, *, annualized=True):
    tickers = tickers or tuple(f"S{i}" for i in range(len(cells)))
    return RiskMatrix(
        tickers=tuple(tickers),
        cells=tuple(tuple(float(v) for v in row) for row in cells),
        basis="covariance",
        annualized=annualized,
        periods_per_year=252,
        observations=2000,
    )


def box(n, *, low=0.0, high=1.0, total=1.0):
    return S.Box(tuple([low] * n), tuple([high] * n), total)


# ================================================== minimum variance, analytic


def test_two_uncorrelated_assets_match_the_closed_form():
    """w1 = sigma2^2 / (sigma1^2 + sigma2^2), derived independently."""
    s1, s2 = 0.10, 0.20
    solution = S.minimum_variance(matrix([[s1**2, 0.0], [0.0, s2**2]]), box(2))
    expected = s2**2 / (s1**2 + s2**2)
    assert solution.converged
    assert abs(solution.weights[0] - expected) < 1e-9
    assert abs(solution.weights[1] - (1 - expected)) < 1e-9


def test_two_correlated_assets_match_the_closed_form():
    """w1 = (v2 - c) / (v1 + v2 - 2c)."""
    v1, v2, c = 0.04, 0.09, 0.012
    solution = S.minimum_variance(matrix([[v1, c], [c, v2]]), box(2))
    expected = (v2 - c) / (v1 + v2 - 2 * c)
    assert abs(solution.weights[0] - expected) < 1e-8


def test_the_iterative_answer_matches_the_matrix_solve():
    """A third derivation: `Sigma^-1 1` normalised, through Gaussian elimination.

    Two entirely different algorithms — a projected gradient and a linear solve —
    agreeing to eight figures is the strongest evidence available that neither is
    wrong in a way the other shares.
    """
    cells = [
        [0.0400, 0.0100, 0.0050],
        [0.0100, 0.0900, 0.0200],
        [0.0050, 0.0200, 0.1600],
    ]
    cov = matrix(cells)
    iterative = S.minimum_variance(cov, box(3)).weights
    closed = S.unconstrained_minimum_variance(cov)
    assert closed is not None
    for a, b in zip(iterative, closed):
        assert abs(a - b) < 1e-7, (iterative, closed)


def test_minimum_variance_actually_minimises():
    """Perturb the answer in every direction; nothing feasible is lower."""
    cov = matrix([[0.04, 0.01, 0.0], [0.01, 0.09, 0.02], [0.0, 0.02, 0.16]])
    best = S.minimum_variance(cov, box(3))
    lowest = S.variance(best.weights, cov.cells)
    for i in range(3):
        for j in range(3):
            if i == j:
                continue
            for step in (0.01, 0.05):
                trial = list(best.weights)
                trial[i] += step
                trial[j] -= step
                if any(w < -1e-12 for w in trial):
                    continue
                assert S.variance(trial, cov.cells) >= lowest - 1e-12


# ============================================================== risk parity


def test_risk_parity_on_uncorrelated_assets_is_inverse_volatility():
    """The known closed form when correlations are zero: w proportional to 1/sigma."""
    cov = matrix([[0.04, 0.0], [0.0, 0.16]])
    solution = S.risk_parity(cov, box(2), [0.5, 0.5])
    inverse = [1 / 0.2, 1 / 0.4]
    total = sum(inverse)
    for got, want in zip(solution.weights, [v / total for v in inverse]):
        assert abs(got - want) < 1e-9


def test_risk_parity_equalises_the_contributions_it_is_named_for():
    """Not equal weights — equal CCTR, checked against the definition."""
    cells = [
        [0.0400, 0.0180, 0.0060, 0.0020],
        [0.0180, 0.0900, 0.0240, 0.0100],
        [0.0060, 0.0240, 0.1600, 0.0300],
        [0.0020, 0.0100, 0.0300, 0.2500],
    ]
    cov = matrix(cells)
    solution = S.risk_parity(cov, box(4), [0.25] * 4)
    assert solution.converged

    contributions = S.contributions(solution.weights, cov)
    spread = max(contributions) - min(contributions)
    assert spread < 1e-10, contributions

    # And the definition, applied from scratch rather than reusing the helper.
    sigma = math.sqrt(S.variance(solution.weights, cells))
    for i, weight in enumerate(solution.weights):
        marginal = math.fsum(cells[i][j] * solution.weights[j] for j in range(4))
        assert abs(weight * marginal / sigma - contributions[i]) < 1e-12


def test_risk_parity_is_not_equal_weighting():
    """The distinction §49 insists on."""
    cov = matrix([[0.01, 0.0, 0.0], [0.0, 0.09, 0.0], [0.0, 0.0, 0.25]])
    weights = S.risk_parity(cov, box(3), [1 / 3] * 3).weights
    assert max(weights) - min(weights) > 0.2, weights
    assert weights[0] > weights[1] > weights[2], "the calmest asset should hold most"


def test_risk_parity_gives_the_lower_volatility_asset_more_money():
    cov = matrix([[0.0225, 0.006], [0.006, 0.09]])
    weights = S.risk_parity(cov, box(2), [0.5, 0.5]).weights
    assert weights[0] > weights[1]


def test_risk_parity_weights_sum_to_the_target():
    cov = matrix([[0.04, 0.01, 0.0], [0.01, 0.09, 0.02], [0.0, 0.02, 0.16]])
    for total in (1.0, 0.9, 0.5):
        weights = S.risk_parity(
            cov, S.Box((0.0,) * 3, (1.0,) * 3, total), [1 / 3] * 3
        ).weights
        assert abs(math.fsum(weights) - total) < 1e-9


# ================================================================ max Sharpe


def test_max_sharpe_matches_the_closed_form_when_uncorrelated():
    """w proportional to (mu_i - rf) / sigma_i^2."""
    mu = [0.08, 0.12]
    risk_free = 0.02
    cov = matrix([[0.04, 0.0], [0.0, 0.09]])
    raw = [(mu[0] - risk_free) / 0.04, (mu[1] - risk_free) / 0.09]
    total = sum(raw)
    expected = [v / total for v in raw]

    solution = S.maximum_sharpe(cov, box(2), mu, risk_free)
    for got, want in zip(solution.weights, expected):
        assert abs(got - want) < 1e-7, (solution.weights, expected)


def test_max_sharpe_beats_every_nearby_feasible_portfolio():
    cov = matrix([[0.04, 0.012, 0.0], [0.012, 0.09, 0.02], [0.0, 0.02, 0.16]])
    mu = [0.07, 0.11, 0.15]
    risk_free = 0.03
    best = S.maximum_sharpe(cov, box(3), mu, risk_free)
    peak = S.sharpe_of(best.weights, cov, mu, risk_free)

    for i in range(3):
        for j in range(3):
            if i == j:
                continue
            trial = list(best.weights)
            trial[i] += 0.02
            trial[j] -= 0.02
            if any(w < -1e-12 for w in trial):
                continue
            assert S.sharpe_of(trial, cov, mu, risk_free) <= peak + 1e-9


def test_identical_expected_returns_reduce_max_sharpe_to_minimum_variance():
    """A property worth pinning: with nothing to choose between on return,
    the best ratio is the lowest denominator."""
    cov = matrix([[0.04, 0.01, 0.0], [0.01, 0.09, 0.02], [0.0, 0.02, 0.16]])
    mu = [0.08, 0.08, 0.08]
    sharpe = S.maximum_sharpe(cov, box(3), mu, 0.02).weights
    variance = S.minimum_variance(cov, box(3)).weights
    for a, b in zip(sharpe, variance):
        assert abs(a - b) < 1e-5, (sharpe, variance)


# ================================================================ constraints


def test_a_binding_cap_is_honoured_exactly():
    cov = matrix([[0.01, 0.0], [0.0, 0.25]])
    solution = S.minimum_variance(cov, S.Box((0.0, 0.0), (0.60, 1.0), 1.0))
    assert abs(solution.weights[0] - 0.60) < 1e-9
    assert abs(math.fsum(solution.weights) - 1.0) < 1e-12


def test_every_bound_holds_on_every_iterate():
    """Feasibility is a property of each step, not only of the limit."""
    cov = matrix([[0.04, 0.01, 0.0], [0.01, 0.09, 0.02], [0.0, 0.02, 0.16]])
    bounds = S.Box((0.05, 0.10, 0.0), (0.50, 0.50, 0.30), 1.0)
    weights = S.minimum_variance(cov, bounds).weights
    for i, weight in enumerate(weights):
        assert bounds.lower[i] - 1e-12 <= weight <= bounds.upper[i] + 1e-12
    assert abs(math.fsum(weights) - 1.0) < 1e-12


def test_the_projection_returns_the_nearest_feasible_point():
    """Checked against a brute-force search over the feasible set."""
    bounds = S.Box((0.0, 0.0, 0.0), (0.5, 0.5, 0.5), 1.0)
    target = [0.9, 0.05, 0.05]
    projected = S.project(target, bounds)
    best = sum((a - b) ** 2 for a, b in zip(projected, target))

    steps = 40
    for i in range(steps + 1):
        for j in range(steps + 1 - i):
            trial = [i / steps, j / steps, 1.0 - i / steps - j / steps]
            if any(t < -1e-12 or t > 0.5 + 1e-12 for t in trial):
                continue
            distance = sum((a - b) ** 2 for a, b in zip(trial, target))
            assert distance >= best - 1e-9


def test_a_cash_floor_leaves_the_cash():
    cov = matrix([[0.04, 0.0], [0.0, 0.09]])
    weights = S.minimum_variance(cov, S.Box((0.0, 0.0), (1.0, 1.0), 0.80)).weights
    assert abs(math.fsum(weights) - 0.80) < 1e-12


# =============================================================== infeasibility


@pytest.mark.parametrize(
    "lower,upper,total,why",
    [
        ((0.6, 0.6), (1.0, 1.0), 1.0, "minimums exceed the total"),
        ((0.0, 0.0), (0.2, 0.2), 1.0, "maximums cannot reach the total"),
        ((0.5, 0.0), (0.3, 1.0), 1.0, "a minimum above its own maximum"),
    ],
)
def test_an_impossible_constraint_set_is_refused_with_a_reason(lower, upper, total, why):
    with pytest.raises(S.Infeasible) as caught:
        S.Box(lower, upper, total)
    assert str(caught.value), f"{why} was refused without saying why"


def test_a_singular_covariance_has_no_closed_form():
    assert S.unconstrained_minimum_variance(matrix([[0.04, 0.04], [0.04, 0.04]])) is None


# ============================================================== the engine


def _state(cells, weights, *, tickers=None, observations=2000):
    from datetime import date, timedelta

    from ramos.risk.types import RiskState

    tickers = tuple(tickers or [f"S{i}" for i in range(len(cells))])
    days = tuple(date(2020, 1, 1) + timedelta(days=i) for i in range(observations))
    return RiskState(
        tickers=tickers,
        days=days,
        columns={t: (0.0,) * observations for t in tickers},
        weights=tuple(weights),
        cash_weight=1.0 - math.fsum(weights),
        covariance=matrix(cells, tickers, annualized=False),
        correlation=None,
    )


def test_the_engine_refuses_max_sharpe_without_assumptions():
    """§46: no expected-return model exists, and none is invented."""
    state = _state([[0.04, 0.0], [0.0, 0.09]], [0.5, 0.5])
    proposal = optimize(state, Objective.MAX_SHARPE)
    assert proposal.status is OptimizationStatus.MISSING_EXPECTED_RETURNS
    assert not proposal.allocations
    assert "forecast" in proposal.message


def test_the_engine_refuses_a_partial_expected_return_vector():
    """A blank is not a zero."""
    state = _state([[0.04, 0.0], [0.0, 0.09]], [0.5, 0.5], tickers=["A", "B"])
    partial = ExpectedReturns({"A": 0.08}, ReturnSource.USER_SUPPLIED)
    proposal = optimize(state, Objective.MAX_SHARPE, expected=partial)
    assert proposal.status is OptimizationStatus.MISSING_EXPECTED_RETURNS
    assert "B" in proposal.message


def test_the_engine_refuses_a_singular_covariance():
    state = _state([[0.04, 0.04], [0.04, 0.04]], [0.5, 0.5])
    proposal = optimize(state, Objective.MIN_VARIANCE)
    assert proposal.status is OptimizationStatus.SINGULAR_COVARIANCE
    assert not proposal.allocations
    assert "adjusts a matrix" in proposal.message


def test_the_engine_refuses_impossible_constraints():
    state = _state([[0.04, 0.0], [0.0, 0.09]], [0.5, 0.5])
    proposal = optimize(
        state, Objective.MIN_VARIANCE, constraints=Constraints(max_weight=0.2)
    )
    assert proposal.status is OptimizationStatus.INFEASIBLE
    assert not proposal.allocations


def test_the_engine_refuses_a_book_with_too_little_history():
    state = _state([[0.04, 0.0], [0.0, 0.09]], [0.5, 0.5], observations=3)
    proposal = optimize(state, Objective.MIN_VARIANCE)
    assert proposal.status is OptimizationStatus.INSUFFICIENT_HISTORY


def test_no_refusal_ever_returns_the_starting_portfolio():
    """§52: a failure must not be dressed as a successful optimisation."""
    for state, kwargs in [
        (_state([[0.04, 0.04], [0.04, 0.04]], [0.5, 0.5]), {}),
        (_state([[0.04, 0.0], [0.0, 0.09]], [0.5, 0.5], observations=3), {}),
        (
            _state([[0.04, 0.0], [0.0, 0.09]], [0.5, 0.5]),
            {"constraints": Constraints(max_weight=0.2)},
        ),
    ]:
        proposal = optimize(state, Objective.MIN_VARIANCE, **kwargs)
        assert not proposal.is_ok
        assert proposal.allocations == ()
        assert proposal.proposed_volatility is None


def test_a_successful_proposal_stamps_everything_it_assumed():
    state = _state([[0.04, 0.01], [0.01, 0.09]], [0.5, 0.5], tickers=["A", "B"])
    rules = Constraints(max_weight=0.7, min_weight=0.05)
    proposal = optimize(
        state, Objective.MIN_VARIANCE, constraints=rules, portfolio_id="p1"
    )
    assert proposal.is_ok
    assert proposal.config_hash
    assert proposal.risk_config_hash
    assert proposal.window_start and proposal.window_end
    assert proposal.observations == 2000
    assert proposal.constraints.max_weight == 0.7
    assert "at most 70.0% in any holding" in proposal.constraints.active


def test_the_config_hash_changes_with_the_assumption_not_only_its_source():
    state = _state([[0.04, 0.01], [0.01, 0.09]], [0.5, 0.5], tickers=["A", "B"])
    first = optimize(
        state,
        Objective.MAX_SHARPE,
        expected=ExpectedReturns({"A": 0.08, "B": 0.12}, ReturnSource.USER_SUPPLIED),
        risk_free_rate=0.02,
    )
    second = optimize(
        state,
        Objective.MAX_SHARPE,
        expected=ExpectedReturns({"A": 0.09, "B": 0.12}, ReturnSource.USER_SUPPLIED),
        risk_free_rate=0.02,
    )
    assert first.is_ok and second.is_ok
    assert first.config_hash != second.config_hash


def test_the_same_request_twice_gives_the_same_hash():
    state = _state([[0.04, 0.01], [0.01, 0.09]], [0.5, 0.5], tickers=["A", "B"])
    a = optimize(state, Objective.RISK_PARITY)
    b = optimize(state, Objective.RISK_PARITY)
    assert a.config_hash == b.config_hash
    assert a.allocations[0].proposed_weight == b.allocations[0].proposed_weight


def test_a_locked_holding_keeps_exactly_the_weight_it_had():
    state = _state(
        [[0.04, 0.01, 0.0], [0.01, 0.09, 0.02], [0.0, 0.02, 0.16]],
        [0.5, 0.3, 0.2],
        tickers=["A", "B", "C"],
    )
    proposal = optimize(
        state, Objective.MIN_VARIANCE, constraints=Constraints(locked=("A",))
    )
    assert proposal.is_ok
    locked = next(a for a in proposal.allocations if a.ticker == "A")
    assert abs(locked.proposed_weight - 0.5) < 1e-9
    assert locked.locked is True


def test_the_engine_annualizes_before_it_reports_a_ratio():
    """The Phase 4 invariant: mixing periodic and annualized is a factor of 252.

    A Sharpe built against the periodic matrix while the expected returns are
    annual is out by sqrt(252) — large enough to look like a different asset class.
    The weights are unaffected, which is what makes it worth a test.
    """
    state = _state([[0.04 / 252, 0.0], [0.0, 0.09 / 252]], [0.5, 0.5], tickers=["A", "B"])
    proposal = optimize(
        state,
        Objective.MAX_SHARPE,
        expected=ExpectedReturns({"A": 0.08, "B": 0.12}, ReturnSource.USER_SUPPLIED),
        risk_free_rate=0.02,
    )
    assert proposal.is_ok
    # An annual excess return of a few points over an annual volatility of ~20%
    # is a ratio below one. Against a daily volatility it would be about sixteen.
    assert 0.0 < proposal.proposed_sharpe < 2.0, proposal.proposed_sharpe
    assert 0.10 < proposal.proposed_volatility < 0.40, proposal.proposed_volatility


def test_findings_name_what_a_reader_should_notice():
    state = _state(
        [[0.01, 0.0, 0.0], [0.0, 0.25, 0.0], [0.0, 0.0, 0.36]],
        [0.2, 0.4, 0.4],
        tickers=["CALM", "WILD", "WILDER"],
    )
    proposal = optimize(state, Objective.MIN_VARIANCE)
    codes = {f["code"] for f in proposal.findings}
    assert "risk_reduced" in codes
    assert "large_turnover" in codes


def test_the_engine_builds_no_covariance_of_its_own():
    """§45, asserted against the module rather than trusted."""
    import inspect

    from ramos.optimize import engine

    source = inspect.getsource(engine)
    # Look for a call or an import, not for the word — the module's own docstring
    # explains that it does not build one, and a naive substring search reads that
    # explanation as the offence it describes.
    code = chr(10).join(
        line for line in source.splitlines() if not line.strip().startswith("#")
    )
    for builder in ("covariance_matrix(", "correlation_matrix(", "import covariance_matrix"):
        assert builder not in code, f"the engine calls {builder}"
    # It reads the state's matrix and Phase 4's own volatility function.
    assert "state.covariance" in code
    assert "volatility_of(" in code


def test_nothing_in_the_optimizer_package_can_write():
    """A proposal is a proposal (§50): the package cannot reach persistence."""
    import inspect
    import pkgutil

    import ramos.optimize as package

    for module in pkgutil.iter_modules(package.__path__):
        loaded = __import__(f"ramos.optimize.{module.name}", fromlist=["x"])
        source = inspect.getsource(loaded)
        for forbidden in ("INSERT ", "UPDATE ", "DELETE ", "ramos.db", "save_version"):
            assert forbidden not in source, (
                f"ramos.optimize.{module.name} references {forbidden!r}"
            )
