"""RC16 Part 6: the frontier laboratory, and the sweep underneath it.

Pure. No database, no network, no fixtures from the workspace -- every book
here is built in this file from a deterministic generator, so a test that fails
says something about the solver rather than about whichever portfolio was most
recently touched.

**Each case is here because something went wrong, and most of them went wrong
in review rather than in theory.** The headline one: the sweep replaced a
per-target bisection with a lambda ladder plus false position, and a first
version accepted any point whose return had REACHED its target. A portfolio
further along the curve reaches it trivially -- measured against
`minimum_volatility_at_return`, up to 2.78 percentage points more volatile at
the same target, 48% of the frontier's whole span. Every point was feasible and
the curve through them was not the efficient frontier.

So `test_the_sweep_agrees_with_the_reference_solver` and
`test_no_point_overshoots_its_target` are the two that matter most, and the
second is the one that fails if that defect ever comes back.
"""

from __future__ import annotations

import math
from datetime import date, timedelta

import pytest

from ramos import palette
from ramos.api import frontier_ui
from ramos.optimize import frontier as frontier_engine
from ramos.optimize import lab as lab_engine
from ramos.optimize import solver
from ramos.optimize.types import (
    Constraints,
    ExpectedReturns,
    OptimizationStatus,
    ReturnSource,
)
from ramos.risk.matrix import covariance_matrix
from ramos.risk.types import (
    MatrixStatus,
    MatrixValidity,
    RiskConventions,
    RiskState,
)

#: Small, so the whole module stays quick. The invariants under test are not
#: functions of the universe size, and a hundred-target sweep on a wide book is
#: tens of seconds of pure-Python descent.
POINTS = 20


def _columns(count: int, sessions: int = 320, seed: int = 2):
    """Deterministic, uncorrelated-ish return columns of differing volatility.

    Sine waves at incommensurate frequencies rather than a random generator:
    the point is that a failure is reproducible from the file, and that the
    covariance is genuinely non-degenerate without anybody having to pin a
    seed implementation.
    """
    tickers = tuple(f"S{i:02d}" for i in range(count))
    return tickers, {
        t: tuple(
            0.0002 * (k + 1) + 0.003 * (k + 1) * math.sin((i + 1) * (k + seed) * 0.61)
            for i in range(sessions)
        )
        for k, t in enumerate(tickers)
    }


def _state(count: int = 6, sessions: int = 320, seed: int = 2) -> RiskState:
    tickers, columns = _columns(count, sessions, seed)
    return RiskState(
        tickers=tickers,
        days=tuple(date(2024, 1, 1) + timedelta(days=i) for i in range(sessions)),
        columns=columns,
        weights=tuple([1.0 / count] * count),
        covariance=covariance_matrix(columns, tickers, periods_per_year=252),
        validity=MatrixValidity(status=MatrixStatus.OK),
        conventions=RiskConventions(),
    )


def _expected(tickers) -> ExpectedReturns:
    return ExpectedReturns(
        values={t: 0.03 + 0.012 * k for k, t in enumerate(tickers)},
        source=ReturnSource.USER_SUPPLIED,
    )


def _pieces(count: int = 6, cap: float = 0.40):
    state = _state(count)
    rules = Constraints(max_weight=cap, min_weight=0.0, long_only=True)
    expected = _expected(state.tickers)
    annual = state.covariance.annualize()
    box = solver.Box(tuple([0.0] * count), tuple([cap] * count), 1.0)
    vector = expected.vector(state.tickers)
    return state, rules, expected, annual, box, vector


def _targets(box, vector, annual, n: int = POINTS):
    low = solver.expected_of(solver.minimum_variance(annual, box).weights, vector)
    high = solver.reachable_return(box, vector)
    return [low + (high - low) * i / (n - 1) for i in range(n)], low, high


def _volatility(weights, cells) -> float:
    return math.sqrt(max(0.0, solver.variance(list(weights), cells)))


# ===================================================== the sweep's mathematics


def test_the_sweep_agrees_with_the_reference_solver():
    """The sweep must answer what `minimum_volatility_at_return` answers.

    That function is the shipped, per-target solver two objectives already run
    on. The sweep exists only to avoid re-deriving its lambda bracket a hundred
    times; if the two disagree by anything a reader could see, the speed was
    bought with the answer.
    """
    _state_, _rules, _expected_, annual, box, vector = _pieces()
    targets, low, high = _targets(box, vector, annual)
    cells = [list(row) for row in annual.cells]
    span = high - low

    swept = solver.minimum_volatility_sweep(annual, box, vector, targets)
    compared = 0
    for target, (answer, message, _kind) in zip(targets, swept):
        assert answer is not None, (target, message)
        try:
            reference = solver.minimum_volatility_at_return(
                annual, box, vector, target
            )
        except solver.Infeasible:
            continue
        compared += 1
        excess = _volatility(answer.weights, cells) - _volatility(
            reference.weights, cells
        )
        # The sweep converges onto its target from above, so it may sit a hair
        # further along the curve. Never off it, and never by anything visible:
        # measured at 1.6e-04 of the span, against a bound an order of
        # magnitude looser so this pins the defect rather than the measurement.
        assert excess <= span * 1e-3, (target, excess, span)
    assert compared >= POINTS // 2, "nothing was actually compared"


def test_no_point_overshoots_its_target():
    """**Feasible is not optimal, and this is the test that says so.**

    The defect this pins: a point whose return clears the target but sits far
    beyond it is not the least volatile portfolio AT that target. Drawn, it is
    a point inside the frontier on a line labelled efficient -- and
    indistinguishable from a correct one, which is why it has to be caught
    here rather than looked for on screen.
    """
    for count, cap in ((5, 1.0), (6, 0.40), (9, 0.30)):
        _state_, _rules, _expected_, annual, box, vector = _pieces(count, cap)
        targets, low, high = _targets(box, vector, annual)
        tolerance = max(
            solver.FRONTIER_TOLERANCE, (high - low) * solver.SWEEP_PRECISION
        )
        for target, (answer, _m, _k) in zip(
            targets, solver.minimum_volatility_sweep(annual, box, vector, targets)
        ):
            if answer is None:
                continue
            reached = solver.expected_of(answer.weights, vector)
            assert reached >= target - solver.FRONTIER_TOLERANCE, (
                count, cap, target, reached,
            )
            assert reached - target <= tolerance, (
                count, cap, target, reached - target, tolerance,
            )


def test_an_unconverged_descent_is_never_returned_as_a_solved_point():
    """An unconverged descent has not reached the frontier at that lambda.

    So its return is not the frontier's return there: it cannot bracket the
    root, it cannot be the answer, and warm-starting from it carries the miss
    into the next solve -- which can then "converge" in one iteration at a
    point that is not on the curve. Found by a reviewer on a book shaped like
    a cash sleeve beside equity funds, which is the shape this firm holds.
    """
    _state_, _rules, _expected_, annual, box, vector = _pieces()
    targets, _low, _high = _targets(box, vector, annual)
    for answer, _message, _kind in solver.minimum_volatility_sweep(
        annual, box, vector, targets
    ):
        assert answer is None or answer.converged


def test_every_solved_point_satisfies_the_box_and_the_budget():
    _state_, _rules, _expected_, annual, box, vector = _pieces()
    targets, _low, _high = _targets(box, vector, annual)
    for answer, _m, _k in solver.minimum_volatility_sweep(
        annual, box, vector, targets
    ):
        if answer is None:
            continue
        assert abs(math.fsum(answer.weights) - box.total) < 1e-6
        for weight, lower, upper in zip(answer.weights, box.lower, box.upper):
            assert lower - 1e-9 <= weight <= upper + 1e-9


def test_a_refused_target_says_which_kind_of_refusal_it_was():
    """A failure and an absence are different claims.

    An unreachable target is a fact about the constraints; a search that did
    not settle is a fact about the solver. Collapsing both into INFEASIBLE
    tells a reader their constraints cannot reach a return that they can.
    """
    _state_, _rules, _expected_, annual, box, vector = _pieces()
    ceiling = solver.reachable_return(box, vector)
    beyond = [ceiling * 2.0]
    (answer, message, kind), = solver.minimum_volatility_sweep(
        annual, box, vector, beyond
    )
    assert answer is None
    assert kind == solver.OUTCOME_INFEASIBLE
    assert message


def test_the_sweep_does_not_depend_on_the_order_of_its_targets():
    """Every target is interpolated independently against one shared ladder.

    Worth pinning because the design this replaced carried a warm bracket from
    one target to the next, and was silently much slower -- and, if the bracket
    had ever been trusted rather than verified, wrong -- when the order was not
    what it assumed.
    """
    _state_, _rules, _expected_, annual, box, vector = _pieces()
    targets, _low, _high = _targets(box, vector, annual)
    forward = solver.minimum_volatility_sweep(annual, box, vector, targets)
    backward = solver.minimum_volatility_sweep(
        annual, box, vector, list(reversed(targets))
    )
    for i, (a, _m, _k) in enumerate(forward):
        b = backward[len(targets) - 1 - i][0]
        assert (a is None) == (b is None)
        if a is None or b is None:
            continue
        assert max(abs(x - y) for x, y in zip(a.weights, b.weights)) < 1e-9


# ================================================================ the result


def _lab(count: int = 6, cap: float = 0.40, rate: float | None = 0.02, **kw):
    state, rules, expected, _annual, _box, _vector = _pieces(count, cap)
    return lab_engine.build(
        state,
        rules,
        expected,
        points=POINTS,
        risk_free_rate=rate,
        provided_weights=list(state.weights),
        proposed_weights=kw.pop("proposed", list(state.weights)),
        context_hash="ctx",
        config_hash="cfg",
        **kw,
    )


def test_every_requested_target_keeps_its_own_row_and_number():
    """A gap in a frontier is a row saying why, never a shorter table.

    `numbered()` runs over the REQUESTED targets, so Portfolio #12 is the same
    portfolio in the chart, in a tooltip, in the transition map and in the
    table whether or not its neighbours solved. Numbering the solved subset
    instead would renumber the whole frontier the moment one point failed.
    """
    lab = _lab()
    assert lab.ok, lab.message
    assert lab.requested == POINTS
    assert len(lab.points) == POINTS
    assert [n for n, _p in lab.numbered()] == list(range(1, POINTS + 1))
    assert lab.solved == len(lab.frontier.drawn)
    assert lab.complete == (lab.solved == POINTS)

    html = frontier_ui.portfolios_table(lab)
    for number, _point in lab.numbered():
        assert f'id="fl-p{number}"' in html


def test_a_successful_frontier_is_every_one_of_its_portfolios():
    """**The exact-N invariant.** A frontier is all of its points or none.

    "97 solved, 3 refused" is not a hundred portfolios, and a curve drawn
    through the 97 carries gaps that nothing on the chart can show -- the
    Transition Map worst of all, where a missing column is a portfolio that
    does not exist and the composition either side of it is not continuous
    across it. So `frontier.build` refuses a curve it could not complete, and
    `lab.ok` therefore means exactly `lab.solved == lab.requested`.
    """
    lab = _lab()
    assert lab.ok, lab.message
    assert lab.solved == lab.requested == POINTS
    assert lab.complete
    assert all(p.ok for p in lab.points)
    assert len(lab.solved_columns()) == POINTS
    # Distinct portfolios, not duplicates padding a count.
    signatures = {
        tuple(round(w, 9) for w in point.weights)
        for _n, point in lab.solved_columns()
    }
    assert len(signatures) == POINTS, "a portfolio was repeated to reach the count"


def test_the_top_of_the_frontier_is_the_exact_reachable_maximum():
    """The high-return endpoint is a vertex of the box, and a penalised descent
    only arrives there as λ goes to infinity -- which is why a hundred-target
    sweep used to come back with ninety-seven, failing at the one end a reader
    most wants. `_max_return` answers it exactly, as a fractional knapsack."""
    _state_, _rules, _expected_, annual, box, vector = _pieces()
    targets, _low, high = _targets(box, vector, annual)
    swept = solver.minimum_volatility_sweep(annual, box, vector, targets)
    top = swept[-1][0]
    assert top is not None, swept[-1][1]
    assert abs(solver.expected_of(top.weights, vector) - high) < 1e-9
    assert abs(high - solver.reachable_return(box, vector)) < 1e-12


def test_a_frontier_with_one_unmeetable_point_refuses_as_a_whole():
    """**The counterexample, induced rather than hoped for.**

    An earlier version of this test ran a fixture that might or might not be
    solvable and accepted either outcome, so it could not fail: it asserted
    the invariant on the success branch and something weaker on the other,
    and a regression would have taken the branch that let it pass.

    A turnover limit measured against the provided book is reachable and
    deterministic -- points far from the book breach it however well the
    solver behaves -- so this forces real failures and pins what the frontier
    does with them. Remove the all-or-nothing rule in `frontier.build` and
    `curve.ok` becomes True with points still in it, and this fails.
    """
    state, _rules, expected, _annual, _box, _vector = _pieces()
    held = list(state.weights)
    curve = frontier_engine.build(
        state,
        Constraints(max_weight=0.40, long_only=True, turnover_limit=0.02),
        expected,
        points=POINTS,
        provided_weights=held,
    )
    assert not curve.ok, "a frontier nobody can reach must not report success"
    assert curve.points == (), "a refused frontier publishes nothing to draw"
    assert curve.message

    lab = lab_engine.build(
        state,
        Constraints(max_weight=0.40, long_only=True, turnover_limit=0.02),
        expected,
        points=POINTS,
        risk_free_rate=0.02,
        provided_weights=held,
    )
    # The laboratory adopts the curve's refusal rather than inventing a second
    # explanation, and renders no sections off a frontier that does not exist.
    assert not lab.ok
    assert lab.solved == 0
    assert lab.assets == ()
    assert lab.correlations == ()
    assert lab.message == curve.message


def test_a_sharpe_ratio_is_absent_without_a_risk_free_rate():
    """Never computed at an assumed zero. An excess return measured against a
    rate nobody supplied is not an excess return."""
    with_rate, without = _lab(rate=0.02), _lab(rate=None)
    assert all(a.sharpe is not None for a in with_rate.assets)
    assert all(a.sharpe is None for a in without.assets)
    for _n, point in without.solved_columns():
        assert without.sharpe_of(point) is None
    assert lab_engine.sharpe_of(0.08, 0.0, 0.02) is None, "degenerate denominator"
    assert lab_engine.sharpe_of(0.08, 0.12, None) is None, "no rate"


def test_an_undefined_correlation_is_never_rendered_as_a_zero():
    """A security that never moved gets a zero row, a zero column AND a zero
    diagonal from `correlation_matrix`, so read off the cell alone it is the
    best diversifier in the book. The grid must say undefined."""
    count = 5
    tickers, columns = _columns(count)
    dead = tickers[2]
    columns = dict(columns)
    columns[dead] = tuple([0.0] * len(columns[dead]))
    state = RiskState(
        tickers=tickers,
        days=tuple(date(2024, 1, 1) + timedelta(days=i) for i in range(320)),
        columns=columns,
        weights=tuple([1.0 / count] * count),
        covariance=covariance_matrix(columns, tickers, periods_per_year=252),
        validity=MatrixValidity(status=MatrixStatus.OK),
        conventions=RiskConventions(),
    )
    lab = lab_engine.build(
        state,
        Constraints(max_weight=1.0, long_only=True),
        _expected(tickers),
        points=POINTS,
        risk_free_rate=0.02,
        provided_weights=list(state.weights),
    )
    if not lab.ok:
        pytest.skip(f"this book has no frontier to describe: {lab.message}")

    flat = next(a for a in lab.assets if a.ticker == dead)
    assert not flat.measurable
    # And it must not plot at the origin, which is where a reader's eye goes
    # looking for a free lunch.
    assert flat.volatility is None
    assert flat.sharpe is None

    row = lab.assets.index(flat)
    assert all(v is None for v in lab.correlations[row])
    assert all(r[row] is None for r in lab.correlations)

    html = frontier_ui.correlations(lab)
    assert "undefined" in html
    assert 'data-unmeasurable="1"' in html


def test_a_security_keeps_its_colour_when_the_objective_changes():
    """Changing the objective changes the Optimized marker and nothing else.

    `_lab_order` ranks on the provided book and the solved frontier, and
    deliberately not on the proposal -- a colour that moved when the objective
    moved would make two readings of the same chart incomparable.
    """
    first = _lab()
    second = _lab(proposed=[0.9] + [0.02] * 5)
    assert {a.ticker: a.tone for a in first.assets} == {
        a.ticker: a.tone for a in second.assets
    }
    assert [a.index for a in first.assets] == [a.index for a in second.assets]
    tones = {a.tone for a in first.assets}
    assert len(tones) == len(first.assets), "two securities share a colour"
    assert all(t in palette.SECURITY_TONES for t in tones)


def test_the_chart_the_map_and_the_table_read_one_set_of_portfolios():
    """Portfolio #N is one portfolio everywhere on the page.

    Not asserted by comparing renderings -- that would pass on two surfaces
    that agree by coincidence -- but by requiring the weights each surface
    quotes to come from `lab.weight_of` on the same point.
    """
    lab = _lab()
    assert lab.ok, lab.message
    table = frontier_ui.portfolios_table(lab)
    figure = frontier_ui.frontier_figure(lab)
    number, point = lab.solved_columns()[0]
    for asset in lab.assets:
        weight = lab.weight_of(point, asset.ticker)
        assert weight is not None
        if weight > 0.001:
            from ramos.api import design as d

            assert d.pct(weight) in table
    note = frontier_ui._point_note(lab, number, point)
    assert f"Portfolio {number}" in note
    assert "Weights:" in note
    assert figure


def test_the_transition_map_places_a_column_at_its_own_number():
    """An unsolved target leaves a GAP, which is what the caption promises.

    Packing the solved columns side by side draws #11 touching #13 and the
    band reads as continuous across a portfolio that does not exist.
    """
    from ramos.api import charts

    assets = [{"ticker": "AAA", "tone": "var(--fund-1)"}]
    packed = charts.transition_chart(
        [
            {"number": 1, "weights": {"AAA": 1.0}, "cash": 0.0},
            {"number": 20, "weights": {"AAA": 1.0}, "cash": 0.0},
        ],
        assets,
        id="t",
        total_requested=20,
    )
    xs = [
        float(chunk.split('"')[0])
        for chunk in packed.split('<rect class="tr-band" x="')[1:]
    ]
    assert len(xs) == 2
    # Two columns twenty apart must not be adjacent.
    assert xs[1] - xs[0] > 100.0, xs


def test_a_frontier_that_cannot_be_built_takes_the_laboratory_with_it():
    """One refusal, not five empty sections.

    And the lab adopts the curve's own sentence rather than inventing a second
    explanation for one analysis.
    """
    state, rules, _expected_, _annual, _box, _vector = _pieces()
    lab = lab_engine.build(
        state, rules, None, points=POINTS, provided_weights=list(state.weights)
    )
    assert not lab.ok
    assert lab.status is OptimizationStatus.MISSING_EXPECTED_RETURNS
    assert lab.message
    assert lab.assets == ()
    assert lab.correlations == ()
    assert lab.solved == 0


def test_the_laboratory_reuses_the_curve_it_was_given():
    """`lab.frontier` IS the `Frontier`, not a second sweep.

    The chart, the transition map and the hundred-row table all read it, so
    two calls would be two chances for them to describe different portfolios.
    """
    lab = _lab()
    assert isinstance(lab.frontier, frontier_engine.Frontier)
    assert lab.frontier.context_hash == lab.context_hash == "ctx"
    assert lab.frontier.config_hash == lab.config_hash == "cfg"
    assert lab.risk_config_hash == lab.frontier.risk_config_hash
    assert lab.window_start == lab.frontier.window_start


def test_dust_left_by_the_post_solve_zeroing_is_not_reported_as_cash():
    """`frontier.build` zeroes weights below `MINIMUM_WEIGHT`, so a fully
    invested portfolio no longer sums to exactly one. Reported raw, that put
    "Cash 0.00%" -- and for a negative residue "-0.00%" -- in every row."""
    lab = _lab()
    for _n, point in lab.solved_columns():
        cash = lab.cash_of(point)
        assert cash is not None
        assert cash == 0.0 or abs(cash) >= lab_engine.CASH_DUST
