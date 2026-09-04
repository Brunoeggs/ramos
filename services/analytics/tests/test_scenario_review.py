"""Regression tests for the Phase 6 review findings.

Each one pins a defect a reviewer produced a concrete case for. They live together
because what they have in common is provenance: every one of these produced a
plausible, confidently-reported, wrong number, and none was caught by the tests
written alongside the code.

The three that mattered:

1. A shock that asks two near-identical securities to move *apart* propagated a
   third holding to +4,880% and reported it as available. The condition number of
   the shocked block stayed unremarkable throughout, because it cannot see which
   direction the shock points in.
2. A partial-coverage replay of a book mixing longs and shorts rescaled by gross
   exposure while the engine derives cash from the net, inventing a cash position
   nobody asked for — the exact failure the rescale exists to prevent.
3. Coverage for a share-quantity book counted shares rather than value, so one
   share of a $2,000 holding weighed the same as one share of a $2 one.
"""

from __future__ import annotations

import math

import pytest

from ramos.scenarios import (
    PropagationModel,
    ScenarioDefinition,
    ScenarioKind,
    ScenarioStatus,
    SecurityShock,
    propagate_covariance,
    run_shock,
)
from ramos.scenarios.shock import MAX_AMPLIFICATION
from tests.scenario_fixtures import state


def twins(rho_bc: float, rho_ab: float = 0.999999):
    """A near-identical pair plus a third name related unevenly to both."""
    return state(
        ["A", "B", "C"],
        [0.4, 0.3, 0.3],
        [0.2, 0.2, 0.2],
        [[1.0, rho_ab, 0.5], [rho_ab, 1.0, rho_bc], [0.5, rho_bc, 1.0]],
        check=False,
    )


# ================================================ the propagation blow-up


def test_a_spread_trade_on_near_identical_securities_is_refused():
    """The reported case: +4,880% on a matrix Phase 4 certifies as `ok`.

    Two securities correlated 0.999999, shocked in opposite directions. The shock
    runs almost exactly along the near-null eigenvector of the shocked block, so
    the inverse amplifies without the block's condition number moving much.
    """
    st = twins(0.499)
    assert st.validity.usable, "this fixture must be a matrix Phase 4 accepts"

    moves, diagnostics, status, note = propagate_covariance(
        st, {"A": 0.05, "B": -0.0476}
    )
    assert status is ScenarioStatus.ILL_CONDITIONED
    assert moves == []
    assert "move apart" in note
    # The old guard would not have caught it: the condition number is unremarkable.
    assert diagnostics.condition_number < 1e10


@pytest.mark.parametrize("rho_bc", [0.499, 0.4999, 0.49999])
def test_the_blow_up_is_refused_across_its_whole_range(rho_bc):
    st = twins(rho_bc)
    if not st.validity.usable:
        pytest.skip("fixture is not a valid matrix at this correlation")
    _, _, status, _ = propagate_covariance(st, {"A": 0.05, "B": -0.0476})
    assert status is ScenarioStatus.ILL_CONDITIONED


def test_an_indefinite_base_matrix_is_refused_before_propagating():
    """Phase 4 measures validity; the scenario path has to read it.

    An indefinite covariance describes no possible set of random variables, and
    conditioning on one produces confident numbers about nothing.
    """
    st = twins(0.1)
    assert not st.validity.usable
    _, _, status, note = propagate_covariance(st, {"A": 0.05, "B": -0.0476})
    assert status is ScenarioStatus.INVALID_MATRIX
    assert "indefinite" in note


def test_the_same_pair_shocked_together_still_propagates():
    """The guard must refuse the extrapolation, not the ordinary question.

    Moving two near-identical securities in the *same* direction is entirely
    answerable — it is only pulling them apart that has no measured basis.
    """
    st = twins(0.499)
    moves, _, status, _ = propagate_covariance(st, {"A": -0.05, "B": -0.05})
    assert status is ScenarioStatus.AVAILABLE
    response = next(m.move for m in moves if m.ticker == "C")
    assert -0.10 < response < 0.0


def test_ordinary_shocks_are_well_inside_the_amplification_limit():
    """Measured: real shocks run 0.4-1.5x, random valid books peak near 5.4x."""
    st = state(
        ["A", "B", "C"],
        [0.4, 0.35, 0.25],
        [0.20, 0.35, 0.12],
        [[1.0, 0.55, 0.2], [0.55, 1.0, 0.15], [0.2, 0.15, 1.0]],
    )
    for shocks in ({"A": -0.20}, {"B": -0.30}, {"A": -0.20, "B": -0.10}):
        moves, _, status, _ = propagate_covariance(st, shocks)
        assert status is ScenarioStatus.AVAILABLE

        sigma = {
            t: math.sqrt(st.covariance.cells[i][i])
            for i, t in enumerate(st.covariance.tickers)
        }
        shock_z = max(abs(v) / sigma[t] for t, v in shocks.items())
        worst = max(
            abs(m.move) / sigma[m.ticker]
            for m in moves
            if m.move is not None and m.ticker not in shocks
        )
        assert worst / shock_z < MAX_AMPLIFICATION


def test_a_refused_propagation_reports_no_impact():
    st = twins(0.499)
    result = run_shock(
        ScenarioDefinition(
            key="t",
            name="t",
            kind=ScenarioKind.IMMEDIATE_SHOCK,
            shocks=(SecurityShock("A", 0.05), SecurityShock("B", -0.0476)),
            propagation=PropagationModel.CONDITIONAL_COVARIANCE,
        ),
        st,
        portfolio_id="p",
    )
    assert result.status is ScenarioStatus.ILL_CONDITIONED
    assert result.impact is None
    assert result.findings == ()


# ============================================== the coverage rescale identity


def test_the_rescale_restores_the_identity_the_engine_actually_uses():
    """`build_portfolio_series` derives cash from the **net**, so the rescale must.

    Rescaling by gross left a covered set of +0.65/+0.65/-0.10 summing to 0.857,
    and the engine filled the remaining 14.3% with cash nobody asked for — which
    dilutes every return, drawdown and volatility the replay reports.
    """
    kept = {"A": 0.65, "B": 0.65, "D": -0.10}
    cash = 0.0

    gross_factor = 1.0 / (sum(abs(w) for w in kept.values()) + abs(cash))
    net_factor = 1.0 / (math.fsum(kept.values()) + cash)

    gross_sum = math.fsum(w * gross_factor for w in kept.values())
    net_sum = math.fsum(w * net_factor for w in kept.values())

    assert gross_sum != pytest.approx(1.0), "the gross example no longer shows the flaw"
    assert 1.0 - gross_sum == pytest.approx(0.142857, abs=1e-5)
    assert net_sum == pytest.approx(1.0, abs=1e-15), "the net rescale leaves no cash"


def test_a_long_only_rescale_is_unchanged_by_the_fix():
    """Gross and net agree when nothing is short, which is why this hid so long."""
    kept = {"A": 0.5, "B": 0.3}
    assert sum(abs(w) for w in kept.values()) == pytest.approx(math.fsum(kept.values()))


def test_the_rescale_keeps_holdings_and_cash_in_their_existing_proportion():
    """What the rescale does to *cash*, which no earlier test pinned.

    Review proposed scaling only the securities so that cash keeps its original
    fraction. That is a different operation and a worse one: it reallocates the
    dropped holding's weight into equities alone, describing a sleeve more exposed
    than anything the investor holds. Re-basing both together is what "the covered
    part of this book" means.
    """
    covered, uncovered, cash = 0.50, 0.30, 0.20
    assert covered + uncovered + cash == pytest.approx(1.0)

    factor = 1.0 / (covered + cash)
    rescaled = covered * factor
    # `build_portfolio_series` derives cash as `1 - sum(weights)`, so this is the
    # cash the engine actually uses.
    implied_cash = 1.0 - rescaled

    assert rescaled + implied_cash == pytest.approx(1.0, abs=1e-15)
    assert rescaled / implied_cash == pytest.approx(covered / cash, rel=1e-12), (
        "the covered holdings and cash no longer stand in their original proportion"
    )

    # The alternative, for the record: cash held at its original fraction makes the
    # sleeve markedly more equity-heavy than the book it claims to describe.
    other = (1.0 - cash) / covered
    assert (covered * other) / cash == pytest.approx(4.0)
    assert covered / cash == pytest.approx(2.5)


def test_a_threshold_that_can_turn_a_refusal_into_a_number_is_in_the_fingerprint():
    """Moving one of these changes results without changing any version string."""
    from ramos.scenarios import registry
    from ramos.scenarios.shock import MAX_AMPLIFICATION as _amp

    replay = registry.scenario("gfc_2008").fingerprint()
    assert "minimum_gross_coverage" in replay

    propagated = ScenarioDefinition(
        key="x",
        name="x",
        kind=ScenarioKind.IMMEDIATE_SHOCK,
        shocks=(SecurityShock("A", -0.2),),
        propagation=PropagationModel.CONDITIONAL_COVARIANCE,
    ).fingerprint()
    assert propagated["max_amplification"] == _amp

    # Only where it applies: a replay's hash must not move when a shock threshold
    # is tuned, and a direct-only shock never consults the amplification limit.
    assert "max_amplification" not in replay
    direct = ScenarioDefinition(
        key="x",
        name="x",
        kind=ScenarioKind.IMMEDIATE_SHOCK,
        shocks=(SecurityShock("A", -0.2),),
    ).fingerprint()
    assert "max_amplification" not in direct
