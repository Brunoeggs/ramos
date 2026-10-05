"""Portfolio orchestration: load facts, resolve, validate.

The only place that combines the database with the pure portfolio layer. Thin by
design — every decision it needs has already been made in `ramos.portfolio`, so this
file fetches, delegates and hands back.
"""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from ramos.db import portfolios as store
from ramos.portfolio import (
    PortfolioDraft,
    PortfolioView,
    build_view,
    concentration,
    exposure_by,
)

log = logging.getLogger(__name__)


def resolve_draft(conn: Any, draft: PortfolioDraft) -> PortfolioView:
    """Validate and value a draft against stored market data."""
    facts = store.security_facts(conn, draft.tickers)
    return build_view(draft, facts)


def load_view(
    conn: Any, portfolio_id: UUID | str, *, version_no: int | None = None
) -> PortfolioView | None:
    """Load a stored portfolio and resolve it exactly as an unsaved draft would be."""
    record = store.get_portfolio(conn, portfolio_id, version_no=version_no)
    if record is None:
        return None
    return resolve_draft(conn, store.as_draft(record))


def view_payload(view: PortfolioView) -> dict[str, Any]:
    """Serialize a view for the API and the UI.

    Both consume this, so the holdings table can never show a weight the JSON disagrees
    with. Weights stay fractions on the wire — converting to percent is a presentation
    choice, and doing it here would push it into every consumer.
    """
    draft = view.draft
    val = view.validation

    return {
        "name": draft.name,
        "description": draft.description,
        "construction_mode": draft.construction_mode.value,
        "rebalance_policy": draft.rebalance_policy.value,
        "rebalance_threshold_bps": draft.rebalance_threshold_bps,
        "base_currency": draft.base_currency,
        "cash": draft.cash,
        # Explicit, not only as the derived `totals.cash_weight`: a client that reads
        # a model and posts it back to /normalize or save would otherwise lose it.
        "cash_weight": draft.cash_weight,
        "tags": list(draft.tags),
        "totals": {
            "weight": val.weight_total,
            "gross_exposure": view.gross_exposure,
            "net_exposure": view.net_exposure,
            "market_value": view.total_value,
            "cash_weight": view.cash_weight,
            "long_count": view.long_count,
            "short_count": view.short_count,
        },
        "window": {
            "start": val.common_start.isoformat() if val.common_start else None,
            "end": val.common_end.isoformat() if val.common_end else None,
            "years": (
                round((val.common_end - val.common_start).days / 365.25, 2)
                if val.common_start and val.common_end
                else None
            ),
        },
        "concentration": concentration(view),
        "exposure": {
            "sector": exposure_by(view, "sector"),
            "asset_type": exposure_by(view, "asset_type"),
        },
        "holdings": [
            {
                "ticker": h.ticker,
                "name": h.facts.name,
                "sector": h.facts.sector,
                "asset_type": h.facts.asset_type,
                "side": h.holding.side.value,
                "target_weight": h.holding.target_weight,
                "weight": h.weight,
                "quantity": h.quantity,
                "price": h.facts.price,
                "price_day": h.facts.price_day.isoformat() if h.facts.price_day else None,
                "market_value": h.market_value,
                "cost_basis_per_share": h.holding.cost_basis_per_share,
                "first_day": h.facts.first_day.isoformat() if h.facts.first_day else None,
                "last_day": h.facts.last_day.isoformat() if h.facts.last_day else None,
                "adjustment_basis": h.facts.adjustment_basis,
                "known": h.facts.known,
                "issues": [
                    {"code": i.code, "severity": i.severity.value, "message": i.message}
                    for i in val.for_ticker(h.ticker)
                ],
            }
            for h in view.holdings
        ],
        "validation": {
            "is_valid": val.is_valid,
            "issues": [
                {
                    "code": i.code,
                    "severity": i.severity.value,
                    "message": i.message,
                    "ticker": i.ticker,
                    "field": i.field,
                }
                for i in val.issues
            ],
        },
    }
