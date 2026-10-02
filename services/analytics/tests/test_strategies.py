"""RC16 Part 2: the estimator, the two new solvers, the rings and the summary.

Pure. Every expected value here is either computed by hand in the test, or is a
closed form the implementation does not share code with. Nothing calls the
production function twice and compares it against itself.
"""

from __future__ import annotations

import math
from datetime import date, timedelta

import pytest

from ramos.analytics.metrics import drawdown_metrics, return_metrics
from ramos.analytics.series import build_portfolio_series, wealth_index
from ramos.optimize import allocation as alloc
from ramos.optimize import comparison as cmp_engine
from ramos.optimize import engine, expected as mu_engine
from ramos.optimize import solver
from ramos.optimize.request import (
    LIMIT_WORD,
    PARAMETER_BAND,
    PARAMETER_SUPPORT,
    REQUIRED_PARAMETERS,
    OptimizationRequest,
    refusals,
    validate,
)
from ramos.optimize.types import (
    PARAM_MAX_VOLATILITY,
    PARAM_MIN_RETURN,
    Constraints,
    ExpectedReturns,
    Objective,
    OptimizationStatus,
    ReturnSource,
)
from ramos.portfolio.types import RebalancePolicy
from ramos.risk.types import RiskConventions, RiskMatrix
from tests.risk_fixtures import sessions, state_from

# A diagonal covariance is the one shape whose minimum-variance portfolio has a
# closed form the solver shares no code with: weights proportional to 1/variance.
DIAG = RiskMatrix(
    tickers=("A", "B", "C"),
    cells=((0.04, 0.0, 0.0), (0.0, 0.09, 0.0), (0.0, 0.0, 0.16)),
    annualized=True,
)
MU = [0.05, 0.08, 0.12]
BOX = solver.Box(lower=(0.0, 0.0, 0.0), upper=(1.0, 1.0, 1.0), total=1.0)


def _vol(weights) -> float:
    return math.sqrt(solver.variance(weights, [list(r) for r in DIAG.cells]))


def _state(columns, weights, *, days=None, tdy: int = 252):
    return state_from(
        columns,
        weights,
        days=days,
        conventions=RiskConventions(trading_days_per_year=tdy),
    )


# ============================================================ expected returns


def test_the_estimator_is_the_arithmetic_mean_of_the_states_own_columns():
    """Computed by hand, not by calling the estimator a second time."""
    columns = {"A": [0.01, -0.02, 0.03, 0.00] * 20, "B": [0.005] * 80}
    state = _state(columns, {"A": 0.5, "B": 0.5})
    estimate = mu_engine.estimate(state)

    by_hand = sum([0.01, -0.02, 0.03, 0.00] * 20) / 80
    assert estimate.periodic["A"] == pytest.approx(by_hand)
    assert estimate.periodic["B"] == pytest.approx(0.005)


def test_the_annualization_factor_comes_from_the_states_own_conventions():
    """Not 252 written down here. A deployment that overrides it moves mu."""
    columns = {"A": [0.001] * 100, "B": [0.002] * 100}
    for periods in (252, 260, 12):
        state = _state(columns, {"A": 0.5, "B": 0.5}, tdy=periods)
        estimate = mu_engine.estimate(state)
        assert estimate.periods_per_year == periods
        assert estimate.annual["A"] == pytest.approx(0.001 * periods)


def test_the_mean_is_annualized_exactly_once():
    columns = {"A": [0.001] * 100, "B": [0.002] * 100}
    state = _state(columns, {"A": 0.5, "B": 0.5}, tdy=252)
    estimate = mu_engine.estimate(state)
    assert estimate.annual["A"] == pytest.approx(estimate.periodic["A"] * 252)
    # and emphatically not twice
    assert estimate.annual["A"] != pytest.approx(estimate.periodic["A"] * 252 * 252)


def test_the_estimator_is_not_a_compound_growth_rate():
    """CAGR belongs in the performance table; mu is linear in the weights."""
    column = [0.05, -0.05] * 50
    state = _state({"A": column, "B": column}, {"A": 0.5, "B": 0.5})
    estimate = mu_engine.estimate(state)

    geometric = (math.prod(1 + r for r in column)) ** (1 / len(column)) - 1
    assert estimate.periodic["A"] == pytest.approx(0.0, abs=1e-15)
    assert geometric < -1e-4  # the two genuinely differ on this series
    assert estimate.periodic["A"] != pytest.approx(geometric)


def test_mu_and_the_covariance_read_the_same_sample():
    columns = {"A": [0.01, -0.02] * 40, "B": [0.005, 0.001] * 40}
    state = _state(columns, {"A": 0.5, "B": 0.5})
    estimate = mu_engine.estimate(state)
    assert estimate.observations == len(state.days)
    assert estimate.window_start == state.days[0]
    assert estimate.window_end == state.days[-1]


def test_the_vector_is_ordered_by_the_states_own_tickers():
    """A vector zipped against the covariance in a different order is silent."""
    columns = {"ZZZ": [0.01] * 80, "AAA": [0.02] * 80, "MMM": [0.03] * 80}
    state = _state(columns, {"AAA": 0.3, "MMM": 0.3, "ZZZ": 0.4})
    estimate = mu_engine.estimate(state)
    assert estimate.tickers == state.tickers
    assert estimate.vector() == [estimate.annual[t] for t in state.tickers]


def test_a_non_finite_column_refuses_the_whole_vector_rather_than_zeroing_it():
    columns = {"A": [0.01] * 80, "B": [0.01] * 79 + [float("nan")]}
    state = _state(columns, {"A": 0.5, "B": 0.5})
    estimate = mu_engine.estimate(state)
    assert estimate.expected is None
    assert estimate.vector() is None
    assert "B" in estimate.refusals[0].tickers
    assert 0.0 not in estimate.annual.values()


def test_a_security_is_never_dropped_from_mu_while_staying_in_sigma():
    columns = {"A": [0.01] * 80, "B": [float("inf")] * 80}
    state = _state(columns, {"A": 0.5, "B": 0.5})
    estimate = mu_engine.estimate(state)
    assert estimate.expected is None  # all or nothing, never a short vector


def test_a_thin_sample_refuses_rather_than_estimating_from_a_handful():
    columns = {"A": [0.01] * 10, "B": [0.02] * 10}
    state = _state(columns, {"A": 0.5, "B": 0.5})
    estimate = mu_engine.estimate(state)
    assert estimate.expected is None
    assert estimate.refusals[0].code == "expected_returns_thin_sample"


def test_the_derived_estimate_says_it_was_derived():
    columns = {"A": [0.001] * 100, "B": [0.002] * 100}
    estimate = mu_engine.estimate(_state(columns, {"A": 0.5, "B": 0.5}))
    assert estimate.expected.source is ReturnSource.HISTORICAL_ARITHMETIC_MEAN
    assert estimate.expected.source is not ReturnSource.USER_SUPPLIED
    assert "not a forecast" in estimate.expected.source.label


def test_the_portfolio_expected_return_is_the_dot_product():
    assert mu_engine.portfolio_expected_return([0.5, 0.5], [0.10, 0.20]) == pytest.approx(
        0.15
    )
    assert mu_engine.portfolio_expected_return([0.5], [0.1, 0.2]) is None


# ============================================================ minimum variance


def test_minimum_variance_matches_the_inverse_variance_closed_form():
    answer = solver.minimum_variance(DIAG, BOX)
    raw = [1 / 0.04, 1 / 0.09, 1 / 0.16]
    total = sum(raw)
    for got, want in zip(answer.weights, [r / total for r in raw]):
        assert got == pytest.approx(want, abs=1e-6)


def test_minimum_variance_needs_neither_expected_returns_nor_a_rate():
    state = _state({"A": [0.01, -0.01] * 40, "B": [0.02, -0.02] * 40}, {"A": 0.5, "B": 0.5})
    proposal = engine.optimize(state, Objective.MIN_VARIANCE)
    assert proposal.status is not OptimizationStatus.MISSING_EXPECTED_RETURNS
    assert Objective.MIN_VARIANCE.needs_expected_returns is False
    assert Objective.MIN_VARIANCE.needs_risk_free is False


# ============================================================ risk parity


def test_risk_parity_equalises_the_contributions_it_is_named_for():
    """The property, not the weights: every holding contributes the same risk."""
    answer = solver.risk_parity(DIAG, BOX, [1 / 3] * 3)
    shares = solver.contributions(answer.weights, DIAG)
    assert all(s == pytest.approx(shares[0], rel=1e-3) for s in shares)


def test_risk_parity_needs_neither_expected_returns_nor_a_rate():
    assert Objective.RISK_PARITY.needs_expected_returns is False
    assert Objective.RISK_PARITY.needs_risk_free is False


# ============================================================ maximum Sharpe


def test_max_sharpe_matches_the_closed_form_when_uncorrelated():
    """For diagonal Sigma the tangency weights are proportional to excess/variance."""
    risk_free = 0.02
    answer = solver.maximum_sharpe(DIAG, BOX, MU, risk_free)
    raw = [(MU[i] - risk_free) / DIAG.cells[i][i] for i in range(3)]
    total = sum(raw)
    for got, want in zip(answer.weights, [r / total for r in raw]):
        assert got == pytest.approx(want, abs=1e-4)


def test_changing_the_rate_changes_the_allocation():
    low = solver.maximum_sharpe(DIAG, BOX, MU, 0.0).weights
    high = solver.maximum_sharpe(DIAG, BOX, MU, 0.045).weights
    assert max(abs(a - b) for a, b in zip(low, high)) > 1e-3


def test_exactly_two_objectives_read_a_risk_free_rate():
    """Sharpe and Sortino, and nothing else.

    **This test was narrower and RC16 Part 4 widened it deliberately.** It read
    "maximum Sharpe is the only objective that reads a rate", which was true
    until Sortino arrived: its numerator is an excess return, so a missing
    curve must refuse it exactly as it refuses Sharpe. Widening the assertion
    is the point of the change, so it is stated as an EQUALITY rather than
    relaxed into a subset -- an objective that starts reading a rate without
    anybody deciding it should still fails here.
    """
    assert {o for o in Objective if o.needs_risk_free} == {
        Objective.MAX_SHARPE,
        Objective.MAX_SORTINO,
    }


def test_only_sortino_reads_the_per_day_rate_series():
    """The rate GATE and the rate INPUT are different questions.

    Maximum Sharpe reads one number -- the mean annual rate -- and Sortino
    reads the curve, day by day, because that is what
    `analytics.metrics.risk_adjusted_metrics` discounts by. An objective that
    quietly started reading the series would be computing a figure the
    Analytics screen does not report.
    """
    assert {o for o in Objective if o.needs_daily_risk_free} == {
        Objective.MAX_SORTINO
    }
    assert Objective.MAX_SHARPE.needs_daily_risk_free is False


# ============================================================ minimum volatility


def test_a_slack_return_target_gives_exactly_the_minimum_variance_answer():
    """Not approximately. The same call, because the constraint does not bind.

    `argmin sqrt(w'Sigma w)` and `argmin w'Sigma w` are the same argument, so a
    label that says volatility and a label that says variance must not produce
    two allocations.
    """
    plain = solver.minimum_variance(DIAG, BOX)
    reachable = solver.expected_of(plain.weights, MU)
    slack = solver.minimum_volatility_at_return(DIAG, BOX, MU, reachable - 0.01)
    assert slack.weights == plain.weights


def test_a_binding_return_target_is_met_and_costs_volatility():
    plain = solver.minimum_variance(DIAG, BOX)
    base = solver.expected_of(plain.weights, MU)
    answer = solver.minimum_volatility_at_return(DIAG, BOX, MU, 0.10)
    assert solver.expected_of(answer.weights, MU) == pytest.approx(0.10, abs=1e-7)
    assert 0.10 > base
    assert _vol(answer.weights) > _vol(plain.weights)


def test_an_unreachable_return_target_refuses_and_names_what_is_reachable():
    ceiling = solver.reachable_return(BOX, MU)
    assert ceiling == pytest.approx(0.12)  # all weight on the best asset
    with pytest.raises(solver.Infeasible, match="12.0000%"):
        solver.minimum_volatility_at_return(DIAG, BOX, MU, 0.15)


def test_a_cap_narrows_what_a_return_target_can_reach():
    """The knapsack ceiling is a function of the box, not of the assets alone."""
    capped = solver.Box(lower=(0.0,) * 3, upper=(0.4,) * 3, total=1.0)
    ceiling = solver.reachable_return(capped, MU)
    assert ceiling == pytest.approx(0.4 * 0.12 + 0.4 * 0.08 + 0.2 * 0.05)


# ============================================================ maximum return


def test_a_slack_volatility_cap_gives_the_whole_knapsack_corner():
    answer = solver.maximum_return_at_volatility(DIAG, BOX, MU, 0.50)
    assert solver.expected_of(answer.weights, MU) == pytest.approx(0.12)
    assert _vol(answer.weights) <= 0.50


def test_a_binding_volatility_cap_is_met_exactly():
    for cap in (0.18, 0.25, 0.30):
        answer = solver.maximum_return_at_volatility(DIAG, BOX, MU, cap)
        assert _vol(answer.weights) == pytest.approx(cap, abs=1e-6)


def test_an_impossible_volatility_cap_refuses_and_names_the_calmest():
    calmest = _vol(solver.minimum_variance(DIAG, BOX).weights)
    assert calmest == pytest.approx(0.153644, abs=1e-5)
    with pytest.raises(solver.Infeasible, match="15.3644%"):
        solver.maximum_return_at_volatility(DIAG, BOX, MU, 0.05)


def test_maximum_return_needs_expected_returns_but_not_a_rate():
    assert Objective.MAX_RETURN.needs_expected_returns is True
    assert Objective.MAX_RETURN.needs_risk_free is False


# ============================================================ engine dispatch


def _mu_state(n: int = 400):
    """Three genuinely independent columns.

    Deterministic but NOT collinear: three sine transforms of one index are
    perfectly dependent, the covariance is singular, and the engine refuses the
    matrix before it ever looks at a parameter -- which makes a test about
    parameters pass or fail for the wrong reason.
    """
    import random

    rng = random.Random(20260929)
    columns = {
        "A": [0.0004 + rng.gauss(0.0, 0.008) for _ in range(n)],
        "B": [0.0006 + rng.gauss(0.0, 0.013) for _ in range(n)],
        "C": [0.0002 + rng.gauss(0.0, 0.005) for _ in range(n)],
    }
    return _state(columns, {"A": 0.4, "B": 0.4, "C": 0.2})


def test_a_missing_required_parameter_refuses_before_any_solve():
    state = _mu_state()
    supplied = mu_engine.estimate(state).expected
    for objective in (Objective.MIN_VOLATILITY, Objective.MAX_RETURN):
        proposal = engine.optimize(state, objective, expected=supplied, parameters={})
        assert not proposal.is_ok
        assert proposal.allocations == ()
        for name in REQUIRED_PARAMETERS[objective]:
            assert LIMIT_WORD[name] in proposal.message


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_a_non_finite_parameter_refuses(bad):
    state = _mu_state()
    supplied = mu_engine.estimate(state).expected
    proposal = engine.optimize(
        state,
        Objective.MAX_RETURN,
        expected=supplied,
        parameters={PARAM_MAX_VOLATILITY: bad},
    )
    assert not proposal.is_ok
    assert "finite" in proposal.message


def test_a_volatility_ceiling_of_zero_refuses():
    state = _mu_state()
    supplied = mu_engine.estimate(state).expected
    proposal = engine.optimize(
        state,
        Objective.MAX_RETURN,
        expected=supplied,
        parameters={PARAM_MAX_VOLATILITY: 0.0},
    )
    assert not proposal.is_ok
    assert "above zero" in proposal.message


def test_the_parameter_moves_the_config_hash():
    """Two runs differing only in the target are not the same computation."""
    state = _mu_state()
    supplied = mu_engine.estimate(state).expected
    a = engine.optimize(
        state, Objective.MAX_RETURN, expected=supplied,
        parameters={PARAM_MAX_VOLATILITY: 0.10},
    )
    b = engine.optimize(
        state, Objective.MAX_RETURN, expected=supplied,
        parameters={PARAM_MAX_VOLATILITY: 0.14},
    )
    assert a.is_ok and b.is_ok
    assert a.config_hash != b.config_hash


def test_the_answer_honours_the_constraint_that_defines_it():
    state = _mu_state()
    supplied = mu_engine.estimate(state).expected
    proposal = engine.optimize(
        state, Objective.MAX_RETURN, expected=supplied,
        parameters={PARAM_MAX_VOLATILITY: 0.12},
    )
    if proposal.is_ok:
        assert proposal.proposed_volatility <= 0.12 + 1e-6


# ============================================================ request validation


def test_a_parameter_no_objective_declares_is_refused_by_name():
    request = OptimizationRequest(
        objective=Objective.MIN_VARIANCE,
        portfolio_id="p",
        parameters={"cvar_confidence": 0.95},
    )
    [issue] = refusals(validate(request))
    assert issue.code == "parameter_unsupported"
    assert "cvar_confidence" in issue.message


def test_the_required_parameter_is_refused_when_absent():
    request = OptimizationRequest(objective=Objective.MAX_RETURN, portfolio_id="p")
    codes = {d.code for d in refusals(validate(request, expected_available=True))}
    assert "parameter_required" in codes


def test_a_parameter_outside_its_band_is_refused_as_a_unit_mistake():
    """8 means eight hundred percent. The screen converts; the domain does not."""
    request = OptimizationRequest(
        objective=Objective.MAX_RETURN,
        portfolio_id="p",
        parameters={PARAM_MAX_VOLATILITY: 12.0},
    )
    [issue] = refusals(validate(request, expected_available=True))
    assert issue.code == "parameter_out_of_band"
    assert "0.08" in issue.message


def test_every_declared_parameter_has_a_band_and_a_word():
    for objective, names in PARAMETER_SUPPORT.items():
        for name in names:
            assert name in LIMIT_WORD, (objective, name)
            low, high = PARAMETER_BAND[name]
            assert low < high


def test_an_objective_that_can_get_mu_elsewhere_is_not_refused_for_want_of_it():
    request = OptimizationRequest(
        objective=Objective.MAX_SHARPE, portfolio_id="p"
    )
    assert any(d.code == "expected_returns_required" for d in refusals(validate(request)))
    assert not any(
        d.code == "expected_returns_required"
        for d in refusals(validate(request, expected_available=True))
    )


# ============================================================ allocation & colour


def _rows(pairs):
    return [(k, k, w) for k, w in pairs]


def test_the_same_security_keeps_its_colour_across_both_rings():
    left, right = alloc.pair(
        _rows([("AAA", 0.50), ("BBB", 0.30), ("CCC", 0.20)]),
        _rows([("CCC", 0.60), ("AAA", 0.25), ("BBB", 0.15)]),
        provided_label="Provided",
        optimized_label="Optimised",
    )
    a = {s.label: s.tone for s in left.slices}
    b = {s.label: s.tone for s in right.slices}
    assert a["AAA"] == b["AAA"]
    assert a["CCC"] == b["CCC"]
    # and the ordering genuinely differs, so this is not vacuous
    assert [s.label for s in left.slices] != [s.label for s in right.slices]


def test_colour_follows_the_entity_and_not_the_rank():
    left, right = alloc.pair(
        _rows([("AAA", 0.90), ("BBB", 0.10)]),
        _rows([("BBB", 0.90), ("AAA", 0.10)]),
        provided_label="P",
        optimized_label="O",
    )
    assert left.slices[0].label == "AAA" and right.slices[0].label == "BBB"
    assert left.slices[0].tone != right.slices[0].tone


def test_no_ticker_is_named_anywhere_in_the_colour_decision():
    import ast
    import inspect

    source = inspect.getsource(alloc)
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert not (
                node.value.isupper() and 2 <= len(node.value) <= 5 and node.value.isalpha()
            ), node.value


def test_a_ninth_holding_folds_rather_than_inventing_a_ninth_hue():
    rows = _rows([(f"S{i}", 0.1) for i in range(10)])
    one, _ = alloc.pair(rows, None, provided_label="P", optimized_label="O")
    named = [s for s in one.slices if not s.is_other and not s.is_cash]
    assert len(named) == alloc.SERIES_SLOTS
    assert any(s.is_other for s in one.slices)


def test_cash_is_its_own_slice_and_is_never_absorbed():
    one, _ = alloc.pair(
        _rows([("AAA", 0.60), ("BBB", 0.28)]),
        None,
        provided_label="P",
        optimized_label="O",
        provided_cash=0.12,
    )
    cash = [s for s in one.slices if s.is_cash]
    assert len(cash) == 1
    assert cash[0].weight == pytest.approx(0.12)
    assert cash[0].label == "Cash"


def test_weights_are_not_renormalised_to_close_the_ring():
    one, _ = alloc.pair(
        _rows([("AAA", 0.50), ("BBB", 0.30)]),
        None,
        provided_label="P",
        optimized_label="O",
    )
    assert sum(s.weight for s in one.slices) == pytest.approx(0.80)
    assert one.denominator == pytest.approx(1.0)
    assert one.shortfall == pytest.approx(0.20)


def test_a_negative_weight_makes_the_ring_undrawable_rather_than_positive():
    one, _ = alloc.pair(
        _rows([("AAA", 0.80), ("BBB", -0.20), ("CCC", 0.40)]),
        None,
        provided_label="P",
        optimized_label="O",
    )
    assert one.drawable is False
    assert ("BBB", -0.20) in one.negative
    assert all(s.weight > 0 for s in one.slices)
    assert not any(s.label == "BBB" for s in one.slices)


def test_a_zero_weight_holding_is_counted_rather_than_drawn():
    one, _ = alloc.pair(
        _rows([("AAA", 1.0), ("BBB", 0.0)]),
        None,
        provided_label="P",
        optimized_label="O",
    )
    assert one.zeroed == 1
    assert [s.label for s in one.slices] == ["AAA"]


def test_an_empty_portfolio_neither_divides_by_zero_nor_draws():
    one, _ = alloc.pair([], None, provided_label="P", optimized_label="O")
    assert one.available is False
    assert one.drawable is False
    assert one.denominator == 1.0


def test_full_precision_survives_into_the_slice():
    one, _ = alloc.pair(
        _rows([("AAA", 1 / 3), ("BBB", 2 / 3)]),
        None,
        provided_label="P",
        optimized_label="O",
    )
    assert one.slices[0].weight == pytest.approx(2 / 3, abs=0)
    assert one.slices[1].weight == pytest.approx(1 / 3, abs=0)


def test_the_ordering_is_deterministic_for_equal_weights():
    rows = _rows([("BBB", 0.25), ("AAA", 0.25), ("CCC", 0.25), ("DDD", 0.25)])
    first, _ = alloc.pair(rows, None, provided_label="P", optimized_label="O")
    second, _ = alloc.pair(
        list(reversed(rows)), None, provided_label="P", optimized_label="O"
    )
    assert [s.label for s in first.slices] == [s.label for s in second.slices]


# ============================================================ performance summary


def _summary_fixture():
    """Three years of daily returns that actually move.

    A constant column has zero variance, so its volatility is zero and every
    ratio built on it is correctly withheld -- which would make the Sharpe rows
    below assert nothing. Seeded, so the numbers are the same on every run.
    """
    import random

    rng = random.Random(4242)
    days = sessions(756)
    columns = {
        "A": [0.0005 + rng.gauss(0.0, 0.009) for _ in range(756)],
        "B": [0.0002 + rng.gauss(0.0, 0.004) for _ in range(756)],
    }
    return _state(columns, {"A": 0.5, "B": 0.5}, days=days)


def test_the_start_balance_is_ten_thousand_for_both_columns():
    state = _summary_fixture()
    result = cmp_engine.compare(
        state=state,
        provided_weights=[0.5, 0.5],
        optimized_weights=[0.8, 0.2],
        objective_label="Test",
        expected_vector=[0.10, 0.04],
        daily_risk_free=[0.02 / 252] * len(state.days),
        mean_annual_risk_free=0.02,
        policy=RebalancePolicy.NONE,
    )
    assert result.provided.start_balance == 10_000.0
    assert result.optimized.start_balance == 10_000.0


def test_the_end_balance_is_the_wealth_path_and_not_derived_from_cagr():
    state = _summary_fixture()
    result = cmp_engine.compare(
        state=state, provided_weights=[1.0, 0.0], optimized_weights=None,
        objective_label="T", expected_vector=None, daily_risk_free=None,
        mean_annual_risk_free=None, policy=RebalancePolicy.NONE,
    )
    series = build_portfolio_series(
        days=list(state.days),
        asset_returns={t: list(state.columns[t]) for t in state.tickers},
        target_weights={"A": 1.0, "B": 0.0},
        policy=RebalancePolicy.NONE,
    )
    by_hand = wealth_index(series.returns, start=10_000.0)[-1]
    assert result.provided.end_balance.value == pytest.approx(by_hand)


def test_the_expected_return_row_is_the_dot_product_of_weights_and_mu():
    state = _summary_fixture()
    result = cmp_engine.compare(
        state=state, provided_weights=[0.5, 0.5], optimized_weights=[0.25, 0.75],
        objective_label="T", expected_vector=[0.10, 0.04],
        daily_risk_free=None, mean_annual_risk_free=None,
        policy=RebalancePolicy.NONE,
    )
    assert result.provided.expected_return.value == pytest.approx(0.07)
    assert result.optimized.expected_return.value == pytest.approx(0.055)


def test_the_standard_deviation_row_is_the_annualized_quadratic_form():
    state = state_from(
        {"A": [0.01, -0.01] * 200, "B": [0.02, -0.02] * 200},
        {"A": 0.5, "B": 0.5},
        conventions=RiskConventions(trading_days_per_year=252),
    )
    result = cmp_engine.compare(
        state=state, provided_weights=[0.5, 0.5], optimized_weights=None,
        objective_label="T", expected_vector=None, daily_risk_free=None,
        mean_annual_risk_free=None, policy=RebalancePolicy.NONE,
    )
    annual = state.covariance.annualize()
    by_hand = math.sqrt(
        solver.variance([0.5, 0.5], [list(r) for r in annual.cells])
    )
    assert result.provided.volatility.value == pytest.approx(by_hand)


def test_the_cagr_and_drawdown_rows_are_the_canonical_ones():
    state = _summary_fixture()
    result = cmp_engine.compare(
        state=state, provided_weights=[1.0, 0.0], optimized_weights=None,
        objective_label="T", expected_vector=None, daily_risk_free=None,
        mean_annual_risk_free=None, policy=RebalancePolicy.NONE,
    )
    series = result.provided.series
    assert result.provided.cagr.value == pytest.approx(
        return_metrics(series, trading_days_per_year=252).annualized.value
    )
    assert result.provided.maximum_drawdown.value == pytest.approx(
        drawdown_metrics(series).max_drawdown.value
    )


def test_a_partial_calendar_year_is_marked_rather_than_dropped():
    days = [date(2024, 6, 3) + timedelta(days=i) for i in range(400)]
    state = _state({"A": [0.0004] * 400, "B": [0.0001] * 400}, {"A": 0.5, "B": 0.5}, days=days)
    result = cmp_engine.compare(
        state=state, provided_weights=[0.5, 0.5], optimized_weights=None,
        objective_label="T", expected_vector=None, daily_risk_free=None,
        mean_annual_risk_free=None, policy=RebalancePolicy.NONE,
    )
    labels = {p.label: p.complete for p in result.provided.years}
    assert labels["2024"] is False  # starts in June
    assert result.provided.best_year.label in labels


def test_an_unavailable_rate_withholds_the_ex_ante_sharpe_rather_than_assuming_zero():
    state = _summary_fixture()
    result = cmp_engine.compare(
        state=state, provided_weights=[0.5, 0.5], optimized_weights=None,
        objective_label="T", expected_vector=[0.10, 0.04],
        daily_risk_free=None, mean_annual_risk_free=None,
        policy=RebalancePolicy.NONE,
    )
    assert result.provided.sharpe_ex_ante.value is None
    assert result.provided.expected_return.value == pytest.approx(0.07)


def test_the_ex_ante_sharpe_is_the_ratio_the_optimiser_maximises():
    state = state_from(
        {"A": [0.01, -0.01] * 200, "B": [0.02, -0.02] * 200},
        {"A": 0.5, "B": 0.5},
        conventions=RiskConventions(trading_days_per_year=252),
    )
    result = cmp_engine.compare(
        state=state, provided_weights=[0.5, 0.5], optimized_weights=None,
        objective_label="T", expected_vector=[0.10, 0.04],
        daily_risk_free=[0.02 / 252] * len(state.days), mean_annual_risk_free=0.02,
        policy=RebalancePolicy.NONE,
    )
    want = (0.07 - 0.02) / result.provided.volatility.value
    assert result.provided.sharpe_ex_ante.value == pytest.approx(want)


def test_ex_ante_and_ex_post_sharpe_are_not_the_same_number():
    state = _summary_fixture()
    result = cmp_engine.compare(
        state=state, provided_weights=[0.5, 0.5], optimized_weights=None,
        objective_label="T", expected_vector=[0.30, 0.30],
        daily_risk_free=[0.02 / 252] * len(state.days), mean_annual_risk_free=0.02,
        policy=RebalancePolicy.NONE,
    )
    assert result.provided.sharpe_ex_ante.value is not None
    assert result.provided.sharpe_ex_post.value is not None
    assert result.provided.sharpe_ex_ante.value != pytest.approx(
        result.provided.sharpe_ex_post.value
    )


def test_both_columns_are_measured_over_identical_dates():
    state = _summary_fixture()
    result = cmp_engine.compare(
        state=state, provided_weights=[0.5, 0.5], optimized_weights=[0.9, 0.1],
        objective_label="T", expected_vector=[0.1, 0.04],
        daily_risk_free=None, mean_annual_risk_free=None,
        policy=RebalancePolicy.NONE,
    )
    assert result.provided.series.days == result.optimized.series.days
    assert result.analysis_start == state.days[0]
    assert result.analysis_end == state.days[-1]


def test_a_refused_optimisation_carries_no_second_column():
    state = _summary_fixture()
    result = cmp_engine.compare(
        state=state, provided_weights=[0.5, 0.5], optimized_weights=None,
        objective_label="T", expected_vector=None, daily_risk_free=None,
        mean_annual_risk_free=None, policy=RebalancePolicy.NONE,
    )
    assert result.optimized is None
    assert len(result.columns) == 1


def test_the_comparison_says_it_is_in_sample():
    state = _summary_fixture()
    result = cmp_engine.compare(
        state=state, provided_weights=[0.5, 0.5], optimized_weights=[0.6, 0.4],
        objective_label="T", expected_vector=None, daily_risk_free=None,
        mean_annual_risk_free=None, policy=RebalancePolicy.NONE, context_hash="h",
    )
    assert "selected with the answers already in hand" in result.note
    assert any(w.code == "in_sample_comparison" for w in result.warnings)
    assert result.context_hash == "h"
    for word in ("forecast", "out-of-sample", "out of sample"):
        assert word not in result.note.lower().replace("not a forecast", "")


# ============================================================ review regressions
#
# Every test below pins a defect found in ECC review of Part 2, after the
# implementation had already passed its own tests.


def test_the_post_solve_tolerance_is_bounded_by_what_zeroing_can_move():
    """It was a constant justified against an unrelated precision.

    `LIMIT_TOLERANCE` read 1e-7 because the frontier bisection converges to
    1e-10. But what the tolerance absorbs is the dust-zeroing after the solve,
    not the bisection: one holding at just under `MINIMUM_WEIGHT` with a 15%
    expected return moves `w'mu` by ~7e-6, seventy times the old value. A book
    with a few such holdings was refused as INFEASIBLE for missing its target by
    a thousandth of a percent.
    """
    one = engine._limit_tolerance(1, [0.15])
    assert one == pytest.approx(engine.MINIMUM_WEIGHT * 0.15)
    assert one > 1e-7, "the old constant was smaller than a single dust weight"

    many = engine._limit_tolerance(40, [0.15, 0.02, 0.20])
    assert many == pytest.approx(40 * engine.MINIMUM_WEIGHT * 0.20)
    assert many > one

    # never below plain floating-point noise, even with no coefficients
    assert engine._limit_tolerance(0, []) == engine.LIMIT_FLOOR


def test_a_rate_is_stamped_only_on_the_objective_that_reads_one():
    """A 0.00% risk-free row on a method that never consulted a rate.

    `MIN_VOLATILITY` and `MAX_RETURN` read mu and not the curve, so with no
    curve stored the substituted 0.0 was published as "Risk-free rate: 0.00%"
    in the table headed "what this proposal assumes". It assumed no such thing.
    """
    state = _mu_state()
    supplied = mu_engine.estimate(state).expected

    sharpe = engine.optimize(
        state, Objective.MAX_SHARPE, expected=supplied, risk_free_rate=0.03
    )
    assert sharpe.risk_free_rate == pytest.approx(0.03)

    for objective, params in (
        (Objective.MIN_VOLATILITY, {PARAM_MIN_RETURN: -0.50}),
        (Objective.MAX_RETURN, {PARAM_MAX_VOLATILITY: 0.90}),
        (Objective.MIN_VARIANCE, {}),
    ):
        proposal = engine.optimize(
            state, objective, expected=supplied, risk_free_rate=0.0, parameters=params
        )
        assert proposal.risk_free_rate is None, objective


def test_a_missing_expected_return_names_the_objective_that_was_asked_for():
    """The refusal used to say "Maximum Sharpe" whatever had been chosen."""
    state = _mu_state()
    for objective in (Objective.MIN_VOLATILITY, Objective.MAX_RETURN):
        proposal = engine.optimize(state, objective, expected=None)
        assert objective.label in proposal.message
        assert "Maximum Sharpe" not in proposal.message


def test_a_locked_holding_this_book_does_not_carry_says_so():
    """`_box` only locks a ticker it finds; a typo locked nothing, silently."""
    state = _mu_state()
    proposal = engine.optimize(
        state, Objective.MIN_VARIANCE, constraints=Constraints(locked=("NOPE",))
    )
    assert proposal.is_ok
    assert any("Locked but not held" in w for w in proposal.warnings)
    assert any("NOPE" in w for w in proposal.warnings)


def test_an_objective_may_be_defined_by_more_than_one_parameter():
    """The map is a tuple so Parts 3-4 need not restructure the engine."""
    for objective in Objective:
        declared = REQUIRED_PARAMETERS.get(objective, ())
        assert isinstance(declared, tuple)
        assert set(declared) == set(PARAMETER_SUPPORT[objective])


def test_the_holdings_table_does_not_inherit_the_rings_eight_slot_cap():
    """The ring folds past eight; a table has no such limit and must not.

    On a fifteen-holding book the previous version collapsed seven holdings into
    one "Other" row under a heading reading "every weight in both portfolios".
    """
    from ramos.api import strategies_ui

    holdings = tuple((f"S{i:02d}", 0.05, 0.05 + i / 1000) for i in range(15))
    html = strategies_ui.weights_table(holdings, label="Test", provided_cash=0.25)
    for ticker, _, _ in holdings:
        assert f">{ticker}<" in html, ticker
    assert "Other" not in html
    assert ">Cash<" in html


def test_a_short_position_is_a_row_even_though_it_cannot_be_an_arc():
    """The ring withholds it; the table is where it becomes readable."""
    from ramos.api import strategies_ui

    html = strategies_ui.weights_table(
        (("AAA", 0.80, 0.90), ("BBB", -0.20, -0.10)),
        label="Test",
    )
    assert ">BBB<" in html
    assert "-20.00%" in html
