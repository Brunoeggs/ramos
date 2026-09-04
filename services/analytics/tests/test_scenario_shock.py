"""Direct shocks and correlated propagation. Pure, no database.

The arithmetic here is small enough to state by hand, so most of these tests name
the answer rather than deriving it — a test that recomputes the engine's formula
with the engine's own reasoning agrees with a bug as readily as with a fix.
"""

from __future__ import annotations

import itertools
import math

import pytest

from ramos.scenarios import (
    MINIMUM_MOVE,
    Evidence,
    MoveSource,
    PropagationModel,
    ScenarioDefinition,
    ScenarioKind,
    ScenarioStatus,
    SecurityShock,
    condition_estimate,
    portfolio_impact,
    run_shock,
    solve,
)
from tests.scenario_fixtures import independent, state


def shock(**kwargs) -> ScenarioDefinition:
    kwargs.setdefault("key", "t")
    kwargs.setdefault("name", "t")
    kwargs.setdefault("kind", ScenarioKind.IMMEDIATE_SHOCK)
    return ScenarioDefinition(**kwargs)


def run(definition, st):
    return run_shock(definition, st, portfolio_id="p")


# ============================================================ direct arithmetic


def test_the_worked_example_from_the_brief():
    """50% A, 50% B; A falls 20%, B is unmoved; the portfolio falls 10%."""
    result = run(shock(shocks=(SecurityShock("A", -0.20),)), independent(["A", "B"], [0.5, 0.5]))
    assert result.impact == pytest.approx(-0.10, abs=1e-15)
    assert result.evidence is Evidence.ASSUMED


def test_an_unshocked_holding_is_unchanged_rather_than_absent():
    """Zero and unknown are different, and the label carries which."""
    result = run(shock(shocks=(SecurityShock("A", -0.20),)), independent(["A", "B"], [0.5, 0.5]))
    by_ticker = {m.ticker: m for m in result.moves}
    assert by_ticker["A"].source is MoveSource.DIRECT
    assert by_ticker["B"].source is MoveSource.UNCHANGED
    assert by_ticker["B"].move == 0.0
    assert by_ticker["B"].contribution == 0.0


def test_a_short_position_gains_when_the_security_falls():
    """The sign is carried, not taken absolute. -50% short, security -20%, +10%."""
    result = run(
        shock(shocks=(SecurityShock("A", -0.20),)),
        independent(["A", "B"], [-0.5, 1.5]),
    )
    assert result.impact == pytest.approx(0.10, abs=1e-15)


def test_a_short_position_loses_without_limit_when_squeezed():
    """No ceiling on an upward move: +150% on a 50% short is -75%."""
    result = run(
        shock(shocks=(SecurityShock("A", 1.50),)),
        independent(["A", "B"], [-0.5, 1.5]),
    )
    assert result.impact == pytest.approx(-0.75, abs=1e-15)


def test_leverage_scales_the_impact():
    """A 200% position in a security that falls 10% costs 20%, not 10%."""
    result = run(
        shock(shocks=(SecurityShock("A", -0.10),)),
        independent(["A", "B"], [2.0, -1.0]),
    )
    assert result.impact == pytest.approx(-0.20, abs=1e-15)


def test_cash_does_not_move():
    """60% invested, 40% cash. A total wipeout of the invested half is -60%."""
    st = independent(["A", "B"], [0.3, 0.3])
    assert st.cash_weight == pytest.approx(0.4)
    result = run(
        shock(shocks=(SecurityShock("A", -1.0 + 1e-12), SecurityShock("B", -1.0 + 1e-12))),
        st,
    )
    assert result.impact == pytest.approx(-0.6, abs=1e-9)
    assert result.cash_weight == pytest.approx(0.4)


def test_several_shocks_add():
    result = run(
        shock(shocks=(SecurityShock("A", -0.20), SecurityShock("B", 0.10))),
        independent(["A", "B", "C"], [0.4, 0.4, 0.2]),
    )
    assert result.impact == pytest.approx(0.4 * -0.20 + 0.4 * 0.10, abs=1e-15)


def test_the_impacts_reconcile_to_the_portfolio_impact():
    result = run(
        shock(shocks=(SecurityShock("A", -0.33), SecurityShock("C", 0.21))),
        independent(["A", "B", "C"], [0.5, 0.3, 0.2]),
    )
    assert result.reconciled
    assert result.residual == pytest.approx(0.0, abs=1e-15)
    assert math.fsum(m.contribution for m in result.moves) == pytest.approx(
        result.impact, abs=1e-15
    )


def test_a_shock_naming_a_security_the_book_does_not_hold_is_reported():
    result = run(shock(shocks=(SecurityShock("ZZZZ", -0.20),)), independent(["A", "B"], [0.5, 0.5]))
    assert result.status is ScenarioStatus.AVAILABLE
    assert result.impact == 0.0
    assert "ZZZZ" in result.note
    assert "ZZZZ" in result.diagnostics.unavailable


# ================================================================== validation


@pytest.mark.parametrize(
    "move",
    [-1.0, -1.5, -2.0, float("nan"), float("inf"), float("-inf")],
)
def test_an_impossible_move_is_refused_by_name(move):
    result = run(shock(shocks=(SecurityShock("A", move),)), independent(["A", "B"], [0.5, 0.5]))
    assert result.status is ScenarioStatus.INVALID_SCENARIO
    assert result.impact is None
    assert result.note


def test_a_move_just_above_minus_one_hundred_percent_is_allowed():
    """A security going to nearly zero is a real event; exactly zero is not a price."""
    result = run(shock(shocks=(SecurityShock("A", -0.999999),)), independent(["A", "B"], [0.5, 0.5]))
    assert result.status is ScenarioStatus.AVAILABLE
    assert MINIMUM_MOVE == -1.0


def test_a_large_upward_move_is_not_capped():
    """A short squeeze is real. Capping at +100% would refuse the case that matters."""
    result = run(shock(shocks=(SecurityShock("A", 3.0),)), independent(["A", "B"], [0.5, 0.5]))
    assert result.status is ScenarioStatus.AVAILABLE
    assert result.impact == pytest.approx(1.5)


def test_a_scenario_that_moves_nothing_is_refused():
    result = run(shock(shocks=()), independent(["A", "B"], [0.5, 0.5]))
    assert result.status is ScenarioStatus.INVALID_SCENARIO


def test_the_same_security_cannot_be_shocked_twice():
    result = run(
        shock(shocks=(SecurityShock("A", -0.2), SecurityShock("A", -0.3))),
        independent(["A", "B"], [0.5, 0.5]),
    )
    assert result.status is ScenarioStatus.INVALID_SCENARIO
    assert "twice" in result.note


# ================================================================= propagation


def propagated(**kwargs):
    kwargs["propagation"] = PropagationModel.CONDITIONAL_COVARIANCE
    return shock(**kwargs)


def test_propagation_is_beta_not_correlation():
    """The defect this model exists to avoid.

    Two securities equally correlated with the shocked one but with different
    volatilities do not have the same response. Multiplying correlation by the
    shock would give both -16%; the regression coefficient gives -8% and -32%.
    """
    st = state(
        ["S", "LOW", "HIGH"],
        [0.34, 0.33, 0.33],
        [0.20, 0.10, 0.40],
        [[1.0, 0.6, 0.6], [0.6, 1.0, 0.0], [0.6, 0.0, 1.0]],
    )
    result = run(propagated(shocks=(SecurityShock("S", -0.20),)), st)
    moves = {m.ticker: m.move for m in result.moves}

    assert moves["LOW"] == pytest.approx(0.6 * (0.10 / 0.20) * -0.20, rel=1e-9)
    assert moves["HIGH"] == pytest.approx(0.6 * (0.40 / 0.20) * -0.20, rel=1e-9)
    # The naive answer, for contrast: both would be the correlation times the shock.
    naive = 0.6 * -0.20
    assert moves["LOW"] != pytest.approx(naive)
    assert moves["HIGH"] != pytest.approx(naive)
    assert abs(moves["HIGH"]) > abs(moves["LOW"])


def test_an_independent_security_does_not_move():
    st = state(
        ["S", "OTHER"],
        [0.5, 0.5],
        [0.20, 0.30],
        [[1.0, 0.0], [0.0, 1.0]],
    )
    result = run(propagated(shocks=(SecurityShock("S", -0.30),)), st)
    moves = {m.ticker: m.move for m in result.moves}
    assert moves["OTHER"] == pytest.approx(0.0, abs=1e-15)


def test_a_negatively_related_security_moves_the_other_way():
    st = state(
        ["S", "HEDGE"],
        [0.6, 0.4],
        [0.20, 0.20],
        [[1.0, -0.5], [-0.5, 1.0]],
    )
    result = run(propagated(shocks=(SecurityShock("S", -0.20),)), st)
    moves = {m.ticker: m.move for m in result.moves}
    assert moves["HEDGE"] > 0


def test_the_shocked_security_keeps_exactly_its_assumed_move():
    st = state(["S", "B"], [0.5, 0.5], [0.2, 0.3], [[1.0, 0.7], [0.7, 1.0]])
    result = run(propagated(shocks=(SecurityShock("S", -0.20),)), st)
    direct = next(m for m in result.moves if m.ticker == "S")
    assert direct.move == -0.20
    assert direct.source is MoveSource.DIRECT


def test_propagated_moves_are_labelled_as_modeled():
    st = state(["S", "B"], [0.5, 0.5], [0.2, 0.3], [[1.0, 0.7], [0.7, 1.0]])
    result = run(propagated(shocks=(SecurityShock("S", -0.20),)), st)
    assert result.evidence is Evidence.MODELED
    other = next(m for m in result.moves if m.ticker == "B")
    assert other.source is MoveSource.PROPAGATED


def test_direct_and_propagated_impact_split_and_sum():
    st = state(["S", "B"], [0.5, 0.5], [0.2, 0.3], [[1.0, 0.7], [0.7, 1.0]])
    result = run(propagated(shocks=(SecurityShock("S", -0.20),)), st)
    assert result.direct_impact + result.propagated_impact == pytest.approx(
        result.impact, abs=1e-15
    )


def test_multiple_shocks_are_order_independent():
    """Solved jointly, so there is no state to mutate between them."""
    st = state(
        ["A", "B", "C", "D"],
        [0.3, 0.3, 0.2, 0.2],
        [0.20, 0.30, 0.15, 0.25],
        [
            [1.0, 0.5, 0.3, -0.2],
            [0.5, 1.0, 0.4, 0.1],
            [0.3, 0.4, 1.0, 0.2],
            [-0.2, 0.1, 0.2, 1.0],
        ],
    )
    shocks = [
        SecurityShock("A", -0.20),
        SecurityShock("C", -0.10),
        SecurityShock("D", 0.05),
    ]
    seen = set()
    hashes = set()
    for order in itertools.permutations(shocks):
        result = run(propagated(shocks=tuple(order)), st)
        seen.add(tuple(round(m.move, 15) for m in result.moves))
        hashes.add(result.config_hash)
    assert len(seen) == 1, "propagation depends on the order the shocks were given"
    assert len(hashes) == 1, "the same scenario hashes differently by input order"


def test_periodic_and_annualized_covariance_give_the_same_propagation():
    """`Sigma_US Sigma_SS^-1` is scale-free, which removes a factor-of-252 trap."""
    sigmas = [0.20, 0.30]
    correlations = [[1.0, 0.6], [0.6, 1.0]]
    daily = state(["S", "B"], [0.5, 0.5], sigmas, correlations)
    annual = state(
        ["S", "B"],
        [0.5, 0.5],
        [s * math.sqrt(252) for s in sigmas],
        correlations,
    )
    a = run(propagated(shocks=(SecurityShock("S", -0.20),)), daily)
    b = run(propagated(shocks=(SecurityShock("S", -0.20),)), annual)
    assert a.impact == pytest.approx(b.impact, rel=1e-12)


# ================================================== singular and ill-conditioned


def test_perfectly_collinear_shocked_securities_are_refused():
    st = state(
        ["A", "TWIN", "C"],
        [0.4, 0.3, 0.3],
        [0.2, 0.2, 0.2],
        [[1.0, 1.0, 0.4], [1.0, 1.0, 0.4], [0.4, 0.4, 1.0]],
        check=False,
    )
    result = run(
        propagated(shocks=(SecurityShock("A", -0.2), SecurityShock("TWIN", -0.05))), st
    )
    assert result.status is ScenarioStatus.ILL_CONDITIONED
    assert result.impact is None


def test_a_security_that_never_moved_cannot_carry_a_shock():
    """A distinct refusal with a distinct sentence: no variance, not no direction."""
    st = state(
        ["A", "FLAT", "C"],
        [0.4, 0.3, 0.3],
        [0.20, 0.0, 0.20],
        [[1.0, 0.0, 0.4], [0.0, 1.0, 0.0], [0.4, 0.0, 1.0]],
        check=False,
    )
    result = run(propagated(shocks=(SecurityShock("FLAT", -0.20),)), st)
    assert result.status is ScenarioStatus.ILL_CONDITIONED
    assert "FLAT" in result.note
    assert "did not move" in result.note


def test_no_regularization_is_applied_to_a_singular_system():
    """The solver refuses rather than adding a ridge to make a number appear."""
    assert solve([[1.0, 1.0], [1.0, 1.0]], [[1.0], [1.0]]) is None
    assert solve([[0.0]], [[1.0]]) is None
    assert condition_estimate([[1.0, 1.0], [1.0, 1.0]]) == math.inf


def test_the_solver_handles_a_well_posed_system():
    assert solve([[2.0, 0.0], [0.0, 4.0]], [[1.0], [1.0]]) == [[0.5], [0.25]]


def test_a_failed_propagation_never_reports_a_zero_impact():
    """The trap §48 names: failure must not look like "nothing happened"."""
    st = state(
        ["A", "TWIN"],
        [0.5, 0.5],
        [0.2, 0.2],
        [[1.0, 1.0], [1.0, 1.0]],
        check=False,
    )
    result = run(
        propagated(shocks=(SecurityShock("A", -0.2), SecurityShock("TWIN", -0.9))), st
    )
    assert result.status is not ScenarioStatus.AVAILABLE
    assert result.impact is None


# =================================================================== market beta


def test_a_market_move_uses_each_holdings_own_beta():
    from ramos.scenarios import propagate_market_beta

    st = independent(["A", "B"], [0.5, 0.5])
    moves, diagnostics, status, note = propagate_market_beta(
        st, -0.15, {"A": 1.5, "B": 0.5}
    )
    by_ticker = {m.ticker: m for m in moves}
    assert by_ticker["A"].move == pytest.approx(-0.225)
    assert by_ticker["B"].move == pytest.approx(-0.075)
    assert portfolio_impact(moves) == pytest.approx(0.5 * -0.225 + 0.5 * -0.075)


def test_a_holding_without_a_beta_is_unavailable_not_zero():
    """Zero would assert it is uncorrelated with the market, which is a claim."""
    from ramos.scenarios import propagate_market_beta

    st = independent(["A", "B"], [0.5, 0.5])
    moves, diagnostics, status, note = propagate_market_beta(
        st, -0.15, {"A": 1.0, "B": None}
    )
    by_ticker = {m.ticker: m for m in moves}
    assert by_ticker["B"].source is MoveSource.UNAVAILABLE
    assert by_ticker["B"].move is None
    assert by_ticker["B"].contribution is None
    assert "B" in diagnostics.unavailable
    assert status is ScenarioStatus.PARTIAL_COVERAGE


def test_a_market_move_cannot_also_propagate_through_the_covariance():
    """Two models, one question. Refused rather than blended."""
    definition = shock(
        market_move=-0.15,
        shocks=(SecurityShock("A", -0.30),),
        propagation=PropagationModel.CONDITIONAL_COVARIANCE,
    )
    assert "two different ways" in definition.validate()


# ================================================================== fingerprint


def test_the_scenario_name_is_not_its_identity():
    a = shock(key="x", name="Tech selloff", shocks=(SecurityShock("A", -0.2),))
    b = shock(key="y", name="Something else", shocks=(SecurityShock("A", -0.2),))
    assert a.config_hash() == b.config_hash()


def test_a_different_move_is_a_different_scenario():
    a = shock(shocks=(SecurityShock("A", -0.2),))
    b = shock(shocks=(SecurityShock("A", -0.21),))
    assert a.config_hash() != b.config_hash()


def test_the_propagation_model_is_in_the_fingerprint():
    a = shock(shocks=(SecurityShock("A", -0.2),))
    b = propagated(shocks=(SecurityShock("A", -0.2),))
    assert a.config_hash() != b.config_hash()
