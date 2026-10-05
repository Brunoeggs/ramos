"""Weight arithmetic.

Pure functions over holdings. Kept out of both the UI and the persistence layer because
these are the numbers every later phase builds on: risk contribution, drift, attribution
and rebalancing all start from a weight vector, and they must all agree on how it was
derived.

All weights are fractions (see `types`). Shorts carry a negative signed weight.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from ramos.portfolio.types import (
    ConstructionMode,
    Holding,
    SecurityFacts,
)

#: How far a weight total may sit from 1.0 and still be treated as balanced.
#: 1e-4 is one hundredth of a percentage point — loose enough that three holdings typed
#: as 33.33% each are accepted, tight enough that a genuinely missing 1% is caught.
WEIGHT_TOLERANCE = 1e-4


def weight_total(holdings: Sequence[Holding]) -> float:
    """Signed sum of target weights. Missing weights count as zero."""
    return sum(h.signed_weight or 0.0 for h in holdings)


def gross_weight(holdings: Sequence[Holding]) -> float:
    """Sum of absolute weights: 1.0 long-only, 1.6 for a 130/30."""
    return sum(abs(h.signed_weight or 0.0) for h in holdings)


def is_balanced(holdings: Sequence[Holding], *, tolerance: float = WEIGHT_TOLERANCE) -> bool:
    return abs(weight_total(holdings) - 1.0) <= tolerance


def normalize_weights(
    holdings: Sequence[Holding], *, budget: float = 1.0
) -> tuple[Holding, ...]:
    """Rescale target weights so the signed total is exactly `budget`.

    Proportional, so relative sizing is preserved — this is the "make it add up" action,
    not a reallocation. Returns holdings unchanged when the total is zero, since there is
    no meaningful way to scale nothing up to 100%.

    `budget` is the share of the book the securities are to fill: 1.0 for a book with
    no explicit cash, and `1 - cash_weight` for one that states cash. **It is the one
    definition of that rule**, called by the builder and by the JSON API alike, so
    "normalise" cannot mean one thing on a screen and another over HTTP.

    A non-positive budget is refused rather than applied. Scaling a long book by zero
    erases it and scaling by a negative number writes negative weights onto long
    holdings — a silently inverted portfolio where a refusal belongs. Validation
    rejects such a cash weight too; this is the second line, because this function is
    reachable from two entry points.
    """
    # `not (budget > 0)` rather than `budget <= 0`: NaN compares False to both, so
    # the naive form lets a NaN budget through and writes NaN weights.
    if not (budget > 0.0):
        return tuple(holdings)
    total = weight_total(holdings)
    if total == 0.0 or not holdings:
        return tuple(holdings)

    scaled = []
    for h in holdings:
        if h.target_weight is None:
            scaled.append(h)
            continue
        scaled.append(
            Holding(
                ticker=h.ticker,
                target_weight=abs(h.target_weight / total) * budget,
                quantity=h.quantity,
                cost_basis_per_share=h.cost_basis_per_share,
                entry_date=h.entry_date,
                side=h.side,
                asset_class_override=h.asset_class_override,
                notes=h.notes,
            )
        )
    return _absorb_rounding(tuple(scaled), budget=budget)


def _absorb_rounding(
    holdings: tuple[Holding, ...], *, budget: float = 1.0
) -> tuple[Holding, ...]:
    """Push float error into the largest holding so the total is exactly `budget`.

    Dividing by a total leaves the sum a few ULPs off, which then renders as a portfolio
    that stubbornly reads 99.99999% after the user clicked "normalize". Spreading the
    residual would perturb every row; putting it on the largest one is invisible.
    """
    total = weight_total(holdings)
    residual = budget - total
    if residual == 0.0:
        return holdings

    weighted = [i for i, h in enumerate(holdings) if h.target_weight is not None]
    if not weighted:
        return holdings

    biggest = max(weighted, key=lambda i: abs(holdings[i].target_weight or 0.0))
    target = holdings[biggest]
    sign = -1.0 if (target.signed_weight or 0.0) < 0 else 1.0
    adjusted = (target.target_weight or 0.0) + residual * sign
    return (
        holdings[:biggest]
        + (
            Holding(
                ticker=target.ticker,
                target_weight=adjusted,
                quantity=target.quantity,
                cost_basis_per_share=target.cost_basis_per_share,
                entry_date=target.entry_date,
                side=target.side,
                asset_class_override=target.asset_class_override,
                notes=target.notes,
            ),
        )
        + holdings[biggest + 1 :]
    )


def equal_weights(
    holdings: Sequence[Holding], *, budget: float = 1.0
) -> tuple[Holding, ...]:
    """Assign an equal share of `budget` to every holding.

    The usual starting point for a model. With explicit cash stated, the securities
    split what is left rather than splitting the whole book — equal-weighting cash
    alongside them would silently overwrite a decision the manager made on purpose.
    """
    if not holdings or not (budget > 0.0):
        return tuple(holdings)
    each = budget / len(holdings)
    return _absorb_rounding(
        tuple(
            Holding(
                ticker=h.ticker,
                target_weight=each,
                quantity=h.quantity,
                cost_basis_per_share=h.cost_basis_per_share,
                entry_date=h.entry_date,
                side=h.side,
                asset_class_override=h.asset_class_override,
                notes=h.notes,
            )
            for h in holdings
        ),
        budget=budget,
    )


def position_value(holding: Holding, facts: SecurityFacts | None) -> float | None:
    """Signed market value of one position, or None if it cannot be valued."""
    quantity = holding.signed_quantity
    if quantity is None or facts is None or facts.price is None:
        return None
    return quantity * facts.price


def portfolio_value(
    holdings: Sequence[Holding],
    facts: Mapping[str, SecurityFacts],
    *,
    cash: float = 0.0,
) -> float | None:
    """Net market value including cash.

    None when any position cannot be priced: a total computed from a subset of holdings
    is worse than no total, because every weight derived from it would be wrong while
    looking perfectly reasonable.
    """
    total = cash
    for h in holdings:
        value = position_value(h, facts.get(h.ticker))
        if value is None:
            return None
        total += value
    return total


def weights_from_positions(
    holdings: Sequence[Holding],
    facts: Mapping[str, SecurityFacts],
    *,
    cash: float = 0.0,
) -> dict[str, float]:
    """Derive weights from quantities and prices.

    Divides by *gross* value rather than net. For a long-only book the two agree; for a
    book with shorts, net value can approach zero and weights would explode toward
    infinity — a 130/30 would report weights of several hundred percent from arithmetic
    alone. Gross keeps the denominator stable and makes the weights sum to the gross
    exposure, which is the honest description of the book.
    """
    values: dict[str, float] = {}
    for h in holdings:
        value = position_value(h, facts.get(h.ticker))
        if value is None:
            return {}
        values[h.ticker] = values.get(h.ticker, 0.0) + value

    denominator = sum(abs(v) for v in values.values()) + abs(cash)
    if denominator == 0.0:
        return {}
    return {ticker: value / denominator for ticker, value in values.items()}


def resolve_weights(
    holdings: Sequence[Holding],
    facts: Mapping[str, SecurityFacts],
    mode: ConstructionMode,
    *,
    cash: float = 0.0,
) -> dict[str, float]:
    """The one entry point callers should use.

    Hides which construction mode a portfolio uses, so downstream analytics never has to
    branch on it. Model portfolios return their targets; actual portfolios return weights
    derived from market value.
    """
    if mode is ConstructionMode.POSITION_ACTUAL:
        return weights_from_positions(holdings, facts, cash=cash)

    out: dict[str, float] = {}
    for h in holdings:
        out[h.ticker] = out.get(h.ticker, 0.0) + (h.signed_weight or 0.0)
    return out


def drift(current: Mapping[str, float], target: Mapping[str, float]) -> dict[str, float]:
    """Per-ticker deviation from target, signed. Positive means overweight.

    Phase 1 only reports it; the rebalancing engine in a later phase acts on it. Covers
    tickers present in either side, so a position that has been fully sold still shows
    as a drift against a target that still names it.
    """
    return {
        ticker: current.get(ticker, 0.0) - target.get(ticker, 0.0)
        for ticker in set(current) | set(target)
    }
