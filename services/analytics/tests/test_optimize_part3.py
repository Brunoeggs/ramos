"""RC16 Part 3: CVaR, benchmark-relative, growth-optimal, and the frontier.

Four optimization families and one analysis, all over the ONE canonical
`OptimizationAnalysisContext` Part 1 built. Nothing here loads a price, aligns a
calendar, builds a covariance or resolves a benchmark: every one of those is
already decided before an objective is chosen, which is the whole reason the
context exists.

The conventions these tests pin, each inherited rather than invented:

- **CVaR** is `analytics.metrics.historical_cvar` -- the mean of the k worst
  daily returns, **positive for a loss**, **periodic and never annualized**.
  One definition serves the metric on the Risk screen and the objective here.
- **Tracking error** is `comparison.relative` -- the annualized standard
  deviation of `active_returns(subject, benchmark)`, **annualized exactly
  once**, with the period count read off `state.conventions`.
- **Growth** is the mean of `log(1 + r_p)` over the window. It is deliberately
  NOT called Kelly: under `Sum(w) = 1 - cash_floor` the cash position is forced
  rather than chosen, and that is not Kelly's portfolio.
- **The frontier** explains the optimizer it sits beside. It consumes the same
  box, the same annualized covariance and the same expected returns, or it is
  a different picture with the same axes.
"""

from __future__ import annotations

import math

import pytest

from ramos.optimize import solver
from ramos.optimize.engine import optimize
from ramos.optimize.types import (
    Constraints,
    ExpectedReturns,
    Objective,
    OptimizationStatus,
    ReturnSource,
)
from ramos.risk.types import RiskConventions
from tests.risk_fixtures import state_from


def _state(columns, weights, *, days=None, tdy: int = 252):
    return state_from(
        columns, weights, days=days,
        conventions=RiskConventions(trading_days_per_year=tdy),
    )


def _cycle(pattern, n):
    return [pattern[i % len(pattern)] for i in range(n)]


#: Two uncorrelated-ish assets with genuinely different left tails. B is the
#: calmer one, so a CVaR optimiser must tilt towards it -- and a sign error
#: tilts the other way, which is the point.
def _tail_columns(n: int = 400):
    wild = _cycle([0.02, -0.01, 0.015, -0.09, 0.01, 0.02, -0.005, 0.03], n)
    calm = _cycle([0.004, -0.003, 0.005, -0.004, 0.003, 0.002, -0.002, 0.004], n)
    return {"WILD": wild, "CALM": calm}


# ======================================================= CVAR_RED


def test_cvar_is_a_supported_objective():
    assert hasattr(Objective, "MIN_CVAR")


def test_cvar_prefers_the_asset_with_the_shallower_tail():
    cols = _tail_columns()
    state = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    p = optimize(
        state, Objective.MIN_CVAR, parameters={"cvar_confidence": 0.95}
    )
    assert p.status is OptimizationStatus.OK, p.message
    by = {a.ticker: a.proposed_weight for a in p.allocations}
    assert by["CALM"] > by["WILD"], by


def test_the_objective_value_is_the_canonical_metric_on_the_same_weights():
    """ONE DEFINITION. The number the solver minimised must be the number
    `analytics.metrics` reports for that portfolio, to float precision."""
    from ramos.analytics.metrics import historical_cvar

    cols = _tail_columns()
    state = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    p = optimize(state, Objective.MIN_CVAR, parameters={"cvar_confidence": 0.95})
    assert p.status is OptimizationStatus.OK
    by = {a.ticker: a.proposed_weight for a in p.allocations}
    blended = [
        by["WILD"] * w + by["CALM"] * c
        for w, c in zip(cols["WILD"], cols["CALM"])
    ]
    assert p.objective_reading is not None
    assert p.objective_reading.proposed == pytest.approx(
        historical_cvar(blended, 0.95), abs=1e-12
    )


def test_cvar_refuses_a_tail_of_too_few_observations():
    """A tail of one day is one day, not a distribution.

    DISTINCT returns, deliberately. A repeating pattern repeats its minimum,
    and `cvar_tail` compares with `<=` so a tie WIDENS the tail rather than
    splitting it -- which is correct, and which means a cyclic fixture can
    never reach the floor this test is about.
    """
    n = 120
    # Distinct AND uncorrelated. A monotone ramp in both columns is perfectly
    # correlated, which the engine refuses as singular long before CVaR runs --
    # so this uses two different deterministic recurrences.
    cols = {
        "WILD": [math.sin(i * 1.7) * 0.05 + i * 1e-6 for i in range(n)],
        "CALM": [math.cos(i * 0.9) * 0.01 + i * 1e-7 for i in range(n)],
    }
    state = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    p = optimize(state, Objective.MIN_CVAR, parameters={"cvar_confidence": 0.99})
    assert p.status is OptimizationStatus.INSUFFICIENT_HISTORY
    assert not p.allocations
    assert "tail" in p.message


def test_cvar_refuses_too_little_history_outright():
    cols = _tail_columns(40)
    state = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    p = optimize(state, Objective.MIN_CVAR, parameters={"cvar_confidence": 0.95})
    assert p.status is OptimizationStatus.INSUFFICIENT_HISTORY


def test_cvar_is_reported_as_a_periodic_figure_not_an_annual_one():
    cols = _tail_columns()
    state = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    p = optimize(state, Objective.MIN_CVAR, parameters={"cvar_confidence": 0.95})
    assert p.objective_reading.basis == "daily"
    # A daily CVaR on this data is a small positive fraction. Annualizing it
    # by sqrt(252) or by 252 would put it far above 1.
    assert 0.0 < p.objective_reading.proposed < 0.5


def test_the_confidence_level_is_refused_outside_its_band_at_the_engine():
    """The engine is reachable without a request, so it re-checks the band.
    `95` is what somebody types when the field says percent."""
    cols = _tail_columns()
    state = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    p = optimize(state, Objective.MIN_CVAR, parameters={"cvar_confidence": 95.0})
    assert p.status is not OptimizationStatus.OK
    assert not p.allocations


# ======================================================= TRACKING_ERROR_RED


def test_tracking_error_is_a_supported_objective():
    assert hasattr(Objective, "MIN_TRACKING_ERROR")


def test_tracking_error_recovers_the_benchmark_it_is_built_from():
    """A benchmark that IS a portfolio of the universe must be reachable, and
    the tracking error of that portfolio is zero."""
    cols = _tail_columns()
    state = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    bench = [0.25 * w + 0.75 * c for w, c in zip(cols["WILD"], cols["CALM"])]
    p = optimize(state, Objective.MIN_TRACKING_ERROR, benchmark=bench)
    assert p.status is OptimizationStatus.OK, p.message
    by = {a.ticker: a.proposed_weight for a in p.allocations}
    assert by["WILD"] == pytest.approx(0.25, abs=1e-3)
    assert p.objective_reading.proposed == pytest.approx(0.0, abs=1e-6)


def test_a_missing_benchmark_is_a_refusal_and_never_zero_tracking_error():
    cols = _tail_columns()
    state = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    p = optimize(state, Objective.MIN_TRACKING_ERROR, benchmark=None)
    assert p.status is OptimizationStatus.BENCHMARK_UNAVAILABLE
    assert not p.allocations
    assert p.objective_reading is None


def test_a_misaligned_benchmark_is_refused_rather_than_truncated():
    cols = _tail_columns()
    state = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    short = [0.001] * 10
    p = optimize(state, Objective.MIN_TRACKING_ERROR, benchmark=short)
    assert p.status is OptimizationStatus.BENCHMARK_UNAVAILABLE
    assert not p.allocations


def test_tracking_error_is_annualized_exactly_once():
    """Pinned against the conventions rather than against 252 written here."""
    cols = _tail_columns()
    bench = [0.25 * w + 0.75 * c for w, c in zip(cols["WILD"], cols["CALM"])]
    readings = {}
    for periods in (252, 1008):
        state = _state(cols, {"WILD": 1.0, "CALM": 0.0}, tdy=periods)
        p = optimize(state, Objective.MIN_TRACKING_ERROR, benchmark=bench,
                     constraints=Constraints(locked=frozenset({"WILD", "CALM"})))
        readings[periods] = p.objective_reading.proposed
    # Four times the periods is exactly twice the annualized deviation.
    assert readings[1008] == pytest.approx(2.0 * readings[252], rel=1e-9)


def test_tracking_error_matches_the_benchmarks_screen_definition():
    """ONE DEFINITION, shared with `comparison.relative`."""
    from ramos.analytics.stats import annualize_volatility, stdev
    from ramos.comparison.relative import active_returns

    cols = _tail_columns()
    bench = [0.25 * w + 0.75 * c for w, c in zip(cols["WILD"], cols["CALM"])]
    state = _state(cols, {"WILD": 1.0, "CALM": 0.0})
    p = optimize(state, Objective.MIN_TRACKING_ERROR, benchmark=bench,
                 constraints=Constraints(locked=frozenset({"WILD", "CALM"})))
    active = active_returns(cols["WILD"], bench)
    assert p.objective_reading.proposed == pytest.approx(
        annualize_volatility(stdev(active), 252), rel=1e-9
    )


# ======================================================= KELLY_RED


def test_growth_is_a_supported_objective_and_is_not_called_kelly():
    assert hasattr(Objective, "MAX_GROWTH")
    assert "kelly" not in Objective.MAX_GROWTH.label.lower()


def test_growth_finds_the_analytic_optimum():
    """Two assets, one risky and one flat, with a closed-form answer.

    A pays +20% on 11 sessions in 20 and -20% on the other 9; B pays zero. For
    a +/-b bet at probability p the growth-optimal stake is
    `f* = (p - (1-p)) / b`, which at p=0.55 and b=0.20 is 0.5.

    Asserted at the SOLVER, not through the engine: a perfectly flat asset
    gives a singular covariance, and the engine refuses that before any
    objective is reached -- rightly, and for a reason older than Part 3. The
    engine path is covered by the tests either side of this one.
    """
    n = 400
    a = _cycle([0.20] * 11 + [-0.20] * 9, n)
    box = solver.Box((0.0, 0.0), (1.0, 1.0), 1.0)
    answer = solver.maximum_growth([tuple(a), (0.0,) * n], box)
    assert answer.converged
    assert answer.weights[0] == pytest.approx(0.5, abs=0.01), answer.weights


def test_growth_refuses_a_book_that_may_short():
    """Growth is leverage-seeking. With a negative lower bound the box does not
    bound gross exposure at all, so this must refuse rather than lever."""
    cols = _tail_columns()
    state = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    p = optimize(
        state, Objective.MAX_GROWTH,
        constraints=Constraints(long_only=False, max_weight=1.0),
    )
    assert p.status is OptimizationStatus.UNSUPPORTED_PORTFOLIO
    assert not p.allocations


def test_growth_refuses_a_total_loss_day_rather_than_clamping_it():
    """log(1 + r) at r <= -1 is undefined. A clamp would invent a finite
    growth rate for a portfolio that was wiped out."""
    n = 400
    ruin = _cycle([0.01, -1.0, 0.01, 0.02, 0.01, 0.0, 0.01, 0.0], n)
    cols = {"RUIN": ruin, "CALM": _tail_columns(n)["CALM"]}
    state = _state(cols, {"RUIN": 0.5, "CALM": 0.5})
    p = optimize(state, Objective.MAX_GROWTH)
    assert p.status is not OptimizationStatus.OK
    assert "RUIN" in p.message


def test_growth_needs_no_expected_returns_and_invents_none():
    cols = _tail_columns()
    state = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    p = optimize(state, Objective.MAX_GROWTH)
    assert p.status is OptimizationStatus.OK
    # No mu was supplied and none was invented, so neither side carries one.
    assert p.proposed_expected_return is None
    assert p.current_expected_return is None
    assert p.return_source is None
    assert p.risk_free_rate is None


def test_a_fractional_kelly_parameter_is_refused_by_name():
    from ramos.optimize.request import OptimizationRequest, validate

    request = OptimizationRequest(
        portfolio_id="p", objective=Objective.MAX_GROWTH,
        parameters={"kelly_fraction": 0.5},
    )
    issues = validate(request)
    assert any("kelly_fraction" in i.message for i in issues), issues


# ======================================================= FRONTIER_RED


def test_the_frontier_is_built_from_the_engines_own_preparation():
    from ramos.optimize import frontier as frontier_mod

    cols = _tail_columns()
    state = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    mu = ExpectedReturns({"WILD": 0.09, "CALM": 0.03}, ReturnSource.USER_SUPPLIED)
    curve = frontier_mod.build(state, Constraints(), mu, points=9)
    assert curve.status is OptimizationStatus.OK, curve.message
    assert len(curve.points) >= 2


def test_every_frontier_point_satisfies_the_same_constraints():
    cols = _tail_columns()
    state = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    mu = ExpectedReturns({"WILD": 0.09, "CALM": 0.03}, ReturnSource.USER_SUPPLIED)
    rules = Constraints(max_weight=0.7)
    from ramos.optimize import frontier as frontier_mod

    curve = frontier_mod.build(state, rules, mu, points=9)
    good = [p for p in curve.points if p.ok]
    assert good, "nothing solved, so this proves nothing"
    for point in good:
        assert math.fsum(point.weights) == pytest.approx(1.0, abs=1e-6)
        assert all(-1e-9 <= w <= 0.7 + 1e-6 for w in point.weights), point.weights


def test_a_point_that_breaks_a_post_solve_check_is_not_called_efficient():
    """A LEVERAGE CEILING IS NOT A BOX CONSTRAINT.

    It bounds the sum of magnitudes, which the sweep cannot honour, so the
    engine checks it after solving. The frontier must do the same or the
    screen's claim that every point respects the proposal's constraints is
    false for exactly the books that set one.
    """
    from ramos.optimize import frontier as frontier_mod

    cols = _tail_columns()
    state = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    mu = ExpectedReturns({"WILD": 0.09, "CALM": 0.03}, ReturnSource.USER_SUPPLIED)
    curve = frontier_mod.build(
        state, Constraints(leverage_cap=0.5), mu, points=9
    )
    # A long-only book carries gross exposure of exactly one, so a ceiling
    # below that is refused by the engine's own minimum-variance run and the
    # frontier adopts the refusal whole. Asserting over the point list here
    # would have been vacuous, because there is no point list.
    assert not curve.ok
    assert not curve.points
    assert "leverage" in curve.message.lower() or "gross" in curve.message.lower()


def test_the_frontier_is_monotone_in_both_axes():
    from ramos.optimize import frontier as frontier_mod

    cols = _tail_columns()
    state = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    mu = ExpectedReturns({"WILD": 0.09, "CALM": 0.03}, ReturnSource.USER_SUPPLIED)
    curve = frontier_mod.build(state, Constraints(), mu, points=11)
    good = [p for p in curve.points if p.ok]
    rets = [p.expected_return for p in good]
    vols = [p.volatility for p in good]
    assert rets == sorted(rets)
    assert vols == sorted(vols), vols


def test_a_frontier_without_expected_returns_refuses():
    from ramos.optimize import frontier as frontier_mod

    cols = _tail_columns()
    state = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    curve = frontier_mod.build(state, Constraints(), None, points=9)
    assert curve.status is OptimizationStatus.MISSING_EXPECTED_RETURNS
    assert not curve.points


def test_a_frontier_on_a_singular_covariance_refuses_like_the_optimizer():
    from ramos.optimize import frontier as frontier_mod

    n = 400
    same = _cycle([0.01, -0.02, 0.03, 0.00], n)
    cols = {"A": same, "B": list(same)}
    state = _state(cols, {"A": 0.5, "B": 0.5})
    mu = ExpectedReturns({"A": 0.09, "B": 0.03}, ReturnSource.USER_SUPPLIED)
    curve = frontier_mod.build(state, Constraints(), mu, points=9)
    assert curve.status is OptimizationStatus.SINGULAR_COVARIANCE
    assert not curve.points


def test_the_frontier_uses_the_annualized_covariance():
    """The y axis is annual expected return, so the x axis must be annual
    volatility. A periodic matrix here is the sqrt(252) defect again."""
    from ramos.optimize import frontier as frontier_mod

    cols = _tail_columns()
    state = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    mu = ExpectedReturns({"WILD": 0.09, "CALM": 0.03}, ReturnSource.USER_SUPPLIED)
    curve = frontier_mod.build(state, Constraints(), mu, points=9)
    periodic = solver.variance(
        list(curve.points[0].weights),
        [list(r) for r in state.covariance.cells],
    )
    assert curve.points[0].volatility == pytest.approx(
        math.sqrt(periodic * 252), rel=1e-6
    )


def test_a_frontier_with_a_failed_point_refuses_as_a_whole():
    """**SUPERSEDED BY RC16 PART 6, AND THE OLD RULE IS WORTH RECORDING.**

    This test used to assert the opposite: that a frontier came back `ok`
    with the failed targets listed among the good ones, each carrying its
    reason. That was the honest answer while a curve was allowed to be
    partial -- the alternative then was dropping the point and letting the
    line close over a portfolio that does not exist.

    Part 6 closed it one level up instead. A frontier is now all of its
    points or an explicit refusal, because a reader cannot tell which part of
    a gapped curve is missing, and the Transition Map is worse again: a
    missing column is a portfolio that does not exist and the composition
    either side of it is not continuous across it.

    What the failure still has to be is INDUCED. The first version of this
    test asserted only that nine entries came back carrying a status, which
    is true of nine successes, so it passed without exercising its own name. A
    turnover limit no frontier point can meet forces real failures; what is
    asserted about them is what changed.
    """
    from ramos.optimize import frontier as frontier_mod

    cols = _tail_columns()
    # THE BOOK STARTS AT ITS OWN CALM END. The engine checks turnover against
    # `state.weights`, so a book starting half in the volatile asset turns
    # over 50% just to reach minimum variance -- which refuses the floor run
    # and refuses the whole frontier with it. Correct, and a different
    # behaviour from the per-point one under test. Starting near the calm end
    # lets the floor pass and leaves the high-return end out of reach.
    state = _state(cols, {"WILD": 0.05, "CALM": 0.95})
    mu = ExpectedReturns({"WILD": 0.09, "CALM": 0.03}, ReturnSource.USER_SUPPLIED)
    rules = Constraints(turnover_limit=0.25)
    curve = frontier_mod.build(
        state, rules, mu, points=9, provided_weights=[0.05, 0.95]
    )
    assert not curve.ok, "a frontier with an unmeetable limit must refuse"
    assert curve.points == (), "a refused frontier publishes no points to draw"
    # The reason names the limit that was breached, not "could not be solved":
    # these points WERE solved and then failed a check a box cannot carry.
    assert "turnover" in curve.message, curve.message
    assert "breach" in curve.message, curve.message


# ======================================================= REQUEST_VALIDATION_RED


def test_every_objective_declares_what_it_does_with_every_constraint():
    from ramos.optimize.request import CONSTRAINT_NAMES, CONSTRAINT_SUPPORT

    for objective in Objective:
        assert objective in CONSTRAINT_SUPPORT, objective
        for name in CONSTRAINT_NAMES:
            assert name in CONSTRAINT_SUPPORT[objective], (objective, name)


def test_every_required_parameter_has_a_band_a_word_and_support():
    from ramos.optimize.request import (
        LIMIT_WORD,
        PARAMETER_BAND,
        PARAMETER_SUPPORT,
        REQUIRED_PARAMETERS,
    )

    for objective, required in REQUIRED_PARAMETERS.items():
        for name in required:
            assert name in LIMIT_WORD, (objective, name)
            assert name in PARAMETER_BAND, (objective, name)
            assert name in PARAMETER_SUPPORT[objective], (objective, name)


def test_every_objective_and_status_has_a_label():
    for objective in Objective:
        assert objective.label
        assert objective.menu
    for status in OptimizationStatus:
        assert status.label


def test_an_unsupported_parameter_is_refused_at_the_engine_too():
    """`validate` is not the only door: the engine is reachable without a
    request, and silently dropping a parameter there is the failure the
    support matrix exists to prevent."""
    cols = _tail_columns()
    state = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    p = optimize(
        state, Objective.MIN_VARIANCE,
        parameters={"cvar_confidence": 0.95},
    )
    assert p.status is not OptimizationStatus.OK
    assert "cvar_confidence" in p.message


# ======================================================= FAIL_CLOSED_RED


def test_a_short_return_column_is_refused_by_name_not_read_as_zero():
    """Covariance-only objectives never read the columns, so this is invisible
    to them. CVaR, tracking error and growth all do."""
    cols = _tail_columns()
    state = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    broken = dict(state.columns)
    broken["CALM"] = broken["CALM"][:10]
    state = state.__class__(
        tickers=state.tickers, days=state.days, columns=broken,
        weights=state.weights, cash_weight=state.cash_weight,
        covariance=state.covariance, correlation=state.correlation,
        conventions=state.conventions,
    )
    p = optimize(state, Objective.MIN_CVAR, parameters={"cvar_confidence": 0.95})
    assert p.status is not OptimizationStatus.OK
    assert "CALM" in p.message


def test_no_refusal_path_ever_carries_allocations():
    """REQUIRES the refusal, rather than tolerating a success.

    The first version asserted inside `if not p.is_ok`, so it passed on a run
    that succeeded -- which is every run on a longer window, and is how a
    guard comes to be green without ever having been tried.
    """
    cols = _tail_columns(40)
    state = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    for objective in (Objective.MIN_CVAR, Objective.MAX_GROWTH):
        p = optimize(
            state, objective, parameters={"cvar_confidence": 0.95}
            if objective is Objective.MIN_CVAR else None,
        )
        assert not p.is_ok, f"{objective} should refuse 40 observations"
        assert not p.allocations, objective
        assert p.message
        assert p.objective_reading is None


# ======================================================= CONTEXT_IDENTITY_RED


def test_the_frontier_stamps_the_risk_model_it_actually_swept():
    """IDENTITY DERIVED, NOT ECHOED.

    The first version of this test asserted that `StrategyRun` had a
    `frontier` field, which is true of a field that is never populated. And
    the first version of the production check compared the frontier's
    `context_hash` against the very value it had just been handed, which
    cannot fail. What a curve must carry is the stamp of the risk model and
    window it CONSUMED, so that handing it a different state is detectable.
    """
    from ramos.optimize import frontier as frontier_mod
    from ramos.pipeline.optimize import StrategyRun

    assert "frontier" in StrategyRun.__dataclass_fields__

    cols = _tail_columns()
    mu = ExpectedReturns({"WILD": 0.09, "CALM": 0.03}, ReturnSource.USER_SUPPLIED)
    one = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    # A different window is a different analysis, and must stamp differently.
    other = _state({k: v[:300] for k, v in cols.items()}, {"WILD": 0.5, "CALM": 0.5})

    first = frontier_mod.build(one, Constraints(), mu, points=5)
    second = frontier_mod.build(other, Constraints(), mu, points=5)
    assert first.risk_config_hash
    assert first.window_start and first.window_end
    assert (first.window_start, first.window_end) != (
        second.window_start,
        second.window_end,
    )
    # And a REFUSAL carries it too: without that, an ordinary refusal reads as
    # a curve from another analysis and crashes the page it refused on.
    refused = frontier_mod.build(one, Constraints(), None, points=5)
    assert not refused.ok
    assert refused.risk_config_hash == first.risk_config_hash
    assert refused.window_start == first.window_start


# ======================================================= PROPOSAL_NOT_ADOPTED_RED


def test_running_a_part_three_objective_proposes_and_never_adopts():
    """A proposal is a proposal. `ramos.optimize` contains no INSERT and
    imports no db module; this pins it for the new objectives too."""
    import inspect

    from ramos.optimize import frontier as frontier_mod

    source = inspect.getsource(frontier_mod)
    assert "INSERT" not in source.upper()
    assert "from ramos.db" not in source


# ============================ the gaps the mutation pass found


def test_a_partial_expected_return_vector_refuses_the_frontier():
    """A BLANK IS NOT A ZERO, on the frontier too.

    The `expected is None` guard above catches the common case and hides this
    one: a vector that EXISTS but is missing an asset. A mutation that
    substituted zeros for the missing entries survived the whole suite,
    because nothing reached this branch.
    """
    from ramos.optimize import frontier as frontier_mod

    cols = _tail_columns()
    state = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    partial = ExpectedReturns({"WILD": 0.09}, ReturnSource.USER_SUPPLIED)
    curve = frontier_mod.build(state, Constraints(), partial, points=9)
    assert curve.status is OptimizationStatus.MISSING_EXPECTED_RETURNS
    assert not curve.points
    assert "CALM" in curve.message


def test_an_unmeasurable_volatility_is_absent_and_never_zero():
    """`max(0.0, nan)` is `0.0`, which would plot at the origin -- the best
    place on the chart. Tested directly, because `validity` refuses a
    non-finite covariance before `build` can reach this."""
    from ramos.optimize import frontier as frontier_mod

    nan = float("nan")
    assert frontier_mod.volatility_of([0.5, 0.5], [[0.04, 0.0], [0.0, nan]]) is None
    ok = frontier_mod.volatility_of([1.0, 0.0], [[0.04, 0.0], [0.0, 0.09]])
    assert ok == pytest.approx(0.2)


@pytest.mark.parametrize(
    "objective,parameters",
    [
        (Objective.MIN_CVAR, {"cvar_confidence": 0.95}),
        (Objective.MIN_TRACKING_ERROR, None),
        (Objective.MAX_GROWTH, None),
    ],
)
def test_an_unsettled_solve_is_refused_and_never_reported_ok(
    monkeypatch, objective, parameters
):
    """THE NEW OBJECTIVES REFUSE RATHER THAN WARN.

    Forced, because no ordinary input makes these solvers run out of steps --
    which is why a mutation removing the check survived. The three Part 2
    objectives deliberately still warn; that is their shipped behaviour and
    changing it is not Part 3's to do.
    """
    from ramos.optimize import engine as engine_mod
    from ramos.optimize import solver as solver_mod

    cols = _tail_columns()
    state = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    bench = [0.25 * w + 0.75 * c for w, c in zip(cols["WILD"], cols["CALM"])]

    def unsettled(*args, **kwargs):
        return solver_mod.Solution((0.5, 0.5), 5000, False, 0.01)

    monkeypatch.setattr(
        solver_mod, "minimum_cvar", lambda *a, **k: (unsettled(), 50)
    )
    monkeypatch.setattr(solver_mod, "minimum_tracking_error", unsettled)
    monkeypatch.setattr(solver_mod, "maximum_growth", unsettled)

    p = engine_mod.optimize(
        state, objective, parameters=parameters, benchmark=bench
    )
    assert p.status is OptimizationStatus.SOLVER_FAILED, objective
    assert not p.allocations
    assert "settle" in p.message


def test_an_unsettled_frontier_point_is_not_drawn_as_efficient(monkeypatch):
    """A point the solver did not settle at satisfies the constraints but is
    not the best portfolio at its target, which is the entire claim a frontier
    makes about the points on it."""
    from ramos.optimize import frontier as frontier_mod
    from ramos.optimize import solver as solver_mod

    cols = _tail_columns()
    state = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    mu = ExpectedReturns({"WILD": 0.09, "CALM": 0.03}, ReturnSource.USER_SUPPLIED)

    monkeypatch.setattr(
        frontier_mod.solver,
        "minimum_volatility_at_return",
        lambda *a, **k: solver_mod.Solution((0.5, 0.5), 5000, False, 0.01),
    )
    curve = frontier_mod.build(state, Constraints(), mu, points=9)
    assert not curve.ok, "a curve of unsettled points was offered as a frontier"
    assert not curve.points or all(not p.ok for p in curve.points)
