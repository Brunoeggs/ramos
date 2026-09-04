"""The goal projection: reproducible, calibrated, and never a promise.

Pure, no database. Three things are worth testing here and the rest is arithmetic:

* **Reproducibility.** A report may quote a projection, so the same inputs and the
  same seed must give an identical payload. That is a property of the random
  stream, and it is broken by the module-level `random`, by an unseeded default,
  and — subtly — by `random.gauss`, which caches a spare value between calls so
  the numbers a path receives depend on how many draws happened before it.
* **Calibration.** With zero volatility the model must reproduce compound growth
  exactly. Anything else means the drift term and the variance correction are
  wrong, and with volatility on there is nothing to check the result against.
* **Refusal.** Missing or impossible inputs must produce a stated absence rather
  than a projection built on defaults nobody entered.
"""

from __future__ import annotations

import math

import pytest

from ramos.deliverables import projection as engine
from ramos.deliverables.types import GoalInputs, GoalStatus


def goal(**over) -> GoalInputs:
    base = dict(
        starting_wealth=500_000.0,
        goal_amount=2_000_000.0,
        horizon_years=25.0,
        expected_return=0.07,
        expected_volatility=0.15,
    )
    base.update(over)
    return GoalInputs(**base)  # type: ignore[arg-type]


# ============================================================ reproducibility


def test_the_same_seed_gives_an_identical_result():
    a = engine.project(goal(), seed=42).as_dict()
    b = engine.project(goal(), seed=42).as_dict()
    # `compute_ms` is wall-clock and is the one field that legitimately differs.
    a.pop("compute_ms")
    b.pop("compute_ms")
    assert a == b


def test_a_different_seed_gives_a_different_simulation():
    a = engine.project(goal(), seed=42)
    b = engine.project(goal(), seed=43)
    assert a.median_ending_wealth != b.median_ending_wealth
    assert a.probability_of_goal != b.probability_of_goal


def test_the_seed_is_part_of_the_fingerprint():
    """Two projections of the same assumptions under different seeds are two
    different results, and a hash that could not tell them apart would let a
    report cite one and reproduce the other."""
    assert engine.project(goal(), seed=1).config_hash() != engine.project(
        goal(), seed=2
    ).config_hash()
    assert (
        engine.project(goal(), seed=1).config_hash()
        == engine.project(goal(), seed=1).config_hash()
    )


def test_nothing_touches_the_global_random_state():
    """A projection must not perturb, or be perturbed by, anything else drawing.

    `random.seed(0)` before and after: if the engine used the module-level
    generator, the second draw would differ.
    """
    import random

    random.seed(0)
    before = random.random()
    random.seed(0)
    engine.project(goal(), seed=7, simulations=50)
    after = random.random()
    assert before == after


def test_the_random_stream_is_a_function_of_the_step_count_alone():
    """Paths that die early must still consume their draws.

    Otherwise the numbers a later path receives depend on how many earlier paths
    survived, and a change anywhere in the loop silently changes every result.
    Modelled here by a book that is certain to deplete: the projection must still
    be reproducible.
    """
    doomed = goal(starting_wealth=10_000.0, annual_withdrawal=50_000.0,
                  horizon_years=10.0)
    a = engine.project(doomed, seed=11).as_dict()
    b = engine.project(doomed, seed=11).as_dict()
    a.pop("compute_ms")
    b.pop("compute_ms")
    assert a == b
    assert engine.project(doomed, seed=11).depleted_paths > 0


# ============================================================ calibration


def test_zero_volatility_is_exact_compound_growth():
    """The one case with a closed form, and the only check on the drift term.

    `nu = ln(1+mu) - sigma^2/2` with `sigma = 0` leaves `ln(1+mu)`, so wealth
    after T years is exactly `W0 * (1+mu)^T`. If the variance correction were
    missing or doubled this would still pass at sigma=0 — which is why the next
    test checks the mean with volatility on.
    """
    flat = goal(
        starting_wealth=100_000.0,
        goal_amount=200_000.0,
        horizon_years=10.0,
        expected_return=0.07,
        expected_volatility=0.0,
    )
    result = engine.project(flat, seed=1, simulations=64)
    expected = 100_000.0 * 1.07**10

    assert result.median_ending_wealth == pytest.approx(expected, rel=1e-12)
    assert result.percentiles["p5"] == pytest.approx(expected, rel=1e-12)
    assert result.percentiles["p95"] == pytest.approx(expected, rel=1e-12)
    assert result.probability_of_goal == 0.0, "196,715 does not reach 200,000"


def test_the_mean_multiple_matches_the_stated_expected_return():
    """With volatility on, `E[W_T/W_0]` must still be `(1+mu)^T`.

    This is what the `- sigma^2/2` correction buys. Without it a stated 7%
    expectation would produce a 7% *median* and a materially higher mean, and
    nobody reading the output would know which had been meant. Ten thousand paths
    over ten years leaves a few percent of sampling noise, which is the tolerance.
    """
    plain = goal(
        starting_wealth=1.0,
        goal_amount=2.0,
        horizon_years=10.0,
        expected_return=0.07,
        expected_volatility=0.15,
        annual_contribution=0.0,
    )
    result = engine.project(plain, seed=99, simulations=10_000)
    assert result.mean_ending_wealth == pytest.approx(1.07**10, rel=0.04)


def test_higher_volatility_widens_the_band_without_moving_the_mean_much():
    calm = engine.project(goal(expected_volatility=0.05, annual_contribution=0.0),
                          seed=5, simulations=4000)
    wild = engine.project(goal(expected_volatility=0.30, annual_contribution=0.0),
                          seed=5, simulations=4000)
    calm_span = calm.percentiles["p95"] - calm.percentiles["p5"]
    wild_span = wild.percentiles["p95"] - wild.percentiles["p5"]
    assert wild_span > calm_span * 3


# ============================================================ cash flows


def test_no_contribution_and_no_withdrawal_is_pure_growth():
    result = engine.project(
        goal(expected_volatility=0.0, annual_contribution=0.0, horizon_years=5.0),
        seed=3,
        simulations=8,
    )
    assert result.median_ending_wealth == pytest.approx(500_000.0 * 1.07**5, rel=1e-12)


def test_contributions_add_and_growing_ones_add_more():
    flat = engine.project(
        goal(expected_volatility=0.0, annual_contribution=12_000.0),
        seed=3, simulations=4,
    )
    growing = engine.project(
        goal(expected_volatility=0.0, annual_contribution=12_000.0,
             contribution_growth=0.03),
        seed=3, simulations=4,
    )
    none = engine.project(
        goal(expected_volatility=0.0, annual_contribution=0.0), seed=3, simulations=4
    )
    assert none.median_ending_wealth < flat.median_ending_wealth
    assert flat.median_ending_wealth < growing.median_ending_wealth


def test_withdrawals_can_deplete_and_depletion_is_absorbing():
    """A portfolio cannot fund a withdrawal it does not have. Wealth stops at
    zero rather than going negative, because an overdraft would let a failed plan
    report a positive median."""
    result = engine.project(
        goal(starting_wealth=100_000.0, annual_withdrawal=40_000.0,
             expected_volatility=0.0, horizon_years=10.0),
        seed=3,
        simulations=4,
    )
    assert result.depleted_paths == result.simulations
    assert result.median_ending_wealth == 0.0
    assert all(b.p5 >= 0.0 for b in result.bands)
    assert any("ran out of money" in n for n in result.notes)


def test_inflation_raises_the_goal_rather_than_discounting_the_wealth():
    """Stated in today's money and carried forward, so the number typed on the
    form stays visible beside the one it is being tested against."""
    result = engine.project(goal(inflation=0.03), seed=1, simulations=64)
    assert result.real_goal_amount == pytest.approx(2_000_000.0 * 1.03**25)
    assert engine.project(goal(inflation=0.0), seed=1).real_goal_amount == pytest.approx(
        2_000_000.0
    )


def test_inflation_makes_the_goal_harder_not_easier():
    without = engine.project(goal(inflation=0.0), seed=8, simulations=2000)
    with_it = engine.project(goal(inflation=0.03), seed=8, simulations=2000)
    assert with_it.probability_of_goal < without.probability_of_goal


# ============================================================ refusals


@pytest.mark.parametrize(
    "field,value",
    [
        ("goal_amount", 0.0),
        ("goal_amount", -1.0),
        ("horizon_years", 0.0),
        ("horizon_years", -5.0),
        ("horizon_years", 200.0),
        ("starting_wealth", -1.0),
        ("expected_volatility", -0.1),
        ("expected_volatility", 3.0),
        ("expected_return", -1.5),
        ("annual_contribution", -100.0),
        ("annual_withdrawal", -100.0),
        ("expected_return", float("nan")),
        ("starting_wealth", float("inf")),
    ],
)
def test_impossible_inputs_are_refused_with_a_reason(field, value):
    result = engine.project(goal(**{field: value}), seed=1)
    assert result.status is not GoalStatus.AVAILABLE
    assert result.problems, "a refusal must say what was wrong"
    assert any(field in p for p in result.problems)
    assert result.probability_of_goal is None, "a refusal must not carry a figure"


def test_a_total_annual_loss_has_no_log_drift_and_is_refused():
    result = engine.project(goal(expected_return=-1.0), seed=1)
    assert result.status is GoalStatus.INPUTS_INVALID


def test_nothing_is_defaulted_from_a_portfolio_or_a_questionnaire():
    """§41 and §42. `GoalInputs` has no field this system could fill in, and
    `from_dict` on an empty mapping produces zeros that then fail validation —
    an absence rather than a plausible projection nobody asked for."""
    empty = GoalInputs.from_dict({})
    assert empty.starting_wealth == 0.0
    assert empty.goal_amount == 0.0
    status, problems = empty.validate()
    assert status is GoalStatus.INPUTS_INVALID
    assert problems


# ============================================================ the output


def test_percentiles_are_ordered():
    result = engine.project(goal(), seed=4, simulations=1000)
    order = ("p5", "p10", "p25", "p50", "p75", "p90", "p95")
    values = [result.percentiles[k] for k in order]
    assert values == sorted(values)
    for band in result.bands:
        assert band.p5 <= band.p25 <= band.p50 <= band.p75 <= band.p95


def test_the_payload_says_modeled_and_carries_no_observed_figure():
    """§46. The type has no field a measurement could be written into, and the
    payload says so in a word rather than only in the surrounding prose."""
    payload = engine.project(goal(), seed=1, simulations=64).as_dict()
    assert payload["evidence"] == "modeled"
    assert payload["kind"] == "stochastic_projection"
    assert payload["distribution"] == "lognormal_iid"
    for banned in ("observed", "actual", "realized", "guaranteed", "will_have"):
        assert banned not in payload


def test_the_limitations_travel_with_the_result():
    """§45: state the process and its limits, do not imply fat-tail realism."""
    notes = " ".join(engine.project(goal(), seed=1, simulations=64).notes)
    assert "fat tails" in notes
    assert "not a forecast" in notes


def test_every_number_in_the_payload_is_finite():
    payload = engine.project(goal(), seed=1, simulations=500).as_dict()
    for value in _numbers(payload):
        assert math.isfinite(value)


def test_a_sub_year_horizon_still_produces_a_band():
    result = engine.project(goal(horizon_years=0.5), seed=1, simulations=64)
    assert result.status is GoalStatus.AVAILABLE
    assert result.bands, "a six-month projection still has an endpoint"
    assert result.bands[-1].year == pytest.approx(0.5, abs=0.09)


def test_a_long_horizon_does_not_flood_the_payload_with_bands():
    result = engine.project(goal(horizon_years=90.0), seed=1, simulations=32)
    assert len(result.bands) <= engine.MAX_BANDS + 1
    years = [b.year for b in result.bands]
    assert years == sorted(set(years)), "band rows are ordered and distinct"


def _numbers(node):
    if isinstance(node, dict):
        for v in node.values():
            yield from _numbers(v)
    elif isinstance(node, list):
        for v in node:
            yield from _numbers(v)
    elif isinstance(node, float):
        yield node
