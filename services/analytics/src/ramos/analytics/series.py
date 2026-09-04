"""The canonical portfolio return series. The one place a portfolio gets a history.

Everything Phase 2 reports — cumulative return, volatility, drawdown, Sharpe,
contribution — is a function of the object this module produces. Nothing else is
allowed to reconstruct portfolio history, because a CAGR built one way and a
volatility built another disagree silently and neither can be shown to be wrong.

The model is a **value path**, not a weight path
---------------------------------------------------------------------------
Weights are what a person specifies and what the screen shows, but they are the
wrong thing to iterate on: renormalizing weights every day loses the distinction
between a book that drifted and a book that was rebalanced, and it goes wrong
outright once signed weights do not total one.

So the engine tracks value. Wealth starts at 1.0, split into one bucket per
holding plus a residual::

    v_i(0) = target_i                      signed weight, a fraction
    v_c(0) = 1 - sum(target_i)             cash, or a long/short residual

Each day every security bucket grows by that security's return and the residual
does not grow at all::

    v_i(t+1) = v_i(t) * (1 + r_i(t))
    v_c(t+1) = v_c(t)

The portfolio return is the change in total wealth, and the start-of-day weight
is the bucket's share of it::

    W(t)   = sum_i v_i(t) + v_c(t)
    w_i(t) = v_i(t) / W(t)
    r_p(t) = W(t+1) / W(t) - 1

Two properties fall out of that rather than being asserted on top of it:

* ``r_p(t) == sum_i w_i(t) * r_i(t)`` exactly, because the residual is constant.
  This is what makes contribution reconcile instead of nearly reconcile.
* Cash dilutes correctly. A book that is 95% invested earns 95% of its holdings'
  return, without anyone remembering to scale it.

Cash is held at a zero yield. That is a convention, not an oversight: the stored
``cash_position.yield_assumption`` is not populated by anything today, and paying
an assumed yield the user never entered would manufacture return.

Rebalancing
---------------------------------------------------------------------------
A rebalance resets the buckets to the target proportions of whatever wealth
exists at that moment::

    v_i(t) = target_i * W(t)
    v_c(t) = (1 - sum(target_i)) * W(t)

Wealth is preserved exactly across the reset — Phase 2 models no transaction
cost, spread or tax, and inventing one would be a number nobody asked for.

**Timing.** The reset happens at the close of the prior session, so it is in
force for the whole of the first day it applies to. Equivalently: a rebalance
dated D shapes D's return.

**Boundaries.** ``monthly``, ``quarterly`` and ``annual`` reset on the first
trading day of each new calendar period. If a period begins on a weekend or a
holiday the reset lands on the next session, because that is the first day it
could actually have been traded.

**Inception is not a rebalance.** Opening the book at its target weights is what
starting means. Counting it would make a never-rebalance portfolio report one
rebalance, so ``rebalance_days`` excludes the first day by construction.

**Threshold.** ``threshold`` resets on the first day whose start-of-day weights
sit more than the stored tolerance away from target, measured as the largest
absolute per-holding deviation. The test reads only weights implied by returns
that have already happened, so it cannot look ahead.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date

from ramos.analytics.types import PortfolioSeries
from ramos.portfolio.types import RebalancePolicy


class UnsupportedRebalancePolicy(ValueError):
    """Raised for a policy the engine does not implement.

    Deliberately an error. Falling back to buy-and-hold for an unrecognised
    policy would answer a question nobody asked and label the answer with the
    policy that was requested.
    """


#: Policies whose reset dates come from the calendar, and the function that maps
#: a day to the period it belongs to. A reset fires on the first session whose
#: key differs from the previous session's.
_PERIOD_KEY = {
    RebalancePolicy.MONTHLY: lambda d: (d.year, d.month),
    RebalancePolicy.QUARTERLY: lambda d: (d.year, (d.month - 1) // 3),
    RebalancePolicy.ANNUAL: lambda d: (d.year,),
}


def rebalance_days(
    days: Sequence[date], policy: RebalancePolicy
) -> tuple[date, ...]:
    """Calendar reset dates for a policy, excluding inception.

    Exposed on its own so the schedule can be asserted directly in a test rather
    than inferred from the weight path it produces.
    """
    if policy in (RebalancePolicy.NONE, RebalancePolicy.THRESHOLD):
        return ()
    key = _PERIOD_KEY.get(policy)
    if key is None:
        raise UnsupportedRebalancePolicy(f"unsupported rebalance policy: {policy}")
    if len(days) < 2:
        return ()
    out = [day for prev, day in zip(days, days[1:]) if key(day) != key(prev)]
    return tuple(out)


def build_portfolio_series(
    *,
    days: Sequence[date],
    asset_returns: Mapping[str, Sequence[float]],
    target_weights: Mapping[str, float],
    policy: RebalancePolicy = RebalancePolicy.QUARTERLY,
    threshold_bps: int | None = None,
) -> PortfolioSeries:
    """Turn aligned per-security returns plus weights and a policy into one series.

    `days` and every column of `asset_returns` must already be aligned onto the
    same calendar — that is `marketdata.calendar.align_series`' job, and doing it
    again here would be a second interpretation of the window.

    **Precondition: `target_weights` are signed fractions of net asset value.**
    The engine reads `1 - sum(target_weights)` as the cash share, so a weight
    vector normalized on any other base silently books the difference as cash.
    Model portfolios satisfy this because validation requires their weights to
    total one; share-quantity portfolios satisfy it because
    `weights_from_quantities` divides by NAV. A gross-normalized vector does not,
    and would dilute every figure downstream.

    Tickers in `target_weights` with no return column are ignored rather than
    assumed flat: a holding with no history is a fact for the caller to report,
    not a zero-return position to invent.
    """
    tickers = tuple(sorted(t for t in target_weights if t in asset_returns))
    n = len(days)

    for ticker in tickers:
        if len(asset_returns[ticker]) != n:
            raise ValueError(
                f"{ticker}: {len(asset_returns[ticker])} returns for {n} days — "
                "series must be aligned before they reach the engine"
            )

    targets = {t: float(target_weights[t]) for t in tickers}
    invested = sum(targets.values())
    cash_target = 1.0 - invested

    if not tickers or n == 0:
        return PortfolioSeries(
            days=tuple(days),
            returns=tuple(0.0 for _ in days),
            tickers=(),
            weights={},
            contributions={},
            asset_returns={},
            rebalance_days=(),
            cash_weights=tuple(1.0 for _ in days),
            target_weights=dict(targets),
        )

    scheduled = set(rebalance_days(days, policy))
    if policy is RebalancePolicy.THRESHOLD:
        if not threshold_bps or threshold_bps <= 0:
            raise UnsupportedRebalancePolicy(
                "threshold rebalancing needs a positive drift tolerance in basis points"
            )
        tolerance = threshold_bps / 10_000.0
    else:
        tolerance = None

    # Value buckets. Wealth starts at exactly 1.0 so weights and values coincide
    # on day one and the arithmetic below needs no separate normalization step.
    values = dict(targets)
    cash = cash_target

    weight_path: dict[str, list[float]] = {t: [] for t in tickers}
    contribution_path: dict[str, list[float]] = {t: [] for t in tickers}
    cash_path: list[float] = []
    portfolio_returns: list[float] = []
    fired: list[date] = []

    for i, day in enumerate(days):
        wealth = sum(values.values()) + cash

        # A book whose value has reached zero or gone negative has no weights to
        # speak of: every weight would be a division by that. From here the series
        # reports flat zeros and the buckets are left untouched, so nothing
        # downstream sees a NaN.
        #
        # Note this is not a floor of -100%. A leveraged or short book can lose
        # more than it holds, and the day that takes wealth through zero records
        # whatever it actually was — the drawdown curve is allowed to read below
        # -100% because that is what happened.
        if wealth <= 0.0:
            for t in tickers:
                weight_path[t].append(0.0)
                contribution_path[t].append(0.0)
            cash_path.append(0.0)
            portfolio_returns.append(0.0)
            continue

        reset = False
        if i > 0:
            if day in scheduled:
                reset = True
            elif tolerance is not None:
                drift = max(
                    abs(values[t] / wealth - targets[t]) for t in tickers
                )
                reset = drift > tolerance

        if reset:
            values = {t: targets[t] * wealth for t in tickers}
            cash = cash_target * wealth
            fired.append(day)

        opening = {t: values[t] / wealth for t in tickers}
        for t in tickers:
            weight_path[t].append(opening[t])
            contribution_path[t].append(opening[t] * asset_returns[t][i])
        cash_path.append(cash / wealth)

        for t in tickers:
            values[t] = values[t] * (1.0 + asset_returns[t][i])
        # Cash does not compound: a yield the user never entered is not income.

        closing = sum(values.values()) + cash
        portfolio_returns.append(closing / wealth - 1.0)

    return PortfolioSeries(
        days=tuple(days),
        returns=tuple(portfolio_returns),
        tickers=tickers,
        weights={t: tuple(v) for t, v in weight_path.items()},
        contributions={t: tuple(v) for t, v in contribution_path.items()},
        asset_returns={t: tuple(asset_returns[t]) for t in tickers},
        rebalance_days=tuple(fired),
        cash_weights=tuple(cash_path),
        target_weights=dict(targets),
    )


def net_asset_value(
    quantities: Mapping[str, float],
    prices: Mapping[str, float],
    *,
    cash: float = 0.0,
) -> float | None:
    """What the book is worth on the valuation day. `None` if nothing can be priced.

    Net, not gross: a short is a liability and subtracts. This is the denominator
    the return engine needs, and it is reported separately from the weights so a
    caller can refuse a non-positive one rather than dividing by it.
    """
    values = [
        float(q) * float(prices[t])
        for t, q in quantities.items()
        if prices.get(t) is not None
    ]
    if not values:
        return None
    return sum(values) + cash


def weights_from_quantities(
    quantities: Mapping[str, float],
    prices: Mapping[str, float],
    *,
    cash: float = 0.0,
) -> dict[str, float]:
    """Convert share quantities to weights using prices from one valuation day.

    This is how a share-quantity portfolio enters the same engine a model
    portfolio uses, and it is the only place the two modes differ.

    Shares are **not** treated as fixed weights. They are valued at real prices
    from a stated day — the first day of the analysis window — and the resulting
    weights then drift and rebalance exactly like any other. Because the stored
    closes are split-adjusted onto today's share basis, today's share count
    multiplied by a historical adjusted price is the economically correct
    position value rather than a unit mismatch.

    With a `none` policy this reproduces holding the shares themselves untouched
    for the whole window, which is what an actual portfolio usually means. With a
    periodic policy it answers the question the portfolio's own policy asks.

    **Divides by net asset value, not by gross exposure**, and the distinction is
    not cosmetic. `portfolio.weights.weights_from_positions` normalizes by gross
    because it feeds a holdings table, where a near-zero net denominator would
    render weights of several hundred percent. This function feeds the return
    engine, which reads the residual `1 - sum(weights)` as cash — an identity that
    only holds when the weights are fractions of NAV.

    On a gross basis the two disagree the moment a short exists. A book that is
    $100 long and $50 short normalizes on gross to +0.667 / -0.333, whose residual
    of 0.667 the engine would hold as idle cash: two thirds of a portfolio that
    has no cash at all, diluting every return, volatility and drawdown that
    follows. On a NAV basis the same book is +2.0 / -1.0, the residual is zero,
    and a 10% gain on the long leg correctly reports +20% rather than +6.7%.

    Returns `{}` when nothing can be priced or when NAV is not positive. A book
    worth nothing or less has no return series — the percentage change of a
    non-positive base is not a number anyone should be shown — so the caller
    reports that rather than the engine inventing one.
    """
    values = {
        t: float(q) * float(prices[t])
        for t, q in quantities.items()
        if prices.get(t) is not None
    }
    if not values:
        return {}
    nav = sum(values.values()) + cash
    if nav <= 0.0:
        return {}
    return {t: v / nav for t, v in values.items()}


def wealth_index(returns: Sequence[float], *, start: float = 1.0) -> list[float]:
    """Compounded wealth, one value per return observation.

    Every drawdown figure is read off this path rather than off the returns, so
    that "the deepest fall from a previous peak" means what it says instead of
    meaning "the worst single day".
    """
    out: list[float] = []
    level = start
    for r in returns:
        level *= 1.0 + r
        out.append(level)
    return out
