"""Synthetic series with a KNOWN adjustment basis.

The reconciliation classifier is the load-bearing piece of Phase 0, and testing it
against live data can only ever confirm what we already believe. Here we construct
series where the truth is known by construction, so the classifier can be checked
rather than merely observed.

Construction:
  1. Generate a deterministic "true" price path (seeded, no randomness at import).
  2. Choose quarterly ex-dates and dividend amounts.
  3. PRICE-ONLY series  : on each ex-date the price drops by the dividend.
  4. TOTAL-RETURN series: back-adjust every prior price by prod(1 - D/P), which is
     exactly what a vendor's dividend-adjusted history looks like.
"""

from __future__ import annotations

import math
import random
from datetime import date, timedelta

from ramos.marketdata.types import Dividend, PriceBar, Split


def _business_days(start: date, count: int) -> list[date]:
    days: list[date] = []
    day = start
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return days


def make_price_path(
    n: int = 1500,
    start: date = date(2015, 1, 2),
    start_price: float = 100.0,
    daily_vol: float = 0.012,
    daily_drift: float = 0.0003,
    seed: int = 7,
) -> tuple[list[date], list[float]]:
    """Deterministic geometric random walk, rounded to cents like a real quote."""
    rng = random.Random(seed)
    days = _business_days(start, n)
    prices = [start_price]
    for _ in range(1, n):
        shock = rng.gauss(0.0, 1.0)
        step = math.exp(daily_drift - 0.5 * daily_vol**2 + daily_vol * shock)
        prices.append(round(prices[-1] * step, 2))
    return days, prices


def quarterly_ex_dates(days: list[date], every: int = 63) -> list[date]:
    """Roughly quarterly ex-dates (63 business days ~ one quarter)."""
    return [days[i] for i in range(every, len(days), every)]


def build_price_only(
    days: list[date],
    base_prices: list[float],
    annual_yield: float = 0.03,
) -> tuple[list[PriceBar], list[Dividend]]:
    """A series where dividends cause a real price drop on each ex-date.

    This is what an UNADJUSTED (price-return) vendor series looks like.
    """
    ex_dates = set(quarterly_ex_dates(days))
    per_quarter = annual_yield / 4.0

    bars: list[PriceBar] = []
    dividends: list[Dividend] = []
    cumulative_drop = 1.0
    prev_close: float | None = None

    for day, price in zip(days, base_prices, strict=True):
        # The drop occurs ON the ex-date: the security trades without the
        # distribution from that morning, so the ex-date's own return carries -D/P.
        if day in ex_dates and prev_close is not None:
            amount = round(prev_close * per_quarter, 4)
            dividends.append(
                Dividend(ex_date=day, amount=amount, amount_on_current_basis=amount)
            )
            cumulative_drop *= 1.0 - per_quarter

        adjusted = round(price * cumulative_drop, 2)
        bars.append(
            PriceBar(day=day, open=adjusted, high=adjusted, low=adjusted, close=adjusted, volume=1e6)
        )
        prev_close = adjusted

    return bars, dividends


def build_total_return(
    days: list[date],
    base_prices: list[float],
    annual_yield: float = 0.03,
) -> tuple[list[PriceBar], list[Dividend]]:
    """A back-adjusted series: dividends removed from the price path.

    Historical closes are scaled by the product of (1 - D/P) for all FUTURE ex-dates,
    so the factor decays to 1.0 at the end of the series. This reproduces the pattern
    observed on AAPL (0.8917 -> 0.9773 -> 1.0000).
    """
    price_bars, dividends = build_price_only(days, base_prices, annual_yield)
    per_quarter = annual_yield / 4.0
    ex_dates = {d.ex_date for d in dividends}

    # factor[i] = prod over ex-dates strictly after day i of (1 - D/P)
    n = len(price_bars)
    factors = [1.0] * n
    running = 1.0
    for i in range(n - 1, -1, -1):
        factors[i] = running
        if price_bars[i].day in ex_dates:
            running *= 1.0 - per_quarter

    bars: list[PriceBar] = []
    for bar, factor in zip(price_bars, factors, strict=True):
        # Standard back-adjustment: historical closes are scaled DOWN by the product of
        # future (1 - D/P), so the factor decays to 1.0 at the present. Deliberately not
        # rounded — scaling by a non-integer factor is exactly what leaves the long
        # decimals the precision detector looks for.
        close = bar.close * factor
        bars.append(
            PriceBar(day=bar.day, open=close, high=close, low=close, close=close, volume=bar.volume)
        )

    return bars, dividends


def with_split(
    bars: list[PriceBar],
    dividends: list[Dividend],
    split_date: date,
    factor: float = 4.0,
) -> tuple[list[PriceBar], list[Dividend], list[Split]]:
    """Apply a back-adjusted split: divide all bars before `split_date` by `factor`.

    Mirrors vendor behavior, where historical prices are restated onto today's shares.
    """
    out_bars: list[PriceBar] = []
    for bar in bars:
        if bar.day < split_date:
            close = bar.close / factor
            out_bars.append(
                PriceBar(
                    day=bar.day,
                    open=close,
                    high=close,
                    low=close,
                    close=close,
                    volume=bar.volume * factor,
                )
            )
        else:
            out_bars.append(bar)

    # Dividend amounts stay in their own era's basis, as the vendor reports them.
    out_divs: list[Dividend] = []
    for div in dividends:
        if div.ex_date < split_date:
            out_divs.append(
                Dividend(
                    ex_date=div.ex_date,
                    amount=div.amount,
                    amount_on_current_basis=div.amount / factor,
                )
            )
        else:
            out_divs.append(div)

    return out_bars, out_divs, [Split(effective_date=split_date, factor=factor)]
