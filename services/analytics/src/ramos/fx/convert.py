"""Converting amounts and returns between currencies. Pure.

The interesting function is `base_currency_returns`, and the reason it exists is
§66. A foreign holding's return to a base-currency investor is *not* the local
return: it is the local return, the FX return, and the interaction between them.

    1 + r_base = (1 + r_local) × (1 + r_fx)

so

    r_base = r_local + r_fx + r_local × r_fx

That third term is the interaction, and dropping it is the common shortcut. It is
small for a quiet day and not small for the days that matter: a stock down 20% in
a month the currency also fell 10% loses 28%, not 30%, and the two-point difference
is the whole of the reason the identity is written multiplicatively here rather
than added.

**Prices, not terminal values.** Converting only the closing market value and
leaving the history in local currency produces a return series that never saw the
currency move — the exact failure §66 names. This module converts the *return
series*, day by day, so every metric built from it downstream (volatility,
drawdown, correlation, and the covariance Phase 4 uses) is a base-currency figure
rather than a local one wearing a base-currency label.

**A missing rate is missing.** Every function returns `None` for a day it cannot
convert, and the count of such days travels back to the caller so a partial
conversion reports itself as partial.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import date

from ramos.fx.types import (
    Conversion,
    ConversionStatus,
    CurrencyStamp,
    FxBook,
    normalize,
)


def convert_amount(
    amount: float | None,
    base: str,
    quote: str,
    day: date,
    book: FxBook,
) -> Conversion:
    """One amount, from `base` into `quote`, on one day."""
    if amount is None or not math.isfinite(amount):
        return Conversion(None, None, ConversionStatus.NO_RATE, base, quote, day)

    from_code = normalize(base)
    to_code = normalize(quote)
    if from_code is None or to_code is None:
        return Conversion(
            None, None, ConversionStatus.UNKNOWN_CURRENCY, base or "", quote or "", day
        )

    if from_code == to_code:
        # Exact, and marked as the identity rather than as a conversion at a rate
        # of one. They are different facts: one means "no currency risk here", the
        # other means "we found a rate and it happened to be 1.0".
        return Conversion(amount, 1.0, ConversionStatus.IDENTITY, from_code, to_code, day)

    rate = book.rate(from_code, to_code, day)
    if rate is None:
        return Conversion(None, None, ConversionStatus.NO_RATE, from_code, to_code, day)
    return Conversion(amount * rate, rate, ConversionStatus.OK, from_code, to_code, day)


def base_currency_returns(
    local_returns: Sequence[float | None],
    fx_returns: Sequence[float | None],
) -> tuple[list[float | None], int]:
    """Combine a local return series with an FX return series.

    `(1 + r_local)(1 + r_fx) − 1`, term by term. A day missing either input is
    `None` — not the local return standing in, which would be the same as asserting
    the currency did not move that day.
    """
    if len(local_returns) != len(fx_returns):
        raise ValueError("return series must be the same length")

    out: list[float | None] = []
    missing = 0
    for local, fx in zip(local_returns, fx_returns):
        if local is None or fx is None:
            out.append(None)
            missing += 1
            continue
        combined = (1.0 + local) * (1.0 + fx) - 1.0
        out.append(combined if math.isfinite(combined) else None)
        if not math.isfinite(combined):
            missing += 1
    return out, missing


def decompose(local: float, fx: float) -> dict[str, float]:
    """Split a base-currency return into its three parts.

    For a screen that has to show why a holding up 5% locally is down 2% in the
    reporting currency. The parts sum exactly to the total, by construction.
    """
    interaction = local * fx
    return {
        "local": local,
        "fx": fx,
        "interaction": interaction,
        "total": local + fx + interaction,
    }


def convert_series(
    prices: Mapping[date, float],
    base: str,
    quote: str,
    book: FxBook,
) -> tuple[dict[date, float], list[date]]:
    """Convert a whole price series, returning the converted prices and the gaps.

    Prices rather than returns, because this is the upstream point §66 requires:
    the conversion has to happen before returns are computed, or the return series
    describes the local market and the currency conversion is a cosmetic relabel of
    the final number.
    """
    from_code = normalize(base)
    to_code = normalize(quote)
    if from_code is None or to_code is None:
        return {}, sorted(prices)

    if from_code == to_code:
        return dict(prices), []

    converted: dict[date, float] = {}
    gaps: list[date] = []
    for day, price in sorted(prices.items()):
        rate = book.rate(from_code, to_code, day)
        if rate is None:
            gaps.append(day)
            continue
        converted[day] = price * rate
    return converted, gaps


def stamp_for(
    base_currency: str,
    security_currencies: Sequence[str],
    book: FxBook,
    *,
    converted_days: int = 0,
    missing_days: int = 0,
) -> CurrencyStamp:
    """The provenance block every currency-aware payload carries (§69)."""
    codes = sorted({normalize(c) or "" for c in security_currencies} - {""})
    return CurrencyStamp(
        base_currency=normalize(base_currency) or "USD",
        security_currencies=tuple(codes or ["USD"]),
        fx_source=", ".join(book.pairs) if book.pairs else "none",
        converted_days=converted_days,
        missing_days=missing_days,
    )


#: What a currency-aware result does not claim (§68).
#:
#: Phase 4's covariance is estimated from the return series it is given. When those
#: returns are base-currency returns — which is what `base_currency_returns`
#: produces — currency risk is *inside* the estimate, because the FX move is part
#: of every observation. That is the correct integration and it is what this module
#: exists to make possible.
#:
#: What is still absent is a decomposition: the model cannot say how much of a
#: book's volatility is currency and how much is asset, because it never sees the
#: two separately. A screen may therefore say "this volatility includes currency
#: risk" and may not say "currency contributes N% of it".
FX_RISK_NOTE = (
    "When holdings are converted before returns are computed, currency movement is "
    "part of every observation the risk model sees — so modeled volatility already "
    "includes currency risk rather than omitting it. What the model cannot do is "
    "separate the two: there is no currency factor in the covariance, so no figure "
    "here says how much of the risk is the currency and how much is the asset."
)

#: What happens when no rate exists for a portfolio that needs one.
FX_MISSING_NOTE = (
    "Without a rate for a day, that day has no base-currency return. It is left out "
    "and counted, rather than filled with the previous day's rate or with 1.0. A "
    "series with gaps reports its coverage; it does not quietly become a shorter "
    "series that looks complete."
)
