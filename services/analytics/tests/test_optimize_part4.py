"""RC16 Part 4: Kelly, maximum drawdown, Omega, Sortino, and four family forms.

Seven objectives, taking the catalog to fifteen. The conventions these tests
pin are inherited rather than invented, and each one is the reason a figure
here can be compared against a figure on a screen:

- **Maximum drawdown** is `analytics.metrics.drawdown_curve` -- the deepest
  fall from a running peak of `analytics.series.wealth_index`, reported
  NEGATIVE, as the Risk screen reports it. It is the only PATH-DEPENDENT
  objective in this system.
- **Sortino** is `analytics.metrics.risk_adjusted_metrics` -- an annualized
  arithmetic mean excess return over the annualized downside deviation of that
  same excess series, with the excess taken PER DAY against the rate in force
  that day.
- **Omega** is gains above a threshold over shortfalls below it, with the
  threshold de-annualized through `rates.riskfree.annual_to_daily` -- the one
  conversion this codebase owns, and the one the risk-free curve itself uses.
- **Kelly** is `(1/T) sum log(1 + r_t'w)`, at the invested fraction the
  feasible set imposes rather than one the criterion chose.

Three things these tests deliberately do NOT assert: that a solver returned an
object, that a status is OK, or that a number is "reasonable". Every numeric
case is checked against arithmetic written out independently of the
implementation, and the two reconciliation tests check the optimizer against
the canonical analytics rather than against itself.
"""

from __future__ import annotations

import math
from datetime import date, timedelta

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
from ramos.rates.riskfree import annual_to_daily
from ramos.risk.types import RiskConventions
from tests.risk_fixtures import state_from

TDY = 252


def _state(columns, weights, *, tdy: int = TDY):
    return state_from(
        columns, weights, conventions=RiskConventions(trading_days_per_year=tdy)
    )


def _cycle(pattern, n):
    return [pattern[i % len(pattern)] for i in range(n)]


#: Two assets with genuinely different left tails and different drawdowns.
#: WILD carries one deep session per cycle; CALM does not. Every objective here
#: must prefer CALM when nothing forces it elsewhere, and a sign error prefers
#: the other -- which is the point of using a shape rather than noise.
def _columns(n: int = 400):
    wild = _cycle([0.02, -0.01, 0.015, -0.09, 0.01, 0.02, -0.005, 0.03], n)
    calm = _cycle([0.004, -0.003, 0.005, -0.004, 0.003, 0.002, -0.002, 0.004], n)
    return {"WILD": wild, "CALM": calm}


MU = ExpectedReturns(
    values={"WILD": 0.12, "CALM": 0.04},
    source=ReturnSource.HISTORICAL_ARITHMETIC_MEAN,
)


def _bench(n: int = 400):
    return _cycle([0.01, -0.005, 0.008, -0.02, 0.006, 0.009, -0.003, 0.012], n)


def _daily_rf(n: int = 400, annual: float = 0.02):
    return [annual_to_daily(annual, TDY)] * n


def _box(order: int = 2, *, lower=0.0, upper=1.0, total=1.0):
    return solver.Box(
        lower=tuple([lower] * order), upper=tuple([upper] * order), total=total
    )


#: Valid parameters for every objective that is defined by one. Used by the
#: cross-cutting sweeps, which would otherwise be vacuous: an objective that
#: refuses for a missing parameter proves nothing about what it does when
#: given one.
PARAMS: dict[Objective, dict[str, float]] = {
    Objective.MIN_VOLATILITY: {"min_expected_return": 0.05},
    Objective.MAX_RETURN: {"max_volatility": 0.30},
    Objective.MIN_CVAR: {"cvar_confidence": 0.95},
    Objective.MIN_CVAR_AT_RETURN: {
        "cvar_confidence": 0.95,
        "min_expected_return": 0.05,
    },
    Objective.MAX_RETURN_AT_CVAR: {"cvar_confidence": 0.95, "max_cvar": 0.05},
    Objective.MAX_RETURN_AT_TRACKING_ERROR: {"max_tracking_error": 0.25},
    Objective.MIN_MAX_DRAWDOWN: {"min_expected_return": 0.05},
    Objective.MAX_OMEGA: {"omega_threshold": 0.02},
    Objective.MAX_SORTINO: {"min_expected_return": 0.05},
}


#: A sentinel meaning "leave it out", so a test can pass `None` deliberately
#: and still be told apart from a test that said nothing. `None` is a real
#: argument here -- it is how the missing-benchmark and missing-curve refusals
#: are reached -- so a plain `kw.get(..., None)` default would make those two
#: tests indistinguishable from every other call.
_UNSET = object()


def _run(objective: Objective, *, state=None, constraints=None, **kw):
    """One proposal, with every input an objective might need supplied.

    The benchmark and the rate series are sized to the STATE rather than to a
    constant. They are calendar-aligned inputs and the engine refuses a
    mismatch by design -- so a test that shortened its columns and left these
    at their default length would be testing that refusal rather than whatever
    it set out to test, and would read as a failure of the objective.
    """
    state = state or _state(_columns(), {"WILD": 0.5, "CALM": 0.5})
    n = state.observations
    benchmark = kw.pop("benchmark", _UNSET)
    rates = kw.pop("daily_risk_free", _UNSET)
    return optimize(
        state,
        objective,
        constraints=constraints or Constraints(),
        expected=kw.pop("expected", MU),
        risk_free_rate=0.02,
        parameters=kw.pop("parameters", PARAMS.get(objective)),
        benchmark=_bench(n) if benchmark is _UNSET else benchmark,
        daily_risk_free=_daily_rf(n) if rates is _UNSET else rates,
        **kw,
    )


# ====================================================== THE CATALOG IS FIFTEEN


def test_the_catalog_is_exactly_fifteen_objectives():
    assert len(Objective) == 15


def test_every_objective_has_a_label_a_menu_entry_and_a_description():
    """Totality, stated as a loop rather than trusted to a dict literal.

    All three are `[self]` subscripts, so a missing member raises -- but
    `describes` is read only when a page renders, and a page render needs a
    database. This catches it without one.
    """
    for o in Objective:
        assert o.label and isinstance(o.label, str), o
        assert o.menu and isinstance(o.menu, str), o
        assert len(o.describes) > 40, o


def test_the_kelly_objective_says_it_is_fully_invested():
    """The parenthetical is the whole of the honesty of the name.

    Kelly chooses its own cash position and this feasible set imposes one, so
    the two are different portfolios. The menu may say Kelly; it may not say
    only Kelly.
    """
    menu = Objective.MAX_GROWTH.menu
    assert "Kelly Criterion" in menu
    assert "fully invested" in menu


def test_every_objective_is_classified_for_everything_it_consumes():
    """The five gates are a keyed table, so a forgotten member raises.

    Before Part 4 they were five `self in (...)` memberships, and a forgotten
    member read `False` -- silently skipping that objective's own benchmark
    length check, or its column-completeness check, or the post-solve
    verification of the return floor it was built around.
    """
    from ramos.optimize.types import _CONSUMES

    assert set(_CONSUMES) == set(Objective)


def test_only_the_benchmark_relative_family_needs_a_benchmark():
    assert {o for o in Objective if o.needs_benchmark} == {
        Objective.MIN_TRACKING_ERROR,
        Objective.MAX_INFORMATION_RATIO,
        Objective.MAX_RETURN_AT_TRACKING_ERROR,
    }


def test_every_objective_produces_its_own_answer_and_not_a_shared_default():
    """**THE DISPATCH FALLTHROUGH TEST.**

    The engine's objective chain used to end in a bare `else` that ran the
    maximum-Sharpe solver. An objective whose branch was forgotten therefore
    returned a max-Sharpe portfolio wearing the forgotten objective's label,
    its own `config_hash`, and `status=OK` -- complete, confident, and somebody
    else's answer. Seven objectives were added at once, which is seven chances
    to meet that.

    So: every objective must solve, and the weights must not all be the same
    vector. Asserting merely that each is OK would pass on the defect.
    """
    answers: dict[Objective, tuple[float, ...]] = {}
    for o in Objective:
        p = _run(o)
        assert p.status is OptimizationStatus.OK, (o, p.message)
        answers[o] = tuple(
            round(a.proposed_weight, 6) for a in p.allocations
        )
    assert len(set(answers.values())) > 1, answers

    sharpe = answers[Objective.MAX_SHARPE]
    different = [o for o, w in answers.items() if w != sharpe]
    # If the fallthrough were back, every unwired objective would equal Sharpe.
    assert len(different) >= 8, answers


def test_an_unwired_objective_refuses_rather_than_solving_something_else(
    monkeypatch,
):
    """**The terminal `else` is a refusal, proved by REACHING it.**

    Every member has a branch, so the only way to stand where a future
    unwired objective would stand is to make one branch unreachable. The
    engine resolves `Objective.X` through its own module global, so replacing
    that global with a stand-in whose `MAX_SHARPE` matches nothing leaves the
    real enum -- and every support matrix keyed by it -- completely untouched.

    Without this the claim "a forgotten branch refuses" rests on reading the
    code. It used to rest on a bare `else` that ran the maximum-Sharpe solver,
    which is exactly how much reading the code is worth.
    """
    from ramos.optimize import engine

    class _Shim:
        pass

    shim = _Shim()
    for member in Objective:
        setattr(shim, member.name, member)
    shim.MAX_SHARPE = object()
    monkeypatch.setattr(engine, "Objective", shim)

    p = optimize(
        _state(_columns(), {"WILD": 0.5, "CALM": 0.5}),
        Objective.MAX_SHARPE,
        constraints=Constraints(),
        expected=MU,
        risk_free_rate=0.02,
    )
    assert p.status is OptimizationStatus.SOLVER_FAILED, p.message
    assert not p.allocations
    assert "no solver wired" in p.message


# ================================================================ 4.1 KELLY


def test_the_kelly_objective_is_the_mean_log_of_one_plus_the_return():
    """Hand-computed, and asserted against the IMPLEMENTATION.

    **The first version of this test computed the formula in the test and
    compared it against itself**, which is true of any implementation at all --
    a mutation to `log(1 - r)` sailed straight through it.
    """
    path = [0.10, -0.10]
    expected = (math.log(1.10) + math.log(0.90)) / 2.0
    assert expected == pytest.approx(-0.005025167926750704, abs=1e-12)
    assert solver.growth_of(path) == pytest.approx(expected, abs=1e-15)
    # And the sign of the argument, pinned on its own: `log(1 - r)` over this
    # path gives the same value with the two terms swapped, so a test using a
    # symmetric path could not tell them apart.
    assert solver.growth_of([0.25, 0.0]) == pytest.approx(
        math.log(1.25) / 2.0, abs=1e-15
    )
    assert solver.growth_of([0.25, 0.0]) > 0.0


def test_growth_is_annualized_exactly_once():
    """**The factor itself, against an oracle written out by hand.**

    Double annualization is the defect this codebase has already shipped once,
    in a Sharpe ratio, where it turned 0.32 into 5.05. Neither existing growth
    test could see it: the reconciliation test compares the reading against
    `growth_of` and so moves with it, and the hand-computed test runs at the
    default `periods = 1`, where squaring the factor changes nothing.

    So the expected value is computed here from the four raw returns and the
    convention, once, calling nothing from the production module.
    """
    path = [0.01, -0.02, 0.03, -0.01]
    mean_log = (
        math.log(1.01) + math.log(0.98) + math.log(1.03) + math.log(0.99)
    ) / 4.0
    expected = mean_log * TDY

    assert solver.growth_of(path, TDY) == pytest.approx(expected, rel=1e-12)

    # Linear in the convention, not quadratic: 504 sessions a year must double
    # the figure 252 gives, never square it.
    assert solver.growth_of(path, 2 * TDY) == pytest.approx(
        2.0 * expected, rel=1e-12
    )
    assert solver.growth_of(path, 1) == pytest.approx(mean_log, rel=1e-12)


def test_the_growth_reading_is_annualized_by_the_states_own_convention():
    """And the ENGINE applies that factor once, from the state.

    `state.conventions.trading_days_per_year` is the one source; a literal 252
    here would survive a deployment that overrode it.
    """
    cols = _columns(300)
    state = _state(cols, {"WILD": 0.5, "CALM": 0.5}, tdy=100)
    p = _run(Objective.MAX_GROWTH, state=state)
    assert p.status is OptimizationStatus.OK
    weights = [
        next(a.proposed_weight for a in p.allocations if a.ticker == t)
        for t in ("WILD", "CALM")
    ]
    path = solver.portfolio_path(weights, [cols["WILD"], cols["CALM"]])
    periodic = math.fsum(math.log(1.0 + r) for r in path) / len(path)
    assert p.objective_reading.proposed == pytest.approx(
        periodic * 100, rel=1e-12
    )


def test_the_growth_figure_shown_is_the_one_the_solver_maximised():
    """ONE definition. The reading must come from `solver.growth_of`.

    The engine used to re-implement the mean log for display, so a defect in
    the solver's own objective changed which portfolio was chosen and left the
    number beside it correct.
    """
    p = _run(Objective.MAX_GROWTH)
    assert p.status is OptimizationStatus.OK
    cols = _columns()
    weights = [
        next(a.proposed_weight for a in p.allocations if a.ticker == t)
        for t in ("WILD", "CALM")
    ]
    path = solver.portfolio_path(weights, [cols["WILD"], cols["CALM"]])
    assert p.objective_reading.proposed == pytest.approx(
        solver.growth_of(path, TDY), rel=1e-12
    )


def test_the_solver_itself_refuses_a_ruin_day_rather_than_clamping_it():
    """**At the SOLVER, not only at the engine's own pre-check.**

    The engine refuses a column containing a total loss before the solver is
    reached, so an engine-level test cannot see whether the solver clamps. A
    clamp there would let the search optimise straight through a ruin day on
    any path the engine did not screen -- and `growth_of` is now called by the
    reading too, where no such screen exists.
    """
    assert solver.growth_of([0.1, -1.0, 0.1]) is None
    assert solver.growth_of([0.1, -1.5]) is None
    ruin = [[0.01] * 40, [0.01] * 20 + [-1.0] + [0.01] * 19]
    box = _box(2)
    out = solver.maximum_growth(ruin, box)
    # Either it refuses outright, or it finds a corner that avoids the ruined
    # column -- what it must NOT do is report a finite growth rate for a mix
    # that holds it.
    if math.isfinite(out.objective):
        assert out.weights[1] == pytest.approx(0.0, abs=1e-9), out.weights


def test_kelly_prefers_the_mix_that_compounded_fastest():
    p = _run(Objective.MAX_GROWTH)
    assert p.status is OptimizationStatus.OK
    by = {a.ticker: a.proposed_weight for a in p.allocations}
    assert by["CALM"] > by["WILD"], by


def test_kelly_is_invariant_to_the_order_of_the_observations():
    """Kelly is DISTRIBUTIONAL. A sum of logs does not care about order.

    This is the counterpart of the drawdown test below, and the pair is the
    point: one objective must not move when the sessions are shuffled and the
    other must.
    """
    cols = _columns(120)
    straight = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    order = list(range(120))
    order = order[60:] + order[:60]
    shuffled = _state(
        {k: [v[i] for i in order] for k, v in cols.items()},
        {"WILD": 0.5, "CALM": 0.5},
    )
    a = _run(Objective.MAX_GROWTH, state=straight)
    b = _run(Objective.MAX_GROWTH, state=shuffled)
    assert a.status is b.status is OptimizationStatus.OK
    assert a.objective_reading.proposed == pytest.approx(
        b.objective_reading.proposed, rel=1e-9
    )


def test_a_session_at_a_total_loss_is_refused_rather_than_clamped():
    """`log(0)` is undefined, not a large negative number.

    Clamping would let the search optimise straight through a ruin day and
    report a growth rate for a portfolio that no longer exists.
    """
    cols = _columns(120)
    cols["WILD"] = list(cols["WILD"])
    cols["WILD"][40] = -1.0
    p = _run(Objective.MAX_GROWTH, state=_state(cols, {"WILD": 0.5, "CALM": 0.5}))
    assert p.status is OptimizationStatus.UNSUPPORTED_PORTFOLIO
    assert not p.allocations
    assert "total loss" in p.message


def test_kelly_is_refused_on_a_book_that_may_short():
    """Growth is the objective most inclined to lever and the box cannot stop
    it: `Box` bounds each weight and their sum, never the sum of magnitudes."""
    p = _run(Objective.MAX_GROWTH, constraints=Constraints(long_only=False))
    assert p.status is OptimizationStatus.UNSUPPORTED_PORTFOLIO
    assert "long-only" in p.message


def test_kelly_takes_no_fractional_scaling_parameter():
    """`kelly_fraction` has nowhere to go, and that is deliberate.

    Fractional Kelly scales an UNCONSTRAINED optimum towards cash. Under this
    feasible set there is no such optimum to take a fraction of.
    """
    from ramos.optimize.request import PARAMETER_SUPPORT

    assert PARAMETER_SUPPORT[Objective.MAX_GROWTH] == frozenset()
    p = _run(Objective.MAX_GROWTH, parameters={"kelly_fraction": 0.5})
    assert p.status is not OptimizationStatus.OK


def test_kelly_respects_a_maximum_weight():
    p = _run(Objective.MAX_GROWTH, constraints=Constraints(max_weight=0.6))
    assert p.status is OptimizationStatus.OK
    for a in p.allocations:
        assert a.proposed_weight <= 0.6 + 1e-9, a


# ====================================================== 4.2 MAXIMUM DRAWDOWN


def test_the_wealth_path_and_drawdown_curve_are_hand_computable():
    """Every intermediate quantity, written out.

    path    0.20   -0.10   -0.10
    wealth  1.20    1.08    0.972
    peak    1.20    1.20    1.20
    drawdn  0.00   -0.10   -0.19
    """
    from ramos.analytics.metrics import drawdown_curve

    wealth, curve = drawdown_curve([0.20, -0.10, -0.10])
    assert wealth == pytest.approx([1.20, 1.08, 0.972], abs=1e-12)
    assert curve == pytest.approx([0.0, -0.10, -0.19], abs=1e-12)
    assert solver.max_drawdown_of([0.20, -0.10, -0.10]) == pytest.approx(
        -0.19, abs=1e-12
    )


def test_the_same_returns_in_a_different_order_give_a_different_drawdown():
    """**THE PATH-DEPENDENCE TEST. It must fail if anybody sorts.**

    forward   0.20  -0.10  -0.10  ->  peak 1.20, trough 0.972, MDD -0.19
    shuffled -0.10   0.20  -0.10  ->  peak 1.08, trough 0.972, MDD -0.10

    Identical multiset of returns, identical final wealth, different deepest
    fall. A solver that sorted its observations -- to find a tail, to pick a
    percentile, for any reason at all -- would report the second number for the
    first portfolio.
    """
    forward = solver.max_drawdown_of([0.20, -0.10, -0.10])
    shuffled = solver.max_drawdown_of([-0.10, 0.20, -0.10])
    assert forward == pytest.approx(-0.19, abs=1e-12)
    assert shuffled == pytest.approx(-0.10, abs=1e-12)
    assert forward != shuffled


def test_the_optimizer_drawdown_equals_the_canonical_analytics_drawdown():
    """ONE DEFINITION. The figure the optimizer minimised must be the figure
    `analytics` reports for that portfolio, to float precision."""
    from ramos.analytics.metrics import drawdown_metrics
    from ramos.analytics.types import PortfolioSeries

    p = _run(Objective.MIN_MAX_DRAWDOWN)
    assert p.status is OptimizationStatus.OK
    cols = _columns()
    weights = [
        next(a.proposed_weight for a in p.allocations if a.ticker == t)
        for t in ("WILD", "CALM")
    ]
    path = solver.portfolio_path(weights, [cols["WILD"], cols["CALM"]])

    start = date(2020, 1, 1)
    days = tuple(start + timedelta(days=i) for i in range(len(path)))
    series = PortfolioSeries(
        days=days,
        returns=tuple(path),
        tickers=("WILD", "CALM"),
        weights={
            "WILD": tuple([weights[0]] * len(path)),
            "CALM": tuple([weights[1]] * len(path)),
        },
        contributions={
            "WILD": tuple(weights[0] * r for r in cols["WILD"]),
            "CALM": tuple(weights[1] * r for r in cols["CALM"]),
        },
        asset_returns={
            "WILD": tuple(cols["WILD"]),
            "CALM": tuple(cols["CALM"]),
        },
    )
    canonical = drawdown_metrics(series).max_drawdown.value
    assert canonical == pytest.approx(solver.max_drawdown_of(path), abs=1e-12)
    assert p.objective_reading.proposed == pytest.approx(canonical, abs=1e-12)


def test_the_drawdown_reading_is_negative_as_the_risk_screen_reports_it():
    p = _run(Objective.MIN_MAX_DRAWDOWN)
    assert p.objective_reading.proposed < 0.0
    assert p.objective_reading.basis == "over the window"


def test_minimising_drawdown_prefers_the_calmer_asset():
    """With the floor slack, the answer goes to the shallower path."""
    p = _run(
        Objective.MIN_MAX_DRAWDOWN, parameters={"min_expected_return": 0.0}
    )
    assert p.status is OptimizationStatus.OK
    by = {a.ticker: a.proposed_weight for a in p.allocations}
    assert by["CALM"] > by["WILD"], by


def test_the_drawdown_answer_actually_reaches_its_return_floor():
    """The floor is a BOUND, not a wish. Checked on the weights returned."""
    p = _run(Objective.MIN_MAX_DRAWDOWN)
    assert p.status is OptimizationStatus.OK
    reached = math.fsum(
        a.proposed_weight * MU.values[a.ticker] for a in p.allocations
    )
    assert reached >= 0.05 - 1e-6, reached


def test_an_unreachable_return_floor_is_refused_and_names_the_ceiling():
    p = _run(
        Objective.MIN_MAX_DRAWDOWN, parameters={"min_expected_return": 0.50}
    )
    assert p.status is OptimizationStatus.INFEASIBLE
    assert not p.allocations
    assert "12" in p.message  # the reachable ceiling, 12%


def test_drawdown_respects_a_maximum_weight():
    p = _run(
        Objective.MIN_MAX_DRAWDOWN,
        constraints=Constraints(max_weight=0.6),
        parameters={"min_expected_return": 0.0},
    )
    assert p.status is OptimizationStatus.OK
    for a in p.allocations:
        assert a.proposed_weight <= 0.6 + 1e-9, a


def test_a_drawdown_subgradient_points_downhill():
    """The sign, pinned on its own.

    A `+` here rather than a `-` descends towards a DEEPER drawdown, no trial
    step is ever accepted, and the search returns its own starting point after
    a full stall window with `converged=True` -- the initial guess presented as
    the optimum. It shipped that way for one run of this suite.
    """
    cols = _columns(200)
    matrix = [cols["WILD"], cols["CALM"]]
    w = [0.5, 0.5]
    g = solver._drawdown_subgradient(w, matrix)
    here = -solver.max_drawdown_of(solver.portfolio_path(w, matrix))
    step = 1e-4
    moved = [wi - step * gi for wi, gi in zip(w, g)]
    total = math.fsum(moved)
    moved = [m / total for m in moved]
    there = -solver.max_drawdown_of(solver.portfolio_path(moved, matrix))
    assert there < here, (here, there, g)


# =============================================================== 4.3 OMEGA


def test_omega_is_gains_above_the_threshold_over_shortfalls_below_it():
    """Hand-computed numerator, denominator and ratio.

    path     0.03  -0.01   0.02  -0.04   at tau = 0.01
    above    0.02     -    0.01     -    -> 0.03
    below      -    0.02     -    0.05   -> 0.07
    Omega  = 0.03 / 0.07
    """
    path = [0.03, -0.01, 0.02, -0.04]
    above = (0.03 - 0.01) + (0.02 - 0.01)
    below = (0.01 - -0.01) + (0.01 - -0.04)
    assert above == pytest.approx(0.03, abs=1e-15)
    assert below == pytest.approx(0.07, abs=1e-15)
    assert solver.omega_of(path, 0.01) == pytest.approx(0.03 / 0.07, abs=1e-12)


def test_omega_at_a_threshold_of_zero_is_total_gain_over_total_loss():
    path = [0.03, -0.01, 0.02, -0.04]
    assert solver.omega_of(path, 0.0) == pytest.approx(0.05 / 0.05, abs=1e-12)


def test_raising_the_threshold_lowers_omega():
    """Monotone, and the direction is the one a reader expects."""
    path = [0.03, -0.01, 0.02, -0.04]
    values = [solver.omega_of(path, t) for t in (0.0, 0.005, 0.01, 0.015)]
    assert all(a > b for a, b in zip(values, values[1:])), values


def test_the_omega_threshold_is_converted_by_the_canonical_de_annualization():
    """**NOT a hard-coded division by 252.**

    `annual_to_daily` is geometric -- `(1+a)^(1/252) - 1` -- and is what the
    risk-free curve itself uses. An arithmetic `a/252` differs by about twelve
    basis points a year at five percent, and a reader comparing a 4% threshold
    against a 4% risk-free rate would find them disagreeing for no reason they
    could see.
    """
    annual = 0.40
    daily = annual_to_daily(annual, TDY)
    assert daily != pytest.approx(annual / TDY, rel=1e-3)

    p = _run(Objective.MAX_OMEGA, parameters={"omega_threshold": annual})
    assert p.status is OptimizationStatus.OK
    cols = _columns()
    matrix = [cols["WILD"], cols["CALM"]]
    weights = [
        next(a.proposed_weight for a in p.allocations if a.ticker == t)
        for t in ("WILD", "CALM")
    ]

    # **The WEIGHTS, not only the reading.** The reading converts correctly on
    # its own, so comparing it against a converted threshold passes even when
    # the SOLVER was handed the raw annual number -- which is a different
    # optimisation. The weights are the only thing that can tell them apart.
    converted = solver.maximum_omega(matrix, _box(2), daily)
    assert list(weights) == pytest.approx(list(converted.weights), abs=1e-6)

    raw = solver.maximum_omega(matrix, _box(2), annual)
    assert list(raw.weights) != pytest.approx(list(converted.weights), abs=1e-6)

    path = solver.portfolio_path(weights, matrix)
    assert p.objective_reading.proposed == pytest.approx(
        solver.omega_of(path, daily), rel=1e-12
    )


def test_omega_with_no_downside_is_an_absence_and_not_a_huge_number():
    """A zero denominator is unbounded, and this system has no number for it.

    An epsilon in the denominator would produce a finite ratio of about 1e8
    that sorts above every real answer and reads as a spectacular portfolio.
    """
    assert solver.omega_of([0.01, 0.02, 0.03], 0.0) is None


def test_an_entirely_upside_window_refuses_rather_than_reporting_a_ratio():
    rising = _cycle([0.004, 0.005, 0.003, 0.006], 120)
    cols = {"A": rising, "B": [r * 1.1 for r in rising]}
    state = _state(cols, {"A": 0.5, "B": 0.5})
    p = optimize(
        state,
        Objective.MAX_OMEGA,
        constraints=Constraints(),
        expected=ExpectedReturns(
            values={"A": 0.05, "B": 0.06},
            source=ReturnSource.HISTORICAL_ARITHMETIC_MEAN,
        ),
        parameters={"omega_threshold": -0.50},
    )
    assert p.status is not OptimizationStatus.OK
    assert not p.allocations


def test_omega_is_invariant_to_the_order_of_the_observations():
    path = [0.03, -0.01, 0.02, -0.04]
    assert solver.omega_of(path, 0.005) == pytest.approx(
        solver.omega_of(list(reversed(path)), 0.005), rel=1e-15
    )


def test_omega_refuses_a_cvar_confidence_by_name():
    """Both live under Tail Risk, which is exactly why one might be sent to the
    other. Omega reads the whole distribution and has no confidence level."""
    p = _run(
        Objective.MAX_OMEGA,
        parameters={"omega_threshold": 0.02, "cvar_confidence": 0.95},
    )
    assert p.status is OptimizationStatus.INFEASIBLE
    assert "cvar_confidence" in p.message


# ============================================================= 4.4 SORTINO


def test_downside_deviation_divides_by_every_observation():
    """Not by the count of shortfalls, which would make a portfolio look
    riskier the fewer bad days it had."""
    from ramos.analytics.stats import downside_deviation

    values = [0.02, -0.01, 0.03, -0.02]
    expected = math.sqrt((0.01**2 + 0.02**2) / 4)
    assert downside_deviation(values, 0.0) == pytest.approx(expected, abs=1e-15)


def test_the_sortino_ratio_is_hand_computable():
    """Every term written out independently of the implementation.

    excess      0.02  -0.01   0.03  -0.02   (rate of zero)
    mean      = 0.005
    numerator = 0.005 * 252
    semi      = sqrt((0.01^2 + 0.02^2) / 4)
    denom     = semi * sqrt(252)
    """
    path = [0.02, -0.01, 0.03, -0.02]
    numerator = (sum(path) / 4) * TDY
    semi = math.sqrt((0.01**2 + 0.02**2) / 4)
    denominator = semi * math.sqrt(TDY)
    assert solver.sortino_of(path, [0.0] * 4, TDY) == pytest.approx(
        numerator / denominator, rel=1e-12
    )


def test_the_optimizer_sortino_equals_the_canonical_analytics_sortino():
    """ONE DEFINITION, across the optimizer and the Analytics screen.

    `risk_adjusted_metrics` is the canonical implementation and it takes a
    built `PortfolioSeries`; `sortino_of` takes a weight vector. They must
    agree on the same returns and the same per-day rate, or the figure beside
    a Sortino proposal disagrees with the figure one screen over.
    """
    from ramos.analytics.metrics import (
        drawdown_metrics,
        return_metrics,
        risk_adjusted_metrics,
    )
    from ramos.analytics.types import PortfolioSeries

    path = _cycle([0.004, -0.003, 0.006, -0.002, 0.005, -0.004], 300)
    rates = [annual_to_daily(0.02, TDY)] * len(path)
    start = date(2020, 1, 1)
    days = tuple(start + timedelta(days=i) for i in range(len(path)))
    series = PortfolioSeries(
        days=days,
        returns=tuple(path),
        tickers=("X",),
        weights={"X": tuple([1.0] * len(path))},
        contributions={"X": tuple(path)},
        asset_returns={"X": tuple(path)},
    )
    canonical = risk_adjusted_metrics(
        series,
        daily_risk_free=rates,
        mean_annual_risk_free=0.02,
        annualized_return=return_metrics(series, trading_days_per_year=TDY).annualized,
        max_drawdown=drawdown_metrics(series).max_drawdown,
        trading_days_per_year=TDY,
    ).sortino.value
    assert canonical is not None
    assert solver.sortino_of(path, rates, TDY) == pytest.approx(
        canonical, rel=1e-12
    )


def test_sortino_uses_downside_deviation_and_not_total_volatility():
    """The two differ whenever the upside and downside dispersions differ.

    A path with large positive surprises and small negative ones has a much
    larger standard deviation than downside deviation, so a Sortino built on
    the wrong denominator is visibly too small.
    """
    from ramos.analytics.stats import downside_deviation, stdev

    path = [0.10, -0.01, 0.12, -0.01, 0.09, -0.01]
    semi = downside_deviation(path, 0.0)
    whole = stdev(path)
    assert semi < whole / 2
    got = solver.sortino_of(path, [0.0] * len(path), TDY)
    on_semi = (sum(path) / len(path) * TDY) / (semi * math.sqrt(TDY))
    assert got == pytest.approx(on_semi, rel=1e-12)


def test_a_missing_risk_free_curve_refuses_sortino_rather_than_assuming_zero():
    """**UNKNOWN IS NOT ZERO**, and a zero rate raises every ratio here."""
    p = _run(Objective.MAX_SORTINO, daily_risk_free=None)
    assert p.status is OptimizationStatus.MISSING_EXPECTED_RETURNS
    assert not p.allocations
    assert "zero" in p.message


def test_a_risk_free_series_on_the_wrong_calendar_is_refused():
    p = _run(Objective.MAX_SORTINO, daily_risk_free=_daily_rf(10))
    assert p.status is OptimizationStatus.MISSING_EXPECTED_RETURNS
    assert "calendar" in p.message


def test_sortino_with_no_downside_is_an_absence():
    assert solver.sortino_of([0.01, 0.02], [0.0, 0.0], TDY) is None


def test_sortino_is_invariant_to_the_order_of_the_observations():
    path = [0.02, -0.01, 0.03, -0.02]
    rates = [0.0] * 4
    assert solver.sortino_of(path, rates, TDY) == pytest.approx(
        solver.sortino_of(list(reversed(path)), rates, TDY), rel=1e-12
    )


def test_sortino_reaches_its_return_floor():
    p = _run(Objective.MAX_SORTINO)
    assert p.status is OptimizationStatus.OK
    reached = math.fsum(
        a.proposed_weight * MU.values[a.ticker] for a in p.allocations
    )
    assert reached >= 0.05 - 1e-6, reached


def test_sortino_refuses_a_tracking_error_ceiling_by_name():
    p = _run(
        Objective.MAX_SORTINO,
        parameters={"min_expected_return": 0.05, "max_tracking_error": 0.04},
    )
    assert p.status is OptimizationStatus.INFEASIBLE
    assert "max_tracking_error" in p.message


# ======================================= THE FOUR COMPLETED FAMILY FORMS


def test_a_slack_return_floor_gives_exactly_the_unconstrained_cvar_answer():
    """Not approximately the same -- the same call.

    `argmin CVaR` subject to a floor nothing binds IS `argmin CVaR`, and two
    labels must not produce two allocations.
    """
    plain = _run(Objective.MIN_CVAR, parameters={"cvar_confidence": 0.95})
    floored = _run(
        Objective.MIN_CVAR_AT_RETURN,
        parameters={"cvar_confidence": 0.95, "min_expected_return": -1.0},
    )
    assert plain.status is floored.status is OptimizationStatus.OK
    a = [round(x.proposed_weight, 12) for x in plain.allocations]
    b = [round(x.proposed_weight, 12) for x in floored.allocations]
    assert a == b


def test_the_cvar_ceiling_is_honoured_by_the_weights_returned():
    p = _run(
        Objective.MAX_RETURN_AT_CVAR,
        parameters={"cvar_confidence": 0.95, "max_cvar": 0.02},
    )
    assert p.status is OptimizationStatus.OK
    assert p.objective_reading.proposed <= 0.02 + 1e-6
    assert p.objective_reading.basis == "daily"


def test_an_impossible_cvar_ceiling_is_refused_rather_than_relaxed():
    p = _run(
        Objective.MAX_RETURN_AT_CVAR,
        parameters={"cvar_confidence": 0.95, "max_cvar": 0.0001},
    )
    assert p.status is not OptimizationStatus.OK
    assert not p.allocations


def test_the_tracking_error_ceiling_is_honoured_and_is_annual():
    p = _run(
        Objective.MAX_RETURN_AT_TRACKING_ERROR,
        parameters={"max_tracking_error": 0.10},
    )
    assert p.status is OptimizationStatus.OK
    assert p.objective_reading.basis == "annual"
    assert p.objective_reading.proposed <= 0.10 + 1e-6


def test_a_tighter_tracking_error_ceiling_gives_up_expected_return():
    """The trade-off is the whole point of the objective, so it must be
    visible: a tighter leash cannot buy MORE return."""
    loose = _run(
        Objective.MAX_RETURN_AT_TRACKING_ERROR,
        parameters={"max_tracking_error": 0.25},
    )
    tight = _run(
        Objective.MAX_RETURN_AT_TRACKING_ERROR,
        parameters={"max_tracking_error": 0.05},
    )
    assert loose.status is tight.status is OptimizationStatus.OK
    assert tight.proposed_expected_return <= loose.proposed_expected_return + 1e-9


def test_every_constrained_form_reaches_the_floor_it_was_built_around():
    """**Maximum information ratio is deliberately NOT in this list.**

    It takes no return floor. An information ratio is defined by the benchmark
    alone, and the objective that DID take a floor -- minimising tracking
    error subject to one -- was never the roadmap Maximize Information Ratio.
    Listing it here would be the substitution this release corrected.
    """
    for objective in (
        Objective.MIN_CVAR_AT_RETURN,
        Objective.MIN_MAX_DRAWDOWN,
        Objective.MAX_SORTINO,
    ):
        p = _run(objective)
        assert p.status is OptimizationStatus.OK, (objective, p.message)
        reached = math.fsum(
            a.proposed_weight * MU.values[a.ticker] for a in p.allocations
        )
        assert reached >= 0.05 - 1e-6, (objective, reached)


def test_the_benchmark_relative_forms_refuse_without_a_benchmark():
    for objective in (
        Objective.MAX_INFORMATION_RATIO,
        Objective.MAX_RETURN_AT_TRACKING_ERROR,
    ):
        p = _run(objective, benchmark=None)
        assert p.status is OptimizationStatus.BENCHMARK_UNAVAILABLE, objective
        assert not p.allocations


def test_a_cvar_tail_too_short_to_average_is_refused_in_every_cvar_form():
    """A high confidence over a short window selects almost no days.

    **The columns here are DISTINCT-valued, and the cyclic fixture everything
    else uses would not work.** `cvar_tail` selects on `r <= cut`, so ties
    widen a tail rather than splitting it -- and an eight-value cycle repeated
    fifteen times has its minimum on fifteen sessions, which clears the floor
    of ten however high the confidence goes. That is the metric behaving
    correctly; it just cannot produce the thin tail this test is about.
    """
    n = 120
    cols = {
        "A": [0.001 * (((t * 37) % 101) - 50) for t in range(n)],
        "B": [0.001 * (((t * 53) % 97) - 48) for t in range(n)],
    }
    state = _state(cols, {"A": 0.5, "B": 0.5})
    assert len(set(cols["A"])) > 50, "the tail must not be widened by ties"
    for objective, params in (
        (Objective.MIN_CVAR, {"cvar_confidence": 0.995}),
        (
            Objective.MIN_CVAR_AT_RETURN,
            {"cvar_confidence": 0.995, "min_expected_return": 0.0},
        ),
        (
            Objective.MAX_RETURN_AT_CVAR,
            {"cvar_confidence": 0.995, "max_cvar": 0.10},
        ),
    ):
        p = _run(
            objective,
            state=state,
            parameters=params,
            expected=ExpectedReturns(
                values={"A": 0.05, "B": 0.06},
                source=ReturnSource.HISTORICAL_ARITHMETIC_MEAN,
            ),
        )
        assert p.status is OptimizationStatus.INSUFFICIENT_HISTORY, objective
        assert "tail of" in p.message


# ============================================== THE SUPPORT MATRIX, BY NAME


@pytest.mark.parametrize(
    "objective,bad",
    [
        (Objective.MIN_MAX_DRAWDOWN, "cvar_confidence"),
        (Objective.MAX_OMEGA, "max_cvar"),
        (Objective.MAX_SORTINO, "omega_threshold"),
        (Objective.MIN_CVAR_AT_RETURN, "max_tracking_error"),
        (Objective.MAX_GROWTH, "omega_threshold"),
        (Objective.MIN_VARIANCE, "max_cvar"),
    ],
)
def test_an_unsupported_parameter_is_refused_by_name(objective, bad):
    """Not ignored. An ignored parameter reads on a result exactly like an
    applied one, which is the whole reason the matrix exists."""
    params = dict(PARAMS.get(objective) or {})
    params[bad] = 0.5
    p = _run(objective, parameters=params)
    # INFEASIBLE rather than UNSUPPORTED_PORTFOLIO: the engine reserves the
    # second for a BOOK it cannot optimise, and this is a well-formed book with
    # a request it cannot honour. What matters is that it refuses and names the
    # parameter, which is what a reader needs to fix it.
    assert p.status is OptimizationStatus.INFEASIBLE, objective
    assert bad in p.message
    assert not p.allocations


def test_every_required_parameter_has_a_band_and_a_word():
    from ramos.optimize.request import (
        LIMIT_WORD,
        PARAMETER_BAND,
        PARAMETER_SUPPORT,
        REQUIRED_PARAMETERS,
    )

    for o in Objective:
        assert o in PARAMETER_SUPPORT, o
        for name in REQUIRED_PARAMETERS.get(o, ()):
            assert name in PARAMETER_SUPPORT[o], (o, name)
            assert name in PARAMETER_BAND, name
            assert name in LIMIT_WORD, name


def test_a_ceiling_of_zero_is_refused_for_every_ceiling_parameter():
    """Generalised from a check that named only the volatility ceiling.

    A ceiling of zero admits no portfolio of risky holdings, so it is a
    request that can only ever be refused -- and refusing it by name beats
    refusing it as "infeasible" after a solve that never had a chance.
    """
    from ramos.optimize.request import STRICTLY_POSITIVE

    assert len(STRICTLY_POSITIVE) == 3
    for objective, params in (
        (Objective.MAX_RETURN, {"max_volatility": 0.0}),
        (
            Objective.MAX_RETURN_AT_CVAR,
            {"cvar_confidence": 0.95, "max_cvar": 0.0},
        ),
        (
            Objective.MAX_RETURN_AT_TRACKING_ERROR,
            {"max_tracking_error": 0.0},
        ),
    ):
        p = _run(objective, parameters=params)
        # **Not merely "not OK".** A zero ceiling that slips past validation
        # fails later as a generic INFEASIBLE after a solve that never had a
        # chance, and a test asserting only "not OK" cannot tell the two
        # apart -- which is how a mutation removing the check survived.
        assert p.status is not OptimizationStatus.OK, objective
        word = {
            "max_volatility": "maximum volatility",
            "max_cvar": "maximum daily CVaR",
            "max_tracking_error": "maximum annual tracking error",
        }[next(iter(k for k in params if k.startswith("max_")))]
        assert word in p.message and "above zero" in p.message, (
            objective,
            p.message,
        )


def test_a_parameter_given_as_a_percent_is_refused_rather_than_read_as_a_rate():
    """95 is not 0.95, and reading it as one is a strange answer rather than a
    refusal."""
    p = _run(
        Objective.MIN_CVAR_AT_RETURN,
        parameters={"cvar_confidence": 95.0, "min_expected_return": 0.05},
    )
    assert p.status is not OptimizationStatus.OK


# ================================================== PROPERTIES AND IDENTITY


def test_an_asset_permutation_permutes_the_answer_and_changes_nothing_else():
    """The optimizer must not depend on the order the holdings arrive in."""
    cols = _columns(200)
    a = _state(cols, {"WILD": 0.5, "CALM": 0.5})
    swapped = _state(
        {"CALM": cols["CALM"], "WILD": cols["WILD"]}, {"CALM": 0.5, "WILD": 0.5}
    )
    for objective in (
        Objective.MAX_GROWTH,
        Objective.MIN_MAX_DRAWDOWN,
        Objective.MAX_OMEGA,
        Objective.MAX_SORTINO,
    ):
        p = _run(objective, state=a)
        q = _run(objective, state=swapped)
        assert p.status is q.status is OptimizationStatus.OK, objective
        by_p = {x.ticker: round(x.proposed_weight, 8) for x in p.allocations}
        by_q = {x.ticker: round(x.proposed_weight, 8) for x in q.allocations}
        assert by_p == by_q, (objective, by_p, by_q)


def test_the_same_request_twice_gives_the_same_answer():
    """Deterministic. Nothing here seeds a generator or reads a clock."""
    for objective in (
        Objective.MIN_MAX_DRAWDOWN,
        Objective.MAX_OMEGA,
        Objective.MAX_SORTINO,
        Objective.MAX_RETURN_AT_CVAR,
    ):
        a = _run(objective)
        b = _run(objective)
        assert a.config_hash == b.config_hash, objective
        assert [x.proposed_weight for x in a.allocations] == [
            x.proposed_weight for x in b.allocations
        ], objective


def test_two_sortino_runs_over_different_curves_do_not_share_a_stamp():
    """`config_hash` carries a digest of the rate CURVE, not only its mean.

    Sortino reads the series day by day, so two curves with the same average
    and different shapes produce different weights -- and would otherwise be
    recorded as the same computation.
    """
    flat = _daily_rf(400, 0.02)
    tilted = list(flat)
    tilted[:200] = [x * 0.5 for x in tilted[:200]]
    tilted[200:] = [x * 1.5 for x in tilted[200:]]
    a = _run(Objective.MAX_SORTINO, daily_risk_free=flat)
    b = _run(Objective.MAX_SORTINO, daily_risk_free=tilted)
    assert a.status is b.status is OptimizationStatus.OK
    assert a.config_hash != b.config_hash


def test_no_proposal_carries_a_value_that_is_not_a_number():
    """Starlette encodes with `allow_nan=False`, so one escapee is a bare 500
    rather than a wrong number."""
    for o in Objective:
        p = _run(o)
        assert p.status is OptimizationStatus.OK, o
        for a in p.allocations:
            assert math.isfinite(a.proposed_weight), (o, a)
        reading = p.objective_reading
        if reading is not None:
            for value in (reading.provided, reading.proposed):
                assert value is None or math.isfinite(value), (o, reading)


def test_a_refusal_carries_no_allocations_at_all():
    """§52. There is no code path that returns the starting portfolio."""
    p = _run(Objective.MAX_SORTINO, daily_risk_free=None)
    assert p.status is not OptimizationStatus.OK
    assert p.allocations == ()
    assert p.proposed_expected_return is None


def test_optimising_writes_nothing(monkeypatch):
    """The package cannot reach a database, asserted on the source.

    `ramos.optimize` contains no `INSERT`, no `UPDATE`, no `DELETE` and no db
    import -- which is what makes "a proposal is a proposal" structural rather
    than a convention somebody could forget.
    """
    import pkgutil
    from pathlib import Path

    import ramos.optimize as package

    for module in pkgutil.iter_modules(package.__path__):
        source = Path(package.__path__[0], module.name + ".py").read_text(
            encoding="utf-8"
        )
        for forbidden in ("INSERT ", "UPDATE ", "DELETE ", "ramos.db", "save_version"):
            assert forbidden not in source, (module.name, forbidden)


# ============================================ THE FORM, AND WHAT IT SENDS


def test_the_selector_offers_every_objective_and_sends_its_own_value():
    """One dropdown, fifteen options, each carrying the value the server parses.

    RC16.1 replaced fifteen `radio-card` labels with a single `<select>` -- the
    catalog and the submitted identifiers are untouched, so what this asserts is
    unchanged in substance: every objective is offered exactly once, under its
    own enum value, and `parse_objective` reads that value back to the member it
    came from. The count is of OPTIONS now rather than of cards, and the
    grouping is asserted beside it because `optgroup` is where the menu could
    silently stop matching `_FAMILY`.
    """
    from ramos.api.optimizer import _form
    from ramos.pipeline import optimize as pipeline

    html = _form(
        [{"id": "p1", "name": "Model 1"}], "p1", "min_variance",
        "35", "0", "0", "1", "", "5", "12", "95", "2", "4", "4",
    )
    # **The objective control alone.** The form also carries a portfolio
    # `<select>`, so counting options over the whole document would have been a
    # count of two controls -- and would have passed had the objective control
    # lost an option while the portfolio list gained one.
    head = html.index('<select id="opt-objective"')
    menu = html[head : html.index("</select>", head)]

    assert menu.count("<option value=") == len(Objective)
    assert html.count("radio-card") == 0, "the card chooser was not removed"
    # One group per family, and no family invented by the menu.
    families = {o.family for o in Objective}
    assert menu.count("<optgroup ") == len(families)
    for family in families:
        assert f'<optgroup label="{family}"' in menu, family
    for o in Objective:
        assert f'<option value="{o.value}"' in menu, o
        assert pipeline.parse_objective(o.value) is o
    # Exactly one option is preselected, and it is the one that was asked for.
    assert menu.count(" selected>") == 1
    assert '<option value="min_variance" data-objective="min_variance" selected>' in menu


def test_no_two_panels_share_a_field_name():
    """**The duplicate-name defect, pinned.**

    Five objectives are defined by a minimum expected return and three by a
    CVaR confidence level. A panel per OBJECTIVE would emit five inputs named
    `min_return`; a browser sends every one of them and Starlette keeps the
    last, so the box a reader can see and edit would silently lose to a stale
    value in a panel they cannot.
    """
    from ramos.api.optimizer import FORM_FIELD, _form

    html = _form(
        [{"id": "p1", "name": "Model 1"}], "p1", "min_cvar_at_return",
        "35", "0", "0", "1", "", "5", "12", "95", "2", "4", "4",
    )
    for field in FORM_FIELD.values():
        assert html.count(f'name="{field}"') == 1, field


def test_an_inactive_panel_is_disabled_and_not_merely_hidden():
    """**`hidden` does not stop a control being submitted. `disabled` does.**

    This is the stale-parameter guard: select Omega, set a threshold, switch to
    Kelly, and Kelly's request must not carry an Omega threshold. The server
    whitelists by objective as well, so this is the second of two locks -- but
    a field the reader can neither see nor edit should not be able to send a
    value at all.
    """
    import re

    from ramos.api.optimizer import _form

    html = _form(
        [{"id": "p1", "name": "Model 1"}], "p1", "max_omega",
        "35", "0", "0", "1", "", "5", "12", "95", "2", "4", "4",
    )
    panels = re.findall(
        r'<div class="method-panel" data-when="([^"]+)"( hidden)?>(.*?)</div>\s*</div>',
        html,
        re.S,
    )
    assert len(panels) >= 6
    seen_live = 0
    for when, hidden, body in panels:
        owns_omega = "max_omega" in when.split()
        if owns_omega:
            seen_live += 1
            assert not hidden, when
            assert "disabled" not in body, when
        else:
            assert hidden, when
            assert "disabled" in body, when
    assert seen_live == 1


def test_a_panel_lists_every_objective_its_field_serves():
    """`data-when` is a token list, derived from `REQUIRED_PARAMETERS`.

    An equality test against one objective -- which is what the script did
    before Part 4 -- would show a shared panel for one owner and hide it for
    the other four.
    """
    from ramos.api.optimizer import FIELD_OWNERS
    from ramos.optimize.request import REQUIRED_PARAMETERS

    owners = set(FIELD_OWNERS["min_return"])
    expected = {
        o.value
        for o in Objective
        if "min_expected_return" in REQUIRED_PARAMETERS.get(o, ())
    }
    assert owners == expected
    # FOUR, not five: maximum information ratio took a return floor in an
    # earlier draft and does not take one now, because an information ratio is
    # defined by the benchmark alone. The number is pinned as well as derived
    # so that an objective silently gaining or losing the field fails here.
    assert len(owners) == 4
    assert Objective.MAX_INFORMATION_RATIO.value not in owners


def test_the_switcher_script_matches_a_token_list_and_toggles_disabled():
    """Asserted on what RUNS, with comments stripped.

    The file documents both behaviours at length, and a comment is not a
    behaviour -- a source sweep that counted the prose would pass on a script
    that did neither.
    """
    import re
    from pathlib import Path

    src = Path(
        "services/analytics/src/ramos/api/static/js/strategies.js"
    ).read_text(encoding="utf-8")
    code = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    assert "indexOf" in code
    assert 'removeAttribute("disabled")' in code
    assert 'setAttribute("disabled", "")' in code
    # Still no selector built by concatenating a value into a string.
    assert "querySelector('[" not in code
    assert 'querySelector("[' not in code


def test_every_method_field_is_declared_on_both_strategies_routes():
    """**THE DEFECT THIS TEST EXISTS FOR WAS LIVE.**

    The Strategies form posts to the WORKSPACE route, `/models/{id}/strategies`.
    Starlette drops a query parameter the signature does not declare, and the
    delegate then applies its own default -- so a field declared on one and not
    the other does not fail, it silently substitutes.

    `cvar_confidence` shipped in Part 3 declared only on the legacy route. The
    reader typed 99, the screen solved at 95, the field re-rendered as 95, and
    the result was labelled "CVaR at 0.95". Part 3's own tests missed it
    because they exercise the legacy path, which declares it.
    """
    import inspect

    from ramos.api.models import ws_strategies
    from ramos.api.optimizer import FORM_FIELD, strategies_screen

    workspace = set(inspect.signature(ws_strategies).parameters)
    legacy = set(inspect.signature(strategies_screen).parameters)
    for field in FORM_FIELD.values():
        assert field in legacy, field
        assert field in workspace, f"{field} is dropped by the workspace route"


def test_the_workspace_route_forwards_what_it_declares():
    """Declaring a parameter and not passing it on is the same silence."""
    import inspect

    from ramos.api.models import ws_strategies
    from ramos.api.optimizer import FORM_FIELD

    source = inspect.getsource(ws_strategies)
    body = source.split("optimizer.strategies_screen(", 1)[1]
    for field in FORM_FIELD.values():
        assert f"{field}={field}" in body, field


def test_the_json_route_accepts_every_method_parameter():
    """The two surfaces must offer the same objectives.

    `cvar_confidence` was missing here too, so every CVaR request over JSON was
    refused for want of a parameter the caller had no way to send.
    """
    import inspect

    from ramos.api.optimizer import FORM_FIELD, optimize_json

    names = set(inspect.signature(optimize_json).parameters)
    for field in FORM_FIELD.values():
        assert field in names, field


# ======================= FAILURES THAT MUST NOT LOOK LIKE SUCCESS
#
# Three defects that every ordinary case is blind to, because in an ordinary
# case the solver converges, the projection holds the floor, and the rate curve
# is flat. Each is reached here by injecting the failure rather than hoping for
# it -- which is the only way a guard against it can be shown to work.


def test_the_sortino_ratio_depends_on_the_SHAPE_of_the_rate_curve():
    """Two curves with the same average and different shapes are not the same
    input, and `sortino_of` must not treat them as one.

    Asserted on the primitive rather than on a proposal. At the engine level
    the optimum for this book is a CORNER -- a tiny change in the discount
    rate cannot move it -- so a weights comparison there would pass for an
    implementation that ignored the curve entirely. The wiring is tested
    separately, below.
    """
    n = 400
    rate = annual_to_daily(0.02, TDY)
    flat = [rate] * n
    # Built in DAILY space so the two means are equal by construction.
    # Tilting in ANNUAL space does not work: `annual_to_daily` is geometric,
    # so averaging two annual rates and averaging their daily images differ --
    # measured, 1.47x apart -- and the comparison would then be between two
    # curves of different LEVEL rather than different shape.
    tilted = [0.0 if t < n // 2 else 2.0 * rate for t in range(n)]
    assert math.fsum(tilted) / n == pytest.approx(
        math.fsum(flat) / n, rel=1e-12
    ), "the two curves must share an average, or this proves nothing"

    path = _cycle([0.004, -0.003, 0.006, -0.002, 0.005, -0.004], n)
    on_flat = solver.sortino_of(path, flat, TDY)
    on_tilted = solver.sortino_of(path, tilted, TDY)
    assert on_flat is not None and on_tilted is not None
    assert on_flat != pytest.approx(on_tilted, rel=1e-9), (on_flat, on_tilted)


def test_the_engine_hands_sortino_the_per_day_series_from_the_context(
    monkeypatch,
):
    """**THE WIRING, spied on directly.**

    The defect this guards is narrow and invisible from the outside: the
    engine passing `[mean_annual_rate / 252] * n` instead of the stored curve.
    Against a flat curve those two differ in the ninth decimal and the answer
    does not move, so no comparison of weights or of readings can see it --
    and a reconciliation test cannot either, because the READING discounts by
    the true series whatever the solver was given.

    What can be checked is what the solver was handed. An arithmetic
    `rate / 252` is not `annual_to_daily(rate, 252)`, and a constant series is
    not a curve.
    """
    from ramos.optimize import solver as solver_module

    seen: dict[str, object] = {}
    real = solver_module.maximum_sortino

    def spy(columns, box, daily_risk_free, periods, **kw):
        seen["rates"] = list(daily_risk_free)
        seen["periods"] = periods
        return real(columns, box, daily_risk_free, periods, **kw)

    monkeypatch.setattr(solver_module, "maximum_sortino", spy)

    n = 400
    curve = [
        annual_to_daily(0.01 if t < n // 2 else 0.05, TDY) for t in range(n)
    ]
    p = _run(Objective.MAX_SORTINO, daily_risk_free=curve)
    assert p.status is OptimizationStatus.OK, p.message

    assert seen["rates"] == pytest.approx(curve, abs=0.0), (
        "the solver must receive the context's own per-day series"
    )
    assert seen["periods"] == TDY
    # And it must not have been handed a flat substitute built from the mean.
    assert len(set(seen["rates"])) > 1, "the curve was flattened"


def test_a_solver_that_does_not_converge_is_refused_not_reported_as_ok(
    monkeypatch,
):
    """**Injected, because every real case here converges.**

    `_descend` reports `converged=True` when one backtracking line search
    merely fails, and the subgradient search reports a stall. Neither is proof
    of optimality for a non-convex objective, which is why all seven Part 4
    objectives refuse rather than warn. A guard that no test has ever reached
    is a guard nobody knows works.
    """
    from ramos.optimize import solver as solver_module

    real = solver_module.minimum_max_drawdown

    def never_settles(*args, **kwargs):
        out = real(*args, **kwargs)
        return solver.Solution(out.weights, out.iterations, False, out.objective)

    monkeypatch.setattr(solver_module, "minimum_max_drawdown", never_settles)
    p = _run(Objective.MIN_MAX_DRAWDOWN)
    assert p.status is OptimizationStatus.SOLVER_FAILED, p.status
    assert not p.allocations
    assert "did not settle" in p.message


def test_a_solver_that_misses_its_return_floor_is_refused(monkeypatch):
    """**THE LAST LINE, and the reason a non-convex "subject to" is safe.**

    `project_with_floor` keeps the floor true at every iterate, so in practice
    the post-solve check never fires -- and a check that never fires is one a
    refactor can delete without any test noticing. Injecting a solver that
    ignores its floor proves the engine still refuses the result rather than
    presenting a portfolio that misses the constraint it was built around.
    """
    from ramos.optimize import solver as solver_module

    real = solver_module.minimum_max_drawdown

    def ignores_the_floor(columns, box, *, expected=None, target=None):
        # The unconstrained answer: lowest drawdown, no floor honoured. The
        # real function is captured BEFORE the patch, or this calls itself.
        return real(columns, box)

    monkeypatch.setattr(
        solver_module, "minimum_max_drawdown", ignores_the_floor
    )
    p = _run(
        Objective.MIN_MAX_DRAWDOWN, parameters={"min_expected_return": 0.11}
    )
    assert p.status is OptimizationStatus.INFEASIBLE, p.status
    assert not p.allocations
    assert "below the" in p.message


def test_a_solver_that_breaches_a_ceiling_is_refused(monkeypatch):
    """The same last line, on the other side of the trade-off."""
    from ramos.optimize import solver as solver_module

    def ignores_the_cap(columns, box, confidence, expected, cap):
        # The highest-return corner, whatever its tail looks like.
        weights = solver_module._max_return(box, expected)
        return (
            solver.Solution(tuple(weights), 0, True, 0.0),
            solver_module.MIN_CVAR_TAIL + 5,
        )

    monkeypatch.setattr(
        solver_module, "maximum_return_at_cvar", ignores_the_cap
    )
    p = _run(
        Objective.MAX_RETURN_AT_CVAR,
        parameters={"cvar_confidence": 0.95, "max_cvar": 0.001},
    )
    assert p.status is OptimizationStatus.INFEASIBLE, p.status
    assert not p.allocations
    assert "above the" in p.message


# =============== THE VALIDATION LAYER, WHICH THE ENGINE TESTS DO NOT REACH
#
# `_run` calls `engine.optimize` directly, so `request.validate` -- the layer
# the screen and the pipeline actually go through -- is exercised by none of
# the tests above. A mutation removing its generalised ceiling check therefore
# survived the entire suite: the engine's own copy still refused, so nothing
# failed, and the request layer was left unguarded with no test able to see it.
#
# Two independent checks is the design (the engine answers direct callers
# too). Testing only one of them is not.


def _request(objective: Objective, **parameters):
    from ramos.optimize.request import OptimizationRequest

    return OptimizationRequest(
        objective=objective,
        portfolio_id="p1",
        expected=MU,
        risk_free_rate=0.02,
        parameters=parameters,
    )


def _fatal(diagnostics):
    from ramos.optimize.context import SEVERITY_FATAL

    return [d for d in diagnostics if d.severity == SEVERITY_FATAL]


@pytest.mark.parametrize(
    "objective,parameters,word",
    [
        (Objective.MAX_RETURN, {"max_volatility": 0.0}, "maximum volatility"),
        (
            Objective.MAX_RETURN_AT_CVAR,
            {"cvar_confidence": 0.95, "max_cvar": 0.0},
            "maximum daily CVaR",
        ),
        (
            Objective.MAX_RETURN_AT_TRACKING_ERROR,
            {"max_tracking_error": 0.0},
            "maximum annual tracking error",
        ),
    ],
)
def test_validate_refuses_a_ceiling_of_zero_by_name(objective, parameters, word):
    from ramos.optimize.request import validate

    bad = _fatal(validate(_request(objective, **parameters)))
    assert bad, (objective, "a zero ceiling must be refused at the request")
    assert any(word in d.message and "above zero" in d.message for d in bad), [
        d.message for d in bad
    ]


def test_validate_accepts_the_same_ceilings_when_they_are_positive():
    """The guard must refuse zero without refusing every ceiling."""
    from ramos.optimize.request import validate

    for objective, parameters in (
        (Objective.MAX_RETURN, {"max_volatility": 0.20}),
        (
            Objective.MAX_RETURN_AT_CVAR,
            {"cvar_confidence": 0.95, "max_cvar": 0.03},
        ),
        (
            Objective.MAX_RETURN_AT_TRACKING_ERROR,
            {"max_tracking_error": 0.05},
        ),
    ):
        assert not _fatal(validate(_request(objective, **parameters))), objective


def test_validate_refuses_an_unsupported_parameter_by_name():
    from ramos.optimize.request import validate

    bad = _fatal(
        _ := validate(_request(Objective.MAX_OMEGA, omega_threshold=0.04,
                               cvar_confidence=0.95))
    )
    assert any("cvar_confidence" in d.message for d in bad), [
        d.message for d in bad
    ]


def test_validate_requires_each_objectives_own_parameters():
    from ramos.optimize.request import validate
    from ramos.optimize.request import REQUIRED_PARAMETERS

    for o in Objective:
        if not REQUIRED_PARAMETERS.get(o):
            continue
        bad = _fatal(validate(_request(o)))
        assert bad, o
        assert any(
            d.code == "parameter_required" for d in bad
        ), (o, [d.code for d in bad])


# ============ THE TRACKING-ERROR CATALOG, RECONCILED AGAINST THE ROADMAP
#
# The roadmap tracking-error family is Minimize Tracking Error, Maximize
# Information Ratio, and Maximize Excess Return subject to a ceiling. An
# earlier draft of Part 4 shipped `min_tracking_error_at_return` in the
# information-ratio slot on the grounds that both are benchmark-relative.
# They are not the same optimization, and these tests are what tells them
# apart.


def test_the_catalog_groups_are_five_three_three_four():
    """The roadmap own arithmetic, asserted as data.

    Carried by `Objective.family` rather than by the prefix on a display
    label, because a relabel must not be able to move an objective between
    families silently.
    """
    from collections import Counter

    from ramos.optimize.types import (
        FAMILY_CVAR,
        FAMILY_MEAN_VARIANCE,
        FAMILY_NONLINEAR,
        FAMILY_TRACKING_ERROR,
    )

    counts = Counter(o.family for o in Objective)
    assert counts[FAMILY_MEAN_VARIANCE] == 5
    assert counts[FAMILY_CVAR] == 3
    assert counts[FAMILY_TRACKING_ERROR] == 3
    assert counts[FAMILY_NONLINEAR] == 4
    assert sum(counts.values()) == 15


def test_the_tracking_error_family_is_the_three_the_roadmap_names():
    from ramos.optimize.types import FAMILY_TRACKING_ERROR

    family = {o for o in Objective if o.family == FAMILY_TRACKING_ERROR}
    assert family == {
        Objective.MIN_TRACKING_ERROR,
        Objective.MAX_INFORMATION_RATIO,
        Objective.MAX_RETURN_AT_TRACKING_ERROR,
    }
    menus = {o.menu for o in family}
    assert "Tracking Error - Minimize Tracking Error" in menus
    assert "Tracking Error - Maximize Information Ratio" in menus
    assert "Tracking Error - Maximize Excess Return subject to ..." in menus


def test_no_objective_minimises_tracking_error_subject_to_a_return_floor():
    """That formulation is not one of the fifteen, and must not reappear.

    The solver function is retained -- `maximum_information_ratio` sweeps the
    frontier it generates -- but it is a PRIMITIVE, not a catalog objective.
    """
    assert not hasattr(Objective, "MIN_TRACKING_ERROR_AT_RETURN")
    assert "min_tracking_error_at_return" not in {o.value for o in Objective}
    assert callable(solver.minimum_tracking_error_at_return)


def test_the_information_ratio_optimum_is_not_the_min_te_at_return_answer():
    """**THE SUBSTITUTION TEST.**

    Minimising tracking error subject to a return floor traces the active
    frontier; the information-ratio optimum is the TANGENCY point on it. They
    coincide only at the one floor that happens to be the tangency return,
    which a reader has no way to name in advance.

    The half that actually matters is the second assertion: the IR answer must
    SCORE better on the information ratio than the floored one. A substitution
    between the two fails that even when the weights happen to be close.
    """
    from ramos.comparison.relative import active_returns, information_ratio

    cols = _columns(300)
    matrix = [cols["WILD"], cols["CALM"]]
    bench = _bench(300)
    box = _box(2)
    mu = [MU.values["WILD"], MU.values["CALM"]]

    best = solver.maximum_information_ratio(matrix, bench, box, mu, TDY)
    floored = solver.minimum_tracking_error_at_return(
        matrix, bench, box, mu, 0.05
    )

    def ir(weights):
        return information_ratio(
            active_returns(solver.portfolio_path(weights, matrix), bench), TDY
        )

    assert best.converged
    assert ir(best.weights) is not None
    assert ir(floored.weights) is not None
    assert ir(best.weights) >= ir(floored.weights) - 1e-12
    assert list(best.weights) != pytest.approx(
        list(floored.weights), abs=1e-4
    ), "the two objectives must not return the same portfolio here"


def test_the_information_ratio_reading_is_the_canonical_one():
    """ONE definition, shared with the Benchmarks screen.

    **This test alone cannot detect a wrong dispatch, and that is why the next
    one exists.** An `ObjectiveReading` is a function of the weights that came
    back, so recomputing it from those same weights agrees with ANY weights --
    including a different objective's. It pins the reading, not the choice.
    """
    from ramos.comparison.relative import active_returns, information_ratio

    p = _run(Objective.MAX_INFORMATION_RATIO)
    assert p.status is OptimizationStatus.OK, p.message
    cols = _columns()
    weights = [
        next(a.proposed_weight for a in p.allocations if a.ticker == t)
        for t in ("WILD", "CALM")
    ]
    path = solver.portfolio_path(weights, [cols["WILD"], cols["CALM"]])
    expected = information_ratio(active_returns(path, _bench()), TDY)
    assert p.objective_reading.label == "Information ratio"
    assert p.objective_reading.basis == "ratio"
    assert p.objective_reading.proposed == pytest.approx(expected, rel=1e-12)


def test_the_engine_dispatches_information_ratio_to_its_own_solver():
    """**THE DISPATCH, which a reading comparison cannot see.**

    Swapping `maximum_information_ratio` for
    `minimum_tracking_error_at_return` in the engine returns a feasible,
    benchmark-relative, plausible portfolio under the information-ratio label,
    with a correctly computed information ratio printed beside it. Only the
    SCORE and the WEIGHTS can tell them apart.
    """
    from ramos.comparison.relative import active_returns, information_ratio

    cols = _columns()
    matrix = [cols["WILD"], cols["CALM"]]
    bench = _bench()
    mu = [MU.values["WILD"], MU.values["CALM"]]

    p = _run(Objective.MAX_INFORMATION_RATIO)
    assert p.status is OptimizationStatus.OK, p.message
    got = [
        next(a.proposed_weight for a in p.allocations if a.ticker == t)
        for t in ("WILD", "CALM")
    ]

    direct = solver.maximum_information_ratio(matrix, bench, _box(2), mu, TDY)
    assert got == pytest.approx(list(direct.weights), abs=1e-6)

    def ir(weights):
        return information_ratio(
            active_returns(solver.portfolio_path(weights, matrix), bench), TDY
        )

    # And it must SCORE better than the formulation it is often confused with.
    floored = solver.minimum_tracking_error_at_return(
        matrix, bench, _box(2), mu, 0.05
    )
    assert ir(got) is not None and ir(floored.weights) is not None
    assert ir(got) > ir(floored.weights), (ir(got), ir(floored.weights))


def test_the_engine_dispatches_each_objective_to_a_distinct_answer():
    """A sweep version of the above, over every matrix-reading objective.

    Each objective's engine answer must match the solver that objective names.
    One table, so a dispatch swapped between any two of them fails here rather
    than only where somebody thought to look.
    """
    cols = _columns()
    matrix = [cols["WILD"], cols["CALM"]]
    bench = _bench()
    rates = _daily_rf()
    mu = [MU.values["WILD"], MU.values["CALM"]]
    box = _box(2)

    direct = {
        Objective.MIN_CVAR: lambda: solver.minimum_cvar(matrix, box, 0.95)[0],
        Objective.MAX_GROWTH: lambda: solver.maximum_growth(matrix, box),
        Objective.MIN_TRACKING_ERROR: lambda: solver.minimum_tracking_error(
            matrix, bench, box
        ),
        Objective.MAX_INFORMATION_RATIO: lambda: solver.maximum_information_ratio(
            matrix, bench, box, mu, TDY
        ),
        Objective.MAX_OMEGA: lambda: solver.maximum_omega(
            matrix, box, annual_to_daily(0.02, TDY)
        ),
        Objective.MIN_MAX_DRAWDOWN: lambda: solver.minimum_max_drawdown(
            matrix, box, expected=mu, target=0.05
        ),
        Objective.MAX_SORTINO: lambda: solver.maximum_sortino(
            matrix, box, rates, TDY, expected=mu, target=0.05
        ),
    }
    for objective, build in direct.items():
        p = _run(objective)
        assert p.status is OptimizationStatus.OK, (objective, p.message)
        got = [
            next(a.proposed_weight for a in p.allocations if a.ticker == t)
            for t in ("WILD", "CALM")
        ]
        want = [
            0.0 if abs(w) < 5e-5 else w for w in build().weights
        ]
        assert got == pytest.approx(want, abs=1e-6), objective


def test_relative_metrics_uses_the_same_information_ratio_function():
    """The screen and the optimizer must not keep two copies.

    `relative_metrics` computed its own inline ratio until Part 4 extracted
    it; this pins the delegation, so the figure on a proposal and the figure
    on the Benchmarks screen cannot drift apart.
    """
    import inspect

    from ramos.comparison import relative

    body = inspect.getsource(relative.relative_metrics)
    assert "information_ratio(active, periods)" in body


def test_a_perfect_replica_has_no_information_ratio():
    """Zero tracking error is undefined, not enormous.

    For an OPTIMIZER this matters more than for a screen: an epsilon in the
    denominator would make a ratio of about 1e8 the thing being maximised, and
    the answer would be whichever portfolio tracks most exactly.
    """
    from ramos.comparison.relative import information_ratio

    assert information_ratio([0.0, 0.0, 0.0, 0.0], TDY) is None

    bench = _bench(300)
    one = solver.Box(lower=(1.0,), upper=(1.0,), total=1.0)
    out = solver.maximum_information_ratio([bench], bench, one, [0.05], TDY)
    assert not out.converged
    assert not math.isfinite(out.objective)


def test_maximum_excess_return_is_equivalent_to_maximum_return_under_the_cap():
    """**THE EQUIVALENCE, demonstrated rather than assumed.**

    The objective is named Maximize Excess Return. The solver maximises the
    plain expected return, because the benchmark own expected return is a
    constant with respect to the weights, so the two have the same argmax over
    the same feasible set. That holds only if the benchmark and the window are
    genuinely fixed across the comparison -- so this ranks every portfolio on
    a grid both ways and requires the orders to agree.
    """
    cols = _columns(300)
    bench = _bench(300)
    mu = [MU.values["WILD"], MU.values["CALM"]]
    reference = sum(bench) / len(bench) * TDY

    grid = [[i / 20.0, 1.0 - i / 20.0] for i in range(21)]
    by_total = sorted(grid, key=lambda w: solver.expected_of(w, mu))
    by_excess = sorted(
        grid, key=lambda w: solver.expected_of(w, mu) - reference
    )
    assert by_total == by_excess, "a constant shift must not reorder anything"


def test_the_excess_return_reading_subtracts_the_benchmark():
    """The figure shown must be the quantity the objective is named for.

    Reporting the un-netted expected return under a heading saying Excess
    Return would overstate every result by the benchmark own return, which on
    this fixture is not a rounding difference.
    """
    from ramos.analytics.stats import annualize_return

    p = _run(
        Objective.MAX_RETURN_AT_TRACKING_ERROR,
        parameters={"max_tracking_error": 0.25},
    )
    assert p.status is OptimizationStatus.OK, p.message
    assert p.objective_reading.label == "Excess return"

    cols = _columns()
    weights = [
        next(a.proposed_weight for a in p.allocations if a.ticker == t)
        for t in ("WILD", "CALM")
    ]
    path = solver.portfolio_path(weights, [cols["WILD"], cols["CALM"]])
    bench = _bench()
    expected = annualize_return(
        math.fsum(path) / len(path), TDY
    ) - annualize_return(math.fsum(bench) / len(bench), TDY)

    assert p.objective_reading.proposed == pytest.approx(expected, rel=1e-12)
    assert p.objective_reading.proposed != pytest.approx(
        p.proposed_expected_return, rel=1e-6
    )


def test_the_excess_return_objective_still_honours_its_ceiling():
    from ramos.comparison.relative import active_returns, tracking_error

    p = _run(
        Objective.MAX_RETURN_AT_TRACKING_ERROR,
        parameters={"max_tracking_error": 0.08},
    )
    assert p.status is OptimizationStatus.OK, p.message
    cols = _columns()
    weights = [
        next(a.proposed_weight for a in p.allocations if a.ticker == t)
        for t in ("WILD", "CALM")
    ]
    path = solver.portfolio_path(weights, [cols["WILD"], cols["CALM"]])
    reached = tracking_error(active_returns(path, _bench()), TDY)
    assert reached <= 0.08 + 1e-6, reached


def test_information_ratio_takes_no_method_parameter():
    from ramos.optimize.request import PARAMETER_SUPPORT, REQUIRED_PARAMETERS

    assert PARAMETER_SUPPORT[Objective.MAX_INFORMATION_RATIO] == frozenset()
    assert not REQUIRED_PARAMETERS.get(Objective.MAX_INFORMATION_RATIO)
    p = _run(
        Objective.MAX_INFORMATION_RATIO,
        parameters={"min_expected_return": 0.05},
    )
    assert p.status is OptimizationStatus.INFEASIBLE
    assert "min_expected_return" in p.message


# =============================== THE GATE 2 BLOCKERS, PINNED
#
# Three defects found by post-implementation review and by none of the
# ninety-eight tests before them. Each is here because the class of mistake
# recurs, not because the instance was interesting.


def test_a_search_that_meets_an_undefined_region_never_returns_its_start():
    """**B1. The worst defect in Part 4, and it was mine.**

    `_subgradient_search` advanced its iterate to the trial point whatever the
    value came back as, gating only `best`. One step into a region where the
    objective is undefined made `subgradient` return `None`, which became a
    ZERO gradient, which meant the iterate never moved again -- and four
    hundred motionless iterations are four hundred stalls, so the function
    returned `converged=True` with `best` still at the starting portfolio.
    The initial guess presented as the optimum, which is the one outcome this
    package forbids.

    It needed no exotic data. A holding that never falls below the Omega
    threshold is a short-duration bond fund, and a review measured the failure
    on 105 of 300 random books.
    """
    n = 250
    # A column that never falls below zero: Omega is undefined wherever the
    # portfolio concentrates in it.
    steady = [0.00012] * n
    swings = [
        0.02 if t % 3 == 0 else (-0.015 if t % 3 == 1 else 0.004)
        for t in range(n)
    ]
    box = _box(2)
    start = [round(w, 9) for w in box.start()]

    out = solver.maximum_omega([steady, swings], box, 0.0)
    got = [round(w, 9) for w in out.weights]

    if got == start:
        assert not out.converged, (
            "the starting portfolio was returned as the optimum"
        )


def test_a_thin_shortfall_count_is_refused_rather_than_maximised():
    """**B2.** The degenerate guards fired only at EXACTLY zero.

    A single observation a hair below the threshold gives a denominator of
    about 1e-12 and a finite Omega of about 1e5 -- larger than any honest
    answer, so a maximiser climbs straight at it. A review measured Omega at
    94,139 and Sortino at 105,850 on ordinary books.

    The floor is on the COUNT, which is the same argument `MIN_CVAR_TAIL`
    already makes: an average of fewer than ten observations describes which
    days fell below the line rather than the distribution beneath it.
    """
    n = 250
    # Exactly three sessions below zero, far too few to divide by.
    thin = [(-0.02 if t in (10, 90, 200) else 0.003) for t in range(n)]
    assert solver.shortfalls_below(thin, 0.0) == 3

    # The PRIMITIVE still reports it -- a screen showing one portfolio may.
    assert solver.omega_of(thin, 0.0) is not None

    # The SEARCH must not be able to choose it.
    box = solver.Box(lower=(1.0,), upper=(1.0,), total=1.0)
    out = solver.maximum_omega([thin], box, 0.0)
    assert not out.converged or not math.isfinite(out.objective), (
        "a three-shortfall denominator was accepted as an optimum"
    )


def test_the_shortfall_floor_gates_the_search_and_not_the_reading():
    """The floor belongs to the maximiser, not to the primitive.

    Putting it in `omega_of` was tried first and was wrong twice: it made the
    ratio untestable on a hand-computable four-observation series, and it
    blanked the figure on the card for a portfolio whose Omega is perfectly
    reportable. A screen shows one portfolio; a search ranks every portfolio.
    Only the second needs the floor.
    """
    short = [0.03, -0.01, 0.02, -0.04]
    assert solver.shortfalls_below(short, 0.0) == 2
    assert solver.omega_of(short, 0.0) == pytest.approx(0.05 / 0.05)
    assert solver.sortino_of([0.02, -0.01, 0.03, -0.02], [0.0] * 4, TDY) is not None


def test_the_pipeline_hands_the_engine_the_daily_risk_free_curve(monkeypatch):
    """**B3. Maximum Sortino was dead in production.**

    `propose_in_context` passed `benchmark=` and not `daily_risk_free=`, so
    the engine's own gate -- correct in itself -- fired on every run and said
    "no curve is stored for this window" on workspaces that had one. The
    objective could not succeed through the screen or the JSON route.

    Every Sortino test called `engine.optimize` DIRECTLY and injected the
    series itself, so the suite was structurally incapable of seeing it. The
    same shape as the `ws_strategies` defect one layer up: declared at one
    boundary, never threaded at the next.

    Asserted on the call rather than on a rendered page, because the defect is
    in the wiring and a page test would need a database and a conditioned
    book to reach it.
    """
    import inspect

    from ramos.pipeline import optimize as pipeline

    source = inspect.getsource(pipeline.propose_in_context)
    call = source.split("engine.optimize(", 1)[1]
    assert "daily_risk_free=" in call, (
        "propose_in_context must pass the context's own rate curve"
    )
    assert "context.risk_free.daily" in call


def test_every_engine_input_the_objectives_need_is_threaded_by_the_pipeline():
    """A general version of B3, so the next one fails here too.

    Each `needs_*` gate names an input the engine refuses without. Every one
    of them must therefore be reachable from `propose_in_context`, or the
    objective that needs it cannot run at all.
    """
    import inspect

    from ramos.pipeline import optimize as pipeline

    call = inspect.getsource(pipeline.propose_in_context).split(
        "engine.optimize(", 1
    )[1]
    needed = {
        "expected": any(o.needs_expected_returns for o in Objective),
        "risk_free_rate": any(o.needs_risk_free for o in Objective),
        "daily_risk_free": any(o.needs_daily_risk_free for o in Objective),
        "benchmark": any(o.needs_benchmark for o in Objective),
        "parameters": True,
    }
    for name, required in needed.items():
        if required:
            assert f"{name}=" in call, name
