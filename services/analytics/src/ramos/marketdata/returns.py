"""Return-series construction.

The one place that turns prices plus corporate actions into the return series every
analytic depends on. Because the vendor's adjustment basis varies by security
(finding 02), the basis is an explicit input here, never an assumption.

Total return on an ex-dividend date:

    r_t = (P_t + D_t) / P_{t-1} - 1

which adds back the price drop caused by the distribution. Applying this to a series
that already embeds dividends would double-count, so it is gated on the classified
basis and refused outright for UNKNOWN.
"""

from __future__ import annotations

from collections.abc import Sequence

from .corporate_actions import dividends_by_ex_date
from .normalize import detect_price_discontinuities
from .types import AdjustmentBasis, Dividend, PriceBar, ReturnSeries


class QuarantinedSeriesError(RuntimeError):
    """Raised when a total-return series is requested for an unclassified security.

    Deliberately an error rather than a silent fallback: quietly serving a
    price-return series where total return was requested is the exact failure mode
    the reconciliation layer exists to prevent.
    """


def build_return_series(
    ticker: str,
    bars: Sequence[PriceBar],
    dividends: Sequence[Dividend],
    source_basis: AdjustmentBasis,
    target_basis: AdjustmentBasis = AdjustmentBasis.TOTAL_RETURN,
    *,
    allow_unknown_basis: bool = False,
) -> ReturnSeries:
    """Build a daily return series on `target_basis`.

    Raises QuarantinedSeriesError if the source basis is UNKNOWN and total return was
    requested, unless `allow_unknown_basis` is set (which downgrades to price return
    and records a flag).
    """
    if target_basis is AdjustmentBasis.UNKNOWN:
        raise ValueError("target_basis cannot be UNKNOWN")
    if len(bars) < 2:
        return ReturnSeries(
            ticker=ticker,
            days=(),
            returns=(),
            basis=target_basis,
            source_basis=source_basis,
            dividends_applied=False,
            flags=("insufficient_history",),
        )

    flags: list[str] = []
    days = [bar.day for bar in bars]
    closes = [bar.close for bar in bars]

    apply_dividends = False

    if target_basis is AdjustmentBasis.TOTAL_RETURN:
        if source_basis is AdjustmentBasis.PRICE_RETURN:
            apply_dividends = True
        elif source_basis is AdjustmentBasis.TOTAL_RETURN:
            # Already total return; adding dividends would double-count.
            flags.append("source_already_total_return")
        else:
            if not allow_unknown_basis:
                raise QuarantinedSeriesError(
                    f"{ticker}: adjustment basis is UNKNOWN, so a total-return series "
                    "cannot be built safely. Resolve via reconciliation or pass "
                    "allow_unknown_basis=True to accept a price-return series."
                )
            flags.append("unknown_basis_downgraded_to_price_return")
            target_basis = AdjustmentBasis.PRICE_RETURN

    div_map = dividends_by_ex_date(dividends) if apply_dividends else {}

    out_days = []
    out_returns = []
    dividends_used = 0

    for i in range(1, len(closes)):
        prev = closes[i - 1]
        if prev <= 0:
            continue
        day = days[i]
        numerator = closes[i]
        if apply_dividends:
            amount = div_map.get(day)
            if amount:
                numerator += amount
                dividends_used += 1
        out_days.append(day)
        out_returns.append(numerator / prev - 1.0)

    if apply_dividends:
        if dividends_used:
            flags.append(f"dividends_applied:{dividends_used}")
        else:
            flags.append("no_dividends_in_window")

    breaks = detect_price_discontinuities(days, closes)
    if breaks:
        flags.append(f"price_discontinuities:{len(breaks)}")

    return ReturnSeries(
        ticker=ticker,
        days=tuple(out_days),
        returns=tuple(out_returns),
        basis=target_basis,
        source_basis=source_basis,
        dividends_applied=apply_dividends and dividends_used > 0,
        flags=tuple(flags),
    )


def cumulative_return(returns: Sequence[float]) -> float:
    """Compound a return series. Product form, not a sum of logs, to stay exact."""
    total = 1.0
    for r in returns:
        total *= 1.0 + r
    return total - 1.0


def growth_of_one(returns: Sequence[float]) -> list[float]:
    """Wealth index starting at 1.0, one value per return observation."""
    out: list[float] = []
    level = 1.0
    for r in returns:
        level *= 1.0 + r
        out.append(level)
    return out
