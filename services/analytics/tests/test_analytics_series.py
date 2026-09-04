"""The canonical return series: hand-computable portfolios, checked by hand.

Every metric in Phase 2 is a function of this one construction, so these are the
tests that matter most. Each case is small enough that the expected number is
written out arithmetically in the assertion rather than produced by a second run
of the same code.
"""

from __future__ import annotations

from datetime import date

import pytest

from ramos.analytics.series import (
    UnsupportedRebalancePolicy,
    build_portfolio_series,
    net_asset_value,
    rebalance_days,
    wealth_index,
    weights_from_quantities,
)
from ramos.portfolio.types import RebalancePolicy


def days(*iso: str) -> list[date]:
    return [date.fromisoformat(s) for s in iso]


def sched(*iso: str) -> tuple[date, ...]:
    """Rebalance schedules come back as tuples; spelling that once keeps the
    assertions about dates rather than about container types."""
    return tuple(days(*iso))


def build(days_, returns, weights, policy=RebalancePolicy.NONE, **kw):
    return build_portfolio_series(
        days=days_,
        asset_returns=returns,
        target_weights=weights,
        policy=policy,
        **kw,
    )


# ============================================================ the identity


def test_a_one_asset_portfolio_reproduces_that_asset_exactly():
    """The property test the architecture names: a portfolio of one asset must
    reproduce that asset's series exactly, not approximately."""
    d = days("2024-01-02", "2024-01-03", "2024-01-04")
    r = [0.10, -0.05, 0.02]

    series = build(d, {"AAPL": r}, {"AAPL": 1.0})

    assert series.returns == pytest.approx(r, abs=1e-15)
    assert series.weights["AAPL"] == pytest.approx([1.0, 1.0, 1.0], abs=1e-15)
    assert series.cash_weights == pytest.approx([0.0, 0.0, 0.0], abs=1e-15)


def test_identical_assets_summing_to_one_reproduce_the_asset():
    """The second property test from the architecture: weights totalling 1 over
    identical assets must give back that asset, whatever the split."""
    d = days("2024-01-02", "2024-01-03", "2024-01-04")
    r = [0.03, -0.011, 0.007]

    series = build(
        d,
        {"A": r, "B": r, "C": r},
        {"A": 0.5, "B": 0.3, "C": 0.2},
        policy=RebalancePolicy.NONE,
    )

    assert series.returns == pytest.approx(r, abs=1e-15)


@pytest.mark.parametrize(
    "policy",
    [
        RebalancePolicy.NONE,
        RebalancePolicy.MONTHLY,
        RebalancePolicy.QUARTERLY,
        RebalancePolicy.ANNUAL,
    ],
)
def test_daily_contributions_sum_to_the_daily_portfolio_return(policy):
    """The reconciliation guarantee, under every calendar policy.

    This is why the engine iterates values rather than renormalizing weights: the
    identity holds exactly, so contribution is a decomposition of the return
    rather than an estimate of it.
    """
    d = days(
        "2024-01-31", "2024-02-01", "2024-02-02",
        "2024-03-01", "2024-04-01", "2025-01-02",
    )
    returns = {
        "A": [0.02, -0.03, 0.015, 0.004, -0.02, 0.031],
        "B": [-0.01, 0.04, -0.005, 0.012, 0.03, -0.008],
        "C": [0.005, 0.005, 0.02, -0.03, 0.001, 0.014],
    }

    series = build(d, returns, {"A": 0.5, "B": 0.3, "C": 0.2}, policy=policy)

    for i in range(len(d)):
        assert sum(series.contributions[t][i] for t in series.tickers) == pytest.approx(
            series.returns[i], abs=1e-15
        )


def test_weights_and_cash_always_total_one():
    d = days("2024-01-02", "2024-01-03", "2024-01-04")
    series = build(
        d,
        {"A": [0.5, -0.2, 0.1], "B": [-0.1, 0.3, 0.0]},
        {"A": 0.4, "B": 0.4},
    )
    for i in range(len(d)):
        total = sum(series.weights[t][i] for t in series.tickers) + series.cash_weights[i]
        assert total == pytest.approx(1.0, abs=1e-15)


# ============================================================ weight drift


def test_weights_drift_between_rebalances_by_the_arithmetic_they_should():
    """Two assets at 50/50. A gains 10%, B is flat.

    Portfolio return is 0.5*0.10 + 0.5*0 = 0.05. Wealth becomes 1.05, split
    0.55/0.50, so tomorrow's weights are 0.55/1.05 and 0.50/1.05.
    """
    d = days("2024-01-02", "2024-01-03")
    series = build(d, {"A": [0.10, 0.0], "B": [0.0, 0.0]}, {"A": 0.5, "B": 0.5})

    assert series.returns[0] == pytest.approx(0.05, abs=1e-15)
    assert series.weights["A"][1] == pytest.approx(0.55 / 1.05, abs=1e-15)
    assert series.weights["B"][1] == pytest.approx(0.50 / 1.05, abs=1e-15)


def test_never_rebalancing_lets_a_winner_take_over():
    """Buy and hold over a long run of one-sided returns. The point of the
    policy is that this is allowed to happen; the point of the test is that it
    demonstrably does."""
    d = days(*[f"2024-0{1 + i // 28}-{1 + i % 28:02d}" for i in range(56)])
    series = build(
        d,
        {"WINNER": [0.02] * 56, "FLAT": [0.0] * 56},
        {"WINNER": 0.5, "FLAT": 0.5},
        policy=RebalancePolicy.NONE,
    )
    assert series.rebalance_days == ()
    assert series.weights["WINNER"][-1] > 0.72


def test_rebalancing_holds_a_winner_back_to_its_target():
    d = days(*[f"2024-0{1 + i // 28}-{1 + i % 28:02d}" for i in range(56)])
    weights = {"WINNER": 0.5, "FLAT": 0.5}
    returns = {"WINNER": [0.02] * 56, "FLAT": [0.0] * 56}

    held = build(d, returns, weights, policy=RebalancePolicy.NONE)
    monthly = build(d, returns, weights, policy=RebalancePolicy.MONTHLY)

    assert monthly.weights["WINNER"][-1] < held.weights["WINNER"][-1]
    # And the two produce genuinely different histories, which is the whole
    # reason the policy is stamped on the result.
    assert monthly.returns != held.returns


# ============================================================ the schedule


def test_a_rebalance_lands_on_the_first_trading_day_of_the_period():
    """1 April 2024 was a Monday, so April's reset is the 1st.

    1 September 2024 was a Sunday and the 2nd was Labor Day, so September's reset
    belongs to the 3rd — the first session on which it could actually have been
    traded.
    """
    april = days("2024-03-27", "2024-03-28", "2024-04-01", "2024-04-02")
    assert rebalance_days(april, RebalancePolicy.MONTHLY) == sched("2024-04-01")

    september = days("2024-08-29", "2024-08-30", "2024-09-03", "2024-09-04")
    assert rebalance_days(september, RebalancePolicy.MONTHLY) == sched("2024-09-03")


def test_a_gap_in_the_calendar_moves_the_reset_to_the_next_session_it_can_reach():
    """If a holding's history has no sessions in a whole period, the reset lands
    on the first session after the gap rather than being skipped.

    Worth pinning down: the alternative is a portfolio that silently misses a
    year of rebalances because one constituent stopped trading, which would show
    up as a drift nobody ordered rather than as the data gap it really is.
    """
    d = days("2024-04-02", "2024-08-29", "2024-08-30")
    assert rebalance_days(d, RebalancePolicy.MONTHLY) == sched("2024-08-29")


def test_quarterly_fires_on_quarter_starts_and_annual_on_year_starts():
    d = days(
        "2023-12-29", "2024-01-02", "2024-02-01", "2024-04-01",
        "2024-07-01", "2024-10-01", "2025-01-02",
    )
    assert rebalance_days(d, RebalancePolicy.QUARTERLY) == sched(
        "2024-01-02", "2024-04-01", "2024-07-01", "2024-10-01", "2025-01-02"
    )
    assert rebalance_days(d, RebalancePolicy.ANNUAL) == sched("2024-01-02", "2025-01-02")


def test_inception_is_not_counted_as_a_rebalance():
    """Opening the book at its targets is what starting means. Counting it would
    make every policy report one rebalance it never performed."""
    d = days("2024-01-02", "2024-01-03")
    assert rebalance_days(d, RebalancePolicy.ANNUAL) == ()
    series = build(d, {"A": [0.0, 0.0]}, {"A": 1.0}, policy=RebalancePolicy.ANNUAL)
    assert series.rebalance_days == ()


def test_never_and_threshold_have_no_calendar_schedule():
    d = days("2024-01-02", "2024-02-01", "2024-03-01")
    assert rebalance_days(d, RebalancePolicy.NONE) == ()
    assert rebalance_days(d, RebalancePolicy.THRESHOLD) == ()


def test_a_rebalance_is_in_force_for_the_day_it_is_dated():
    """Timing, asserted rather than described: on the reset day the start-of-day
    weight is the target, so that day's return is earned at target weights."""
    d = days("2024-01-30", "2024-01-31", "2024-02-01")
    series = build(
        d,
        {"A": [0.50, 0.0, 0.0], "B": [0.0, 0.0, 0.0]},
        {"A": 0.5, "B": 0.5},
        policy=RebalancePolicy.MONTHLY,
    )
    assert series.weights["A"][1] == pytest.approx(0.75 / 1.25, abs=1e-15)  # drifted
    assert series.weights["A"][2] == pytest.approx(0.5, abs=1e-15)  # reset
    assert series.rebalance_days == sched("2024-02-01")


# ============================================================ threshold


def test_threshold_rebalancing_fires_when_drift_exceeds_the_tolerance():
    """500 bps = 5 percentage points of absolute deviation from target.

    Day 1 opens at target. A gains 20%, so day 2 opens at 0.6/1.1 = 54.55%, a
    4.55-point drift — inside tolerance. A gains 20% again, so day 3 would open
    at 0.72/1.22 = 59.02%, a 9-point drift, which trips the reset.
    """
    d = days("2024-01-02", "2024-01-03", "2024-01-04")
    series = build(
        d,
        {"A": [0.20, 0.20, 0.0], "B": [0.0, 0.0, 0.0]},
        {"A": 0.5, "B": 0.5},
        policy=RebalancePolicy.THRESHOLD,
        threshold_bps=500,
    )

    assert series.weights["A"][1] == pytest.approx(0.6 / 1.1, abs=1e-15)
    assert series.weights["A"][2] == pytest.approx(0.5, abs=1e-15)
    assert series.rebalance_days == sched("2024-01-04")


def test_threshold_without_a_tolerance_is_refused_rather_than_guessed():
    d = days("2024-01-02", "2024-01-03")
    with pytest.raises(UnsupportedRebalancePolicy):
        build(
            d,
            {"A": [0.0, 0.0]},
            {"A": 1.0},
            policy=RebalancePolicy.THRESHOLD,
            threshold_bps=None,
        )


# ============================================================ cash


def test_uninvested_weight_dilutes_the_return_and_earns_nothing():
    """A book that is 90% invested earns 90% of its holdings' return. The
    remaining 10% is cash and cash does not compound: paying an assumed yield
    nobody entered would manufacture performance."""
    d = days("2024-01-02", "2024-01-03")
    series = build(d, {"A": [0.10, -0.10]}, {"A": 0.9})

    assert series.cash_weights[0] == pytest.approx(0.10, abs=1e-15)
    assert series.returns[0] == pytest.approx(0.09, abs=1e-15)
    # Wealth is 1.09; the equity bucket is 0.99, so it now carries more of the book.
    assert series.weights["A"][1] == pytest.approx(0.99 / 1.09, abs=1e-15)


def test_cash_is_restored_to_its_target_share_by_a_rebalance():
    d = days("2024-01-31", "2024-02-01")
    series = build(
        d, {"A": [0.10, 0.0]}, {"A": 0.9}, policy=RebalancePolicy.MONTHLY
    )
    assert series.cash_weights[1] == pytest.approx(0.10, abs=1e-15)


# ============================================================ share quantities


def test_share_quantities_become_weights_at_real_prices():
    """100 shares at $10 against 50 at $40: $1,000 and $2,000 of a $3,000 book."""
    weights = weights_from_quantities({"A": 100, "B": 50}, {"A": 10.0, "B": 40.0})
    assert weights["A"] == pytest.approx(1 / 3, abs=1e-15)
    assert weights["B"] == pytest.approx(2 / 3, abs=1e-15)


def test_share_quantities_with_cash_leave_the_cash_uninvested():
    weights = weights_from_quantities({"A": 100}, {"A": 10.0}, cash=250.0)
    assert weights["A"] == pytest.approx(0.8, abs=1e-15)
    assert 1.0 - sum(weights.values()) == pytest.approx(0.2, abs=1e-15)


def test_a_short_book_is_weighted_on_net_value_not_on_gross_exposure():
    """The distinction that makes a leveraged book's return right or wrong.

    $100 long against $50 short is a $50 book at 150% gross. On a gross basis the
    weights are +0.667 / -0.333, whose residual of 0.667 the engine would hold as
    cash — two thirds of a portfolio that has none. On net asset value the weights
    are +2.0 / -1.0, they sum to exactly one, and the residual is zero.
    """
    weights = weights_from_quantities({"L": 100.0, "S": -50.0}, {"L": 1.0, "S": 1.0})

    assert weights["L"] == pytest.approx(2.0, abs=1e-15)
    assert weights["S"] == pytest.approx(-1.0, abs=1e-15)
    assert sum(weights.values()) == pytest.approx(1.0, abs=1e-15)


def test_a_leveraged_book_earns_its_leverage():
    """The consequence, end to end: a 10% gain on a long leg financed by a short
    is a 20% gain on the net value that actually belongs to the holder.

    This is the regression for a real defect. Gross-normalized weights reported
    6.67% here — a third of the truth — and every volatility, drawdown and Sharpe
    computed from that series was wrong by the same factor.
    """
    quantities = {"L": 100.0, "S": -50.0}
    prices = {"L": 1.0, "S": 1.0}
    weights = weights_from_quantities(quantities, prices)

    series = build(days("2024-01-02"), {"L": [0.10], "S": [0.0]}, weights)

    long_after = 100 * 1.0 * 1.10
    nav_before = 100 * 1.0 - 50 * 1.0
    nav_after = long_after - 50 * 1.0
    assert series.returns[0] == pytest.approx(nav_after / nav_before - 1.0, abs=1e-14)
    assert series.returns[0] == pytest.approx(0.20, abs=1e-14)
    assert series.cash_weights[0] == pytest.approx(0.0, abs=1e-15)


def test_a_book_worth_nothing_or_less_gets_no_weights_at_all():
    """The percentage change of a non-positive base is not a number to show
    anyone, so the conversion refuses and the caller reports it."""
    assert weights_from_quantities({"L": 50.0, "S": -50.0}, {"L": 1.0, "S": 1.0}) == {}
    assert weights_from_quantities({"L": 10.0, "S": -50.0}, {"L": 1.0, "S": 1.0}) == {}


def test_net_asset_value_nets_shorts_against_longs():
    assert net_asset_value({"L": 100.0, "S": -50.0}, {"L": 1.0, "S": 1.0}) == pytest.approx(50.0)
    assert net_asset_value({"A": 100.0}, {"A": 10.0}, cash=250.0) == pytest.approx(1250.0)
    assert net_asset_value({"A": 100.0}, {}) is None


def test_a_share_portfolio_held_untouched_matches_holding_the_shares():
    """The economic check on share mode: with no rebalancing, driving weights
    forward must give the same wealth path as simply revaluing the share counts.

    Prices: A 10 -> 11 -> 9.9, B 40 -> 40 -> 44.
    """
    quantities = {"A": 100.0, "B": 50.0}
    prices = {"A": [10.0, 11.0, 9.9], "B": [40.0, 40.0, 44.0]}

    opening = weights_from_quantities(
        quantities, {t: p[0] for t, p in prices.items()}
    )
    returns = {
        t: [p[i] / p[i - 1] - 1.0 for i in range(1, len(p))] for t, p in prices.items()
    }
    d = days("2024-01-03", "2024-01-04")

    series = build(d, returns, opening, policy=RebalancePolicy.NONE)

    direct = [
        sum(quantities[t] * prices[t][i] for t in quantities) for i in range(3)
    ]
    expected = [direct[i] / direct[i - 1] - 1.0 for i in (1, 2)]

    assert series.returns == pytest.approx(expected, abs=1e-15)


def test_unpriced_shares_do_not_silently_become_a_zero_position():
    assert weights_from_quantities({"A": 10}, {}) == {}


# ============================================================ edge cases


def test_an_empty_window_produces_an_empty_series_not_a_crash():
    series = build([], {}, {"A": 1.0})
    assert len(series) == 0
    assert series.start is None


def test_a_holding_with_no_return_column_is_excluded_rather_than_assumed_flat():
    """A missing series is a fact the caller must report. Treating it as a
    zero-return position would quietly change the portfolio being analyzed."""
    d = days("2024-01-02", "2024-01-03")
    series = build(d, {"A": [0.10, 0.0]}, {"A": 0.5, "GHOST": 0.5})
    assert series.tickers == ("A",)
    assert series.cash_weights[0] == pytest.approx(0.5, abs=1e-15)


def test_misaligned_series_are_refused_at_the_door():
    d = days("2024-01-02", "2024-01-03")
    with pytest.raises(ValueError, match="aligned"):
        build(d, {"A": [0.1]}, {"A": 1.0})


def test_shorts_carry_a_negative_weight_and_a_negative_contribution():
    d = days("2024-01-02",)
    series = build(d, {"L": [0.10], "S": [0.10]}, {"L": 1.3, "S": -0.3})
    assert series.contributions["S"][0] == pytest.approx(-0.03, abs=1e-15)
    assert series.returns[0] == pytest.approx(0.13 - 0.03, abs=1e-15)


def test_the_wealth_index_compounds_rather_than_adds():
    assert wealth_index([0.10, 0.10]) == pytest.approx([1.10, 1.21], abs=1e-15)
    assert wealth_index([]) == []


def test_the_engine_is_deterministic():
    """Same inputs, same config, byte-identical output — the architecture's
    stated requirement, asserted rather than assumed."""
    d = days("2024-01-31", "2024-02-01", "2024-02-02")
    args = ([0.02, -0.03, 0.01], [-0.01, 0.04, 0.0])
    first = build(d, {"A": args[0], "B": args[1]}, {"A": 0.6, "B": 0.4},
                  policy=RebalancePolicy.MONTHLY)
    second = build(d, {"A": args[0], "B": args[1]}, {"A": 0.6, "B": 0.4},
                   policy=RebalancePolicy.MONTHLY)
    assert first == second
