"""The trade blotter: what moves one pinned version into another pinned version.

Not execution. No orders, no fills, no broker, no venue. Both books already
exist; this module computes the difference between them at one price snapshot and
reports what that difference costs in cash and turnover. There is no field for a
suggested weight and no code path that could produce one — choosing what B should
be is Phase 8's optimiser, and the surest way to leak it into Phase 7 would be a
function here that took A and returned a better A.

The arithmetic, stated once, in NAV fractions with signs:

    Δwᵢ = w_B,ᵢ − w_A,ᵢ
    notionalᵢ = Δwᵢ · NAV
    quantityᵢ = notionalᵢ / priceᵢ
    cash effectᵢ = −notionalᵢ

Signed weights make shorts fall out correctly with no special case, which is the
whole reason for using them. A short going from −20% to −5% has Δw = +15%: a BUY,
of a size that covers three quarters of the position, spending cash. A short going
from −20% to −35% has Δw = −15%: a SELL that *raises* cash. Any implementation
that reasoned about "reducing a position" rather than about the sign would get one
of those two backwards, and on a hedged book it would get them backwards in
exactly the situation the hedge exists for.

Cash closes exactly, and it is worth writing out why rather than trusting it:

    proceeds − cost = −Σ notionalᵢ = (Σw_A − Σw_B) · NAV
    ending = (1 − Σw_A)·NAV + (Σw_A − Σw_B)·NAV = (1 − Σw_B)·NAV = target

That identity holds for any weights, levered or hedged, because it is the same
`cash = 1 − Σw` identity the return engine uses.

`CashReconciliation` checks it — but note *how*, because the first attempt did
not check anything. Comparing `starting + proceeds − cost` against an
`ending_cash` defined as `starting + proceeds − cost` is `a − a`: it returns zero
for every input, including a wrong one. The check that means something compares
the **cash column** against the **position column**: portfolio value minus every
holding valued share by share after the trade, via `_positions_cash`, which never
reads a notional. Those two share no term, so a quantity that disagrees with its
own notional shows up.

What neither route can catch is a weight vector that was already wrong when it
arrived — gross-normalised input is internally consistent and both routes agree
with it. That defence belongs upstream, in `pipeline.transition.version_weights`,
which is the only place weights are resolved. Three separate phases of this
project produced a phantom cash position by mixing a gross basis with a net one,
and each time the arithmetic looked right until someone checked it against
something genuinely different.
"""

from __future__ import annotations

import math
from collections.abc import Mapping

from ramos.deliverables.types import (
    CashReconciliation,
    SharePolicy,
    TradeAction,
    TradeIntent,
    TradeLine,
    TransitionPlan,
    TransitionStatus,
)

#: Weight changes below this are not trades. Half a basis point, the same
#: threshold the Analytics screen uses to decide a drift is worth a colour.
MINIMUM_TRADE_WEIGHT = 5e-5

#: Cash reconciliation tolerance, as a fraction of NAV. Floating-point summation
#: over a few dozen weights lands many orders of magnitude inside this; anything
#: that does not is an accounting error rather than rounding.
CASH_TOLERANCE_FRACTION = 1e-9


def plan(
    *,
    source_weights: Mapping[str, float],
    target_weights: Mapping[str, float],
    prices: Mapping[str, float],
    nav: float,
    valuation_date: str,
    source_portfolio_id: str,
    target_portfolio_id: str,
    source_version_id: str | None = None,
    source_version_no: int | None = None,
    target_version_id: str | None = None,
    target_version_no: int | None = None,
    share_policy: SharePolicy = SharePolicy.FRACTIONAL,
    nav_source: str = "",
) -> TransitionPlan:
    """Build the blotter. Pure: no database, no clock, no price lookup.

    `source_weights` and `target_weights` are **signed NAV fractions** — the same
    convention the analytics engine consumes, where a short is negative and cash
    is the residual `1 − Σw`. Passing a gross-normalised vector here would book a
    phantom cash position exactly as it does in Phase 2 and Phase 6, so the
    pipeline resolves both sides through the NAV-basis helper and nothing else.
    """
    if not math.isfinite(nav) or nav <= 0.0:
        return TransitionPlan(
            status=TransitionStatus.INVALID_NAV,
            source_portfolio_id=source_portfolio_id,
            source_version_id=source_version_id,
            source_version_no=source_version_no,
            target_portfolio_id=target_portfolio_id,
            target_version_id=target_version_id,
            target_version_no=target_version_no,
            valuation_date=valuation_date,
            nav=0.0,
            nav_source=nav_source,
            share_policy=share_policy,
            note=(
                "No blotter: a transition needs a portfolio value to turn weight "
                "changes into trades, and none was supplied or derivable."
            ),
        )

    if not source_weights and not target_weights:
        return TransitionPlan(
            status=TransitionStatus.EMPTY_VERSION,
            source_portfolio_id=source_portfolio_id,
            source_version_id=source_version_id,
            source_version_no=source_version_no,
            target_portfolio_id=target_portfolio_id,
            target_version_id=target_version_id,
            target_version_no=target_version_no,
            valuation_date=valuation_date,
            nav=nav,
            nav_source=nav_source,
            share_policy=share_policy,
            note="Neither version holds anything, so there is nothing to move.",
        )

    tickers = sorted(set(source_weights) | set(target_weights))
    lines: list[TradeLine] = []
    unpriced: list[str] = []
    warnings: list[str] = []

    buy_cost = 0.0
    sell_proceeds = 0.0
    #: Weight the plan asked to move and did not: rounded away under `WHOLE`, or
    #: below `MINIMUM_TRADE_WEIGHT` under either policy. Tracked because the
    #: target weights are then not reached, and a plan that did not say so would
    #: be claiming a fill it never computed. Review found the skip untracked: a
    #: 0.004-point drift on a ten-million book left forty dollars unaccounted for
    #: with no ticker attached to it.
    unplaced_weight = 0.0
    skipped: list[str] = []
    #: The most rounding could account for: one share of each traded name.
    expected_slack = 0.0

    for ticker in tickers:
        w_a = float(source_weights.get(ticker, 0.0) or 0.0)
        w_b = float(target_weights.get(ticker, 0.0) or 0.0)
        delta_w = w_b - w_a
        if abs(delta_w) < MINIMUM_TRADE_WEIGHT:
            if delta_w:
                unplaced_weight += delta_w
                skipped.append(ticker)
            continue

        price = prices.get(ticker)
        priced = (
            price is not None
            and not isinstance(price, bool)
            and math.isfinite(float(price))
            and float(price) > 0.0
        )
        px = float(price) if priced else None
        if not priced:
            unpriced.append(ticker)

        start_q = (w_a * nav / px) if px else None
        target_q = (w_b * nav / px) if px else None
        delta_q = (delta_w * nav / px) if px else None
        residual_w = 0.0

        if share_policy is SharePolicy.WHOLE and delta_q is not None:
            # Truncate the *traded* quantity toward zero: rounding may shrink a
            # trade but never invent share of one. The weight it fails to place
            # is reported per line and reappears as cash, because a blotter that
            # rounded and then printed the untouched target weight would be
            # claiming a fill it did not compute.
            whole = math.floor(abs(delta_q))
            placed = math.copysign(whole, delta_q) if whole else 0.0
            unplaced_q = delta_q - placed
            residual_w = unplaced_q * (px or 0.0) / nav
            delta_q = placed
            target_q = (start_q or 0.0) + placed
            expected_slack += px or 0.0
            if whole == 0:
                warnings.append(
                    f"{ticker}: the trade is smaller than one share, so under a "
                    "whole-share policy nothing is traded."
                )

        # The notional actually traded, after any rounding. Everything
        # downstream — cash, turnover, tax — reads this rather than the intent,
        # so a rounded plan reconciles against what it would really do.
        traded_w = delta_w - residual_w
        notional = traded_w * nav
        unplaced_weight += residual_w

        if abs(notional) <= 0.0:
            # A rounded-away trade still belongs on the blotter: the position is
            # off target and the reason is visible. It moves no cash.
            action = TradeAction.BUY if delta_w > 0 else TradeAction.SELL
            lines.append(
                TradeLine(
                    ticker=ticker,
                    action=action,
                    intent=_intent(w_a, w_b),
                    price=px,
                    start_weight=w_a,
                    target_weight=w_b,
                    start_quantity=start_q,
                    target_quantity=target_q,
                    delta_quantity=delta_q,
                    delta_notional=0.0,
                    cash_impact=0.0,
                    residual_weight=residual_w,
                    note="Rounded away: below one share.",
                )
            )
            continue

        action = TradeAction.BUY if notional > 0 else TradeAction.SELL
        if action is TradeAction.BUY:
            buy_cost += notional
        else:
            sell_proceeds += -notional

        lines.append(
            TradeLine(
                ticker=ticker,
                action=action,
                intent=_intent(w_a, w_b),
                price=px,
                start_weight=w_a,
                target_weight=w_b,
                start_quantity=start_q,
                target_quantity=target_q,
                delta_quantity=delta_q,
                delta_notional=notional,
                cash_impact=-notional,
                residual_weight=residual_w,
                note="" if px else "No stored close: notional only.",
            )
        )

    starting_cash = (1.0 - math.fsum(source_weights.values())) * nav
    target_cash = (1.0 - math.fsum(target_weights.values())) * nav

    # Route one: the cash column.
    ending_cash = starting_cash + sell_proceeds - buy_cost

    cash = CashReconciliation(
        starting_cash=starting_cash,
        sell_proceeds=sell_proceeds,
        buy_cost=buy_cost,
        ending_cash=ending_cash,
        # Route two: the quantity and price columns. Deliberately never reads a
        # notional, so the two figures can actually disagree.
        positions_cash=_positions_cash(lines, source_weights, prices, nav),
        target_cash=target_cash,
        tolerance=CASH_TOLERANCE_FRACTION * nav,
        exact_target=(
            share_policy is SharePolicy.FRACTIONAL and not skipped
        ),
        expected_slack=expected_slack + abs(unplaced_weight) * nav,
    )

    if unpriced:
        names = ", ".join(sorted(set(unpriced)))
        warnings.append(
            f"No stored close for {names}. The notional and the cash effect are "
            "exact — both are weight arithmetic — but the share count is withheld "
            "rather than guessed."
        )
    if skipped:
        names = ", ".join(sorted(set(skipped)))
        warnings.append(
            f"{names}: the weight change is under half a basis point, so no trade "
            "is shown. Those positions stay where they are, which is why the "
            "ending cash differs from the target version's by "
            f"{abs(unplaced_weight) * nav:,.2f}."
        )
    if share_policy is SharePolicy.WHOLE and abs(unplaced_weight) > MINIMUM_TRADE_WEIGHT:
        # Deliberately not "stays in cash". A rounded-down *buy* leaves money in
        # cash; a rounded-down *sell* leaves value in the position and the cash
        # ends up short. Describing both as cash left over is wrong half the time,
        # and on a book with both it is wrong about where the money is entirely.
        warnings.append(
            f"Whole-share rounding left {unplaced_weight * 100:.3f}% of the book "
            "unplaced — in cash where a buy was rounded down, in the position "
            "where a sell was. The target weights are not reached exactly, and "
            "each holding's residual says by how much."
        )
    if not cash.reconciled:
        warnings.append(
            "Cash does not reconcile. The cash column and the position values "
            "disagree, which is an accounting error in the blotter rather than a "
            "property of the portfolios."
        )

    if not lines:
        status = TransitionStatus.NO_TRADES
        note = (
            "No trades: both versions specify the same book to within half a "
            "basis point on every holding."
        )
    elif unpriced:
        status = TransitionStatus.MISSING_PRICES
        note = ""
    else:
        status = TransitionStatus.AVAILABLE
        note = ""

    return TransitionPlan(
        status=status,
        source_portfolio_id=source_portfolio_id,
        source_version_id=source_version_id,
        source_version_no=source_version_no,
        target_portfolio_id=target_portfolio_id,
        target_version_id=target_version_id,
        target_version_no=target_version_no,
        valuation_date=valuation_date,
        nav=nav,
        nav_source=nav_source,
        share_policy=share_policy,
        lines=_ordered(lines),
        cash=cash,
        unpriced=tuple(sorted(set(unpriced))),
        warnings=tuple(warnings),
        note=note,
    )


def _positions_cash(
    lines: list[TradeLine],
    source_weights: Mapping[str, float],
    prices: Mapping[str, float],
    nav: float,
) -> float | None:
    """Cash implied by valuing every position after the trade, share by share.

    The independent route. It reads `start_quantity`, `delta_quantity` and
    `price`, and never a notional or a weight change, so a quantity that does not
    match its own notional — the shape a rounding or sign mistake takes — makes
    the two figures differ.

    Returns None when a traded name has no price. A position cannot be valued
    without one, and quietly leaving it out would put the check back to comparing
    a number with itself.
    """
    traded = {l.ticker: l for l in lines}
    total = 0.0
    for ticker in set(source_weights) | set(traded):
        line = traded.get(ticker)
        if line is None:
            # Untouched, including anything below the trade threshold.
            total += float(source_weights.get(ticker, 0.0)) * nav
            continue
        if line.price is None or line.start_quantity is None or line.delta_quantity is None:
            return None
        total += (line.start_quantity + line.delta_quantity) * line.price
    return nav - total


def _intent(w_a: float, w_b: float) -> TradeIntent:
    """What the trade does to the position, from the two signed weights alone.

    Ten outcomes rather than two, because BUY and SELL do not distinguish the
    cases that matter on a book with shorts. Buying to cover and buying to open
    carry the same sign and opposite meanings, and a blotter row reading only
    "BUY" beside a short leg has told the reader almost nothing about what is
    happening to their hedge.
    """
    was_long = w_a > 0.0
    was_short = w_a < 0.0
    flat_before = not was_long and not was_short
    long_after = w_b > 0.0
    short_after = w_b < 0.0
    flat_after = not long_after and not short_after

    if flat_before:
        return TradeIntent.OPEN_LONG if long_after else TradeIntent.OPEN_SHORT
    if was_long:
        if flat_after:
            return TradeIntent.CLOSE_LONG
        if short_after:
            return TradeIntent.FLIP_TO_SHORT
        return TradeIntent.ADD_LONG if w_b > w_a else TradeIntent.TRIM_LONG
    # was short
    if flat_after:
        return TradeIntent.CLOSE_SHORT
    if long_after:
        return TradeIntent.FLIP_TO_LONG
    # More negative is a bigger short; less negative is a partial cover.
    return TradeIntent.ADD_SHORT if w_b < w_a else TradeIntent.COVER_SHORT


def _ordered(lines: list[TradeLine]) -> tuple[TradeLine, ...]:
    """Sells first, then buys, each by descending size.

    The order a transition is actually executed in, and the order that makes the
    cash column readable: proceeds accumulate before they are spent, so a reader
    following the rows down never sees the balance go somewhere it could not have
    gone.
    """
    return tuple(
        sorted(
            lines,
            key=lambda l: (
                0 if l.action is TradeAction.SELL else 1,
                -abs(l.delta_notional),
                l.ticker,
            ),
        )
    )
