"""The blotter: signs, cash, rounding, and the phantom-cash bug in its fourth form.

Pure, no database. Every case gives explicit weights, prices and a NAV so the
expected number can be worked out by hand from the docstring.

The cash identity is checked on every book here, not just the interesting ones.
This project has produced a phantom cash position in three separate phases — Phase
2 documented it, Phase 6's review found it twice — and every time the arithmetic
looked right until something checked it against something else.
"""

from __future__ import annotations

import math

import pytest

from ramos.deliverables import transition as engine
from ramos.deliverables.types import (
    SharePolicy,
    TradeAction,
    TradeIntent,
    TransitionStatus,
)

NAV = 1_000_000.0
PRICES = {"A": 100.0, "B": 50.0, "C": 200.0, "D": 25.0}


def plan(source, target, *, nav=NAV, prices=None, policy=SharePolicy.FRACTIONAL):
    return engine.plan(
        source_weights=source,
        target_weights=target,
        prices=prices if prices is not None else PRICES,
        nav=nav,
        valuation_date="2026-08-19",
        source_portfolio_id="p",
        target_portfolio_id="p",
        source_version_id="v1",
        source_version_no=1,
        target_version_id="v2",
        target_version_no=2,
        share_policy=policy,
    )


def line(result, ticker):
    return next(l for l in result.lines if l.ticker == ticker)


def assert_cash_closes(result):
    """The two accounting routes must agree, on every book, under every policy.

    `ending_cash` walks the cash column: starting balance, plus proceeds, minus
    cost. `positions_cash` walks the quantity and price columns: portfolio value
    minus every holding valued share by share after the trade. They share no
    term, so a quantity that does not match its own notional, a sign error in a
    cash effect, or a rounding that moved shares without moving money breaks one
    and not the other.

    The first version of this helper compared `starting + proceeds − cost`
    against `ending_cash` — which is *defined* as `starting + proceeds − cost`.
    It was `a − a` and passed on every input including a wrong one. Review caught
    it; it is the reason this docstring now says which two things differ.

    `positions_cash` is None when a traded name has no price, because a position
    cannot be valued without one. Skipping it silently would put the check back
    where it started.
    """
    cash = result.cash
    assert cash is not None
    residual = cash.identity_residual
    if residual is None:
        assert result.unpriced, "only an unpriced holding may withhold the check"
        return
    assert abs(residual) <= cash.tolerance, (
        f"the cash column and the position values differ by {residual:+.6f}"
    )


# ============================================================ the simple case


def test_fifty_fifty_to_sixty_forty():
    r = plan({"A": 0.5, "B": 0.5}, {"A": 0.6, "B": 0.4})
    assert r.status is TransitionStatus.AVAILABLE
    assert_cash_closes(r)

    buy = line(r, "A")
    assert buy.action is TradeAction.BUY
    assert buy.delta_notional == pytest.approx(100_000.0)
    assert buy.delta_quantity == pytest.approx(1000.0)  # 100k at 100
    assert buy.cash_impact == pytest.approx(-100_000.0)

    sell = line(r, "B")
    assert sell.action is TradeAction.SELL
    assert sell.delta_notional == pytest.approx(-100_000.0)
    assert sell.delta_quantity == pytest.approx(-2000.0)  # 100k at 50
    assert sell.cash_impact == pytest.approx(100_000.0)

    # Cash is unchanged: a pure reallocation moves no money out of the book.
    assert r.cash.ending_cash == pytest.approx(0.0)
    assert r.cash.target_cash == pytest.approx(0.0)
    assert r.cash.reconciled


def test_identical_versions_produce_no_trades():
    r = plan({"A": 0.5, "B": 0.5}, {"A": 0.5, "B": 0.5})
    assert r.status is TransitionStatus.NO_TRADES
    assert r.lines == ()
    assert_cash_closes(r)


def test_adding_and_removing_a_security():
    r = plan({"A": 0.6, "B": 0.4}, {"A": 0.6, "C": 0.4})
    assert_cash_closes(r)
    assert line(r, "B").intent is TradeIntent.CLOSE_LONG
    assert line(r, "C").intent is TradeIntent.OPEN_LONG
    assert line(r, "B").action is TradeAction.SELL
    assert line(r, "C").action is TradeAction.BUY


def test_sells_come_before_buys():
    """The order the transition is executed in, and the order that makes the cash
    column readable: proceeds accumulate before they are spent."""
    r = plan({"A": 0.5, "B": 0.5}, {"A": 0.9, "B": 0.1})
    actions = [l.action for l in r.lines]
    assert actions == sorted(actions, key=lambda a: 0 if a is TradeAction.SELL else 1)


# ============================================================ shorts


def test_a_short_moving_toward_zero_is_a_buy_that_spends_cash():
    """§66's short-transition case. -20% to -5% is a BUY, not a SELL.

    Δw = -0.05 - (-0.20) = +0.15. Positive is a purchase, of a size that covers
    three quarters of the position, and it costs money. An implementation
    reasoning about "reducing a position" rather than about the sign gets this
    exactly backwards on the leg where it matters most.
    """
    r = plan({"A": 1.20, "B": -0.20}, {"A": 1.05, "B": -0.05})
    assert_cash_closes(r)

    cover = line(r, "B")
    assert cover.action is TradeAction.BUY
    assert cover.intent is TradeIntent.COVER_SHORT
    assert cover.delta_notional == pytest.approx(150_000.0)
    assert cover.cash_impact == pytest.approx(-150_000.0), "covering spends cash"


def test_a_short_growing_more_negative_is_a_sell_that_raises_cash():
    r = plan({"A": 1.0, "B": -0.20}, {"A": 1.0, "B": -0.35})
    assert_cash_closes(r)
    deepen = line(r, "B")
    assert deepen.action is TradeAction.SELL
    assert deepen.intent is TradeIntent.ADD_SHORT
    assert deepen.cash_impact == pytest.approx(150_000.0)


def test_opening_and_closing_a_short():
    opened = line(plan({"A": 1.0}, {"A": 1.1, "B": -0.10}), "B")
    assert opened.intent is TradeIntent.OPEN_SHORT
    assert opened.action is TradeAction.SELL

    closed = line(plan({"A": 1.1, "B": -0.10}, {"A": 1.0}), "B")
    assert closed.intent is TradeIntent.CLOSE_SHORT
    assert closed.action is TradeAction.BUY


@pytest.mark.parametrize(
    "before,after,expected",
    [
        (0.0, 0.3, TradeIntent.OPEN_LONG),
        (0.0, -0.3, TradeIntent.OPEN_SHORT),
        (0.2, 0.4, TradeIntent.ADD_LONG),
        (0.4, 0.2, TradeIntent.TRIM_LONG),
        (0.3, 0.0, TradeIntent.CLOSE_LONG),
        (-0.2, -0.4, TradeIntent.ADD_SHORT),
        (-0.4, -0.2, TradeIntent.COVER_SHORT),
        (-0.3, 0.0, TradeIntent.CLOSE_SHORT),
        (0.3, -0.2, TradeIntent.FLIP_TO_SHORT),
        (-0.3, 0.2, TradeIntent.FLIP_TO_LONG),
    ],
)
def test_every_intent_is_reachable_and_correct(before, after, expected):
    """All ten, because BUY and SELL alone say almost nothing on a hedged book."""
    assert engine._intent(before, after) is expected


def test_a_leveraged_book_transitions_without_phantom_cash():
    """130/30 to 150/50. Gross rises from 1.6 to 2.0 and net stays at 1.0."""
    r = plan({"A": 1.30, "B": -0.30}, {"A": 1.50, "B": -0.50})
    assert_cash_closes(r)
    assert r.cash.ending_cash == pytest.approx(0.0, abs=1e-6)
    assert r.cash.target_cash == pytest.approx(0.0, abs=1e-6)
    assert r.cash.reconciled
    assert r.turnover == pytest.approx(0.20)


def test_a_near_market_neutral_book_reconciles():
    r = plan({"A": 0.55, "B": -0.50}, {"A": 0.60, "C": -0.55})
    assert_cash_closes(r)
    assert r.cash.reconciled


# ============================================================ cash


def test_moving_into_cash_shows_up_as_cash():
    """Half the book sold and not reinvested. `1 − Σw` is where it goes."""
    r = plan({"A": 0.5, "B": 0.5}, {"A": 0.25, "B": 0.25})
    assert_cash_closes(r)
    assert r.cash.starting_cash == pytest.approx(0.0)
    assert r.cash.sell_proceeds == pytest.approx(500_000.0)
    assert r.cash.buy_cost == pytest.approx(0.0)
    assert r.cash.ending_cash == pytest.approx(500_000.0)
    assert r.cash.target_cash == pytest.approx(500_000.0)
    assert r.cash.reconciled


def test_deploying_cash_spends_it():
    r = plan({"A": 0.4}, {"A": 0.4, "B": 0.6})
    assert_cash_closes(r)
    assert r.cash.starting_cash == pytest.approx(600_000.0)
    assert r.cash.ending_cash == pytest.approx(0.0, abs=1e-6)


def test_a_source_holding_cash_and_a_target_holding_more():
    r = plan({"A": 0.7}, {"A": 0.3})
    assert_cash_closes(r)
    assert r.cash.target_cash == pytest.approx(700_000.0)
    assert r.cash.reconciled


# ============================================================ rounding


def test_whole_shares_expose_their_residual_rather_than_absorbing_it():
    """§33. A rounded blotter must not claim the target weights were reached.

    Asymmetric prices on purpose. The first attempt at this test used two legs of
    equal notional, whose rounding residuals cancelled to the cent and made a
    rounded blotter look exact — which is precisely the appearance the residual
    exists to prevent, arrived at by accident.

    Here A trades 99,999.90 at 100 (999.999 shares, floored to 999, so 99,900
    is actually spent) and C trades -99,999.90 at 200 (-499.9995, floored to
    -499, so only 99,800 comes in). The rounded plan therefore ends 100.00
    *short* of the target version's cash — it spends more than it raises.

    The sign is the point. Whole-share rounding does not simply leave money
    behind; it can leave the book needing money it does not have, and a blotter
    that reported the magnitude would hide which of the two had happened.
    """
    r = plan(
        {"A": 0.5, "C": 0.5},
        {"A": 0.6, "C": 0.4},
        nav=999_999.0,
        policy=SharePolicy.WHOLE,
    )
    assert_cash_closes(r)

    for l in r.lines:
        assert l.delta_quantity == int(l.delta_quantity), "not a whole share count"
        assert abs(l.delta_quantity) <= abs(
            (l.target_weight - l.start_weight) * 999_999.0 / (l.price or 1.0)
        ) + 1e-9, "rounding truncates toward zero, never away"

    assert not r.cash.exact_target
    assert r.cash.reconciled, "the identity still holds; only the target does not"
    assert r.cash.target_residual == pytest.approx(-100.0, abs=0.01), (
        "the rounded plan ends 100 short of the target version's cash"
    )
    assert any("rounding" in w for w in r.warnings)
    assert any(l.residual_weight != 0.0 for l in r.lines)


def test_fractional_shares_hit_the_target_exactly():
    r = plan({"A": 0.5, "B": 0.5}, {"A": 0.505, "B": 0.495}, nav=1_000_003.0)
    assert r.cash.exact_target
    assert r.cash.target_residual == pytest.approx(0.0, abs=1e-6)
    assert r.cash.reconciled


def test_a_trade_smaller_than_one_share_is_reported_not_hidden():
    """Under a whole-share policy this trade cannot happen. It still belongs on
    the blotter: the position is off target and the reason is visible."""
    r = plan(
        {"A": 0.5, "B": 0.5},
        {"A": 0.5001, "B": 0.4999},
        nav=100_000.0,
        policy=SharePolicy.WHOLE,
    )
    assert_cash_closes(r)
    assert r.lines, "the untradeable difference is still shown"
    assert all(l.delta_notional == 0.0 for l in r.lines)
    assert any("one share" in w for w in r.warnings)


# ============================================================ refusals


def test_no_nav_means_no_blotter_rather_than_a_blotter_of_zeroes():
    r = plan({"A": 0.5}, {"A": 0.6}, nav=0.0)
    assert r.status is TransitionStatus.INVALID_NAV
    assert r.lines == ()
    assert "portfolio value" in r.note


def test_a_missing_price_withholds_the_share_count_and_nothing_else():
    """Notional and cash are weight arithmetic and need no price. The quantity
    does, and a guessed one would be inventing the trade size."""
    r = plan({"A": 0.5, "D": 0.5}, {"A": 0.7, "D": 0.3}, prices={"A": 100.0})
    assert r.status is TransitionStatus.MISSING_PRICES
    assert r.status.usable
    assert_cash_closes(r)

    unpriced = line(r, "D")
    assert unpriced.price is None
    assert unpriced.delta_quantity is None
    assert unpriced.delta_notional == pytest.approx(-200_000.0)
    assert "D" in r.unpriced
    assert any("stored close" in w for w in r.warnings)


def test_two_empty_versions_are_not_an_error():
    r = plan({}, {})
    assert r.status is TransitionStatus.EMPTY_VERSION


# ============================================================ turnover


def test_turnover_is_one_way_and_both_halves_are_reported():
    """Half the traded notional over NAV, and the parts are shown so the
    convention is checkable rather than trusted."""
    r = plan({"A": 0.5, "B": 0.5}, {"A": 0.9, "B": 0.1})
    assert r.buy_notional == pytest.approx(400_000.0)
    assert r.sell_notional == pytest.approx(400_000.0)
    assert r.traded_notional == pytest.approx(800_000.0)
    assert r.turnover == pytest.approx(0.40)
    assert r.as_dict()["turnover_convention"] == "one_way_half_traded_notional_over_nav"


def test_a_full_liquidation_is_fifty_percent_one_way_turnover():
    """Everything sold and nothing bought: 100% of the book traded once, which
    is 50% under a one-way convention. The number that most exposes a mixed
    convention."""
    r = plan({"A": 1.0}, {})
    assert r.traded_notional == pytest.approx(1_000_000.0)
    assert r.turnover == pytest.approx(0.50)


# ============================================================ what it is not


def test_the_plan_carries_no_field_a_suggestion_could_live_in():
    """§35. Nothing here may improve the target — that is Phase 8's optimiser.

    Structural rather than documented: there is no `suggested`, `optimal`,
    `recommended` or `proposed_weight` anywhere in the payload, so a later change
    that wanted to add one would have to add the field first.
    """
    payload = plan({"A": 0.5, "B": 0.5}, {"A": 0.6, "B": 0.4}).as_dict()
    blob = repr(payload).lower()
    for word in ("suggest", "optimal", "optimi", "recommend", "should_"):
        assert word not in blob, f"the blotter payload contains {word!r}"


def test_both_sides_are_pinned_versions():
    r = plan({"A": 0.5}, {"A": 0.6})
    assert r.source_version_id == "v1" and r.target_version_id == "v2"
    assert r.as_dict()["source"]["version_no"] == 1
    assert r.as_dict()["target"]["version_no"] == 2


def test_every_quantity_reaching_the_payload_is_finite():
    r = plan({"A": 0.5, "B": -0.5}, {"A": 1.5, "C": -0.9})
    for value in _numbers(r.as_dict()):
        assert math.isfinite(value)


def _numbers(node):
    if isinstance(node, dict):
        for v in node.values():
            yield from _numbers(v)
    elif isinstance(node, list):
        for v in node:
            yield from _numbers(v)
    elif isinstance(node, float):
        yield node
