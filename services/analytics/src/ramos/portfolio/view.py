"""Resolving a draft into the object everything renders.

Pure: takes a draft plus known facts and returns a `PortfolioView`. The database round
trip happens one layer up, in `pipeline.portfolio`.

This exists so weights are computed in exactly one place. A holdings table, a JSON
response and a risk calculation that each derive weights their own way will eventually
disagree, and the disagreement will surface as a risk number nobody can reproduce.
"""

from __future__ import annotations

from collections.abc import Mapping

from ramos.portfolio.types import (
    ConstructionMode,
    PortfolioDraft,
    PortfolioView,
    SecurityFacts,
    ValuedHolding,
)
from ramos.portfolio.validation import MIN_HISTORY_DAYS, validate
from ramos.portfolio.weights import portfolio_value, resolve_weights
from ramos.deliverables import classification


def build_view(
    draft: PortfolioDraft,
    facts: Mapping[str, SecurityFacts] | None = None,
    *,
    min_history_days: int = MIN_HISTORY_DAYS,
) -> PortfolioView:
    """Join holdings to market data, resolve weights, and validate."""
    facts = {k.upper(): v for k, v in (facts or {}).items()}

    weights = resolve_weights(
        draft.holdings, facts, draft.construction_mode, cash=draft.cash
    )
    total_value = (
        portfolio_value(draft.holdings, facts, cash=draft.cash)
        if draft.construction_mode is ConstructionMode.POSITION_ACTUAL
        else None
    )

    valued = []
    for h in draft.holdings:
        fact = facts.get(h.ticker) or SecurityFacts(ticker=h.ticker)
        market_value = None
        if h.signed_quantity is not None and fact.price is not None:
            market_value = h.signed_quantity * fact.price
        valued.append(
            ValuedHolding(
                holding=h,
                facts=fact,
                weight=weights.get(h.ticker, h.signed_weight or 0.0),
                market_value=market_value,
                quantity=h.quantity,
            )
        )

    # A weight model states cash directly. A share-quantity book derives it from the
    # dollar amount against net asset value. Validation refuses a book that tries to
    # do both, so the two can never be in force at once and cannot double-count.
    cash_weight = draft.cash_weight or 0.0
    if draft.cash_weight is None and total_value:
        cash_weight = draft.cash / abs(total_value) if total_value else 0.0

    return PortfolioView(
        draft=draft,
        holdings=tuple(valued),
        validation=validate(draft, facts, min_history_days=min_history_days),
        total_value=total_value,
        cash_weight=cash_weight,
    )


def exposure_by(view: PortfolioView, dimension: str) -> dict[str, float]:
    """Aggregate weight by sector or asset type.

    Uses signed weights, so a short position reduces the exposure of its sector rather
    than adding to it — which is the only reading that makes a long/short book's sector
    profile mean anything.

    Unmapped values are bucketed under "Unclassified" rather than dropped, so the
    percentages still total the portfolio's net exposure and a gap in the sector
    taxonomy stays visible instead of silently shrinking the chart.

    **The sector bucket is resolved PER HOLDING, before the sum**, through
    `deliverables.classification.bucket_for` -- so a fund the firm has its own
    name for is grouped under that name rather than joining the taxonomy's gap.
    Resolving afterwards is not an option and not a shortcut: a finished
    `Unclassified` bucket holds every unclassified security at once, so
    renaming it would file a genuinely unclassified holding under a fund's
    name. Only `asset_type` is left alone -- that dimension answers what an
    instrument IS, which no product label speaks to.

    No weight moves. This chooses a key; the arithmetic is the one it always
    was.
    """
    field = {"sector": "sector", "asset_type": "asset_type"}.get(dimension)
    if field is None:
        raise ValueError(f"unknown exposure dimension: {dimension}")

    out: dict[str, float] = {}
    for h in view.holdings:
        value = getattr(h.facts, field, None)
        key = (
            classification.bucket_for(h.ticker, value)
            if field == "sector"
            else (value or classification.UNCLASSIFIED_SECTOR)
        )
        out[key] = out.get(key, 0.0) + h.weight
    return dict(sorted(out.items(), key=lambda kv: -abs(kv[1])))


def largest_holdings(view: PortfolioView, n: int = 10) -> tuple[ValuedHolding, ...]:
    return tuple(sorted(view.holdings, key=lambda h: -abs(h.weight))[:n])


def concentration(view: PortfolioView) -> dict[str, float]:
    """Simple concentration measures over the weight vector.

    HHI is reported on the *gross* weights so a long/short book cannot report itself as
    perfectly diversified through cancellation. `effective_holdings` is 1/HHI, which
    reads as "this behaves like N equally weighted positions" — a number an advisor can
    say out loud, unlike the index itself.
    """
    gross = [abs(h.weight) for h in view.holdings]
    total = sum(gross)
    if total <= 0:
        return {"hhi": 0.0, "effective_holdings": 0.0, "top_5": 0.0, "top_10": 0.0}

    shares = [w / total for w in gross]
    hhi = sum(s * s for s in shares)
    ranked = sorted(shares, reverse=True)
    return {
        "hhi": hhi,
        "effective_holdings": 1.0 / hhi if hhi else 0.0,
        "top_5": sum(ranked[:5]),
        "top_10": sum(ranked[:10]),
    }
