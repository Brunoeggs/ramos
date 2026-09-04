"""The authorized read services. One implementation, two callers.

§41 requires that MCP reach the domain through the same application services the
rest of the platform uses, rather than reaching past them to SQL. The way to make
that true rather than intended is to have one implementation and no second path —
so these functions are the whole of what both the public API and the MCP server
can do, and neither has a query of its own.

    MCP tool ─┐
              ├─► pipeline.readonly ─► pipeline.{analytics,risk,alignment,scenarios}
    /api/v1  ─┘                        ─► the pure engines

Three properties hold for every function here:

**Tenant scope is ambient, not a parameter.** Each of these runs on a connection
the caller has already scoped, and the row-level policies do the filtering. There
is no `tenant_id` argument for a caller to pass wrongly and none for a model to
supply at all (§44).

**Read-only.** Nothing in this module writes. There is no INSERT, no UPDATE and no
call to anything that performs one, which is what makes a read-only credential
meaningfully read-only rather than merely undocumented.

**"Not yours" and "does not exist" are the same answer.** `NotFound` is raised for
both, with the same message, so neither surface becomes an oracle for which
identifiers exist elsewhere (§19).
"""

from __future__ import annotations

from typing import Any

from ramos.db import deliverables as deliverables_store
from ramos.db import portfolios as portfolio_store
from ramos.pipeline import alignment as alignment_pipeline
from ramos.pipeline import analytics as analytics_pipeline
from ramos.pipeline import options as options_pipeline
from ramos.pipeline import risk as risk_pipeline
from ramos.pipeline import scenarios as scenarios_pipeline


class NotFound(LookupError):
    """No such object in this workspace. Says nothing about other workspaces."""


def _require_portfolio(conn: Any, portfolio_id: str) -> dict[str, Any]:
    record = portfolio_store.get_portfolio(conn, portfolio_id)
    if record is None:
        raise NotFound("portfolio")
    return record


def _iso(value: Any) -> str | None:
    if value is None or value == "":
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _score(block: Any) -> dict[str, Any] | None:
    if not isinstance(block, dict):
        return None
    return {"value": block.get("score"), "status": block.get("status")}


# --------------------------------------------------------------------- catalogue

#: Published metric names, and where each lives in the internal payload.
#:
#: The left column is a promise; the right is the internal shape. They are allowed
#: to diverge, and this map is what has to be edited — deliberately — when the
#: internal one moves, instead of the published names changing on their own.
PUBLISHED_METRICS: tuple[tuple[str, str, str], ...] = (
    ("annualized_return", "returns", "annualized_return"),
    ("cumulative_return", "returns", "cumulative_return"),
    ("volatility", "risk", "volatility"),
    ("downside_deviation", "risk", "downside_deviation"),
    ("value_at_risk_95", "risk", "var_95"),
    ("max_drawdown", "drawdown", "max_drawdown"),
    ("current_drawdown", "drawdown", "current_drawdown"),
    ("sharpe", "risk_adjusted", "sharpe"),
    ("sortino", "risk_adjusted", "sortino"),
    ("calmar", "risk_adjusted", "calmar"),
)


def portfolio_summary(row: dict) -> dict[str, Any]:
    return {
        "id": row.get("id"),
        "name": row.get("name"),
        "description": row.get("description"),
        "construction": row.get("construction_mode"),
        "rebalance_policy": row.get("rebalance_policy"),
        "base_currency": row.get("base_currency", "USD"),
        "holdings": row.get("holdings", 0),
        "version": row.get("version_no"),
        "versions": row.get("versions", 0),
        "archived": bool(row.get("is_archived")),
        "updated_at": _iso(row.get("updated_at")),
    }


def list_portfolios(conn: Any) -> dict[str, Any]:
    rows = portfolio_store.list_portfolios(conn)
    return {"portfolios": [portfolio_summary(r) for r in rows], "count": len(rows)}


def read_portfolio(conn: Any, portfolio_id: str) -> dict[str, Any]:
    record = _require_portfolio(conn, portfolio_id)
    holdings = record.get("holdings") or []
    return {
        "portfolio": portfolio_summary(
            {**record, "id": portfolio_id, "holdings": len(holdings)}
        ),
        "holdings": [
            {
                "ticker": h.get("ticker"),
                "target_weight": h.get("target_weight"),
                "quantity": h.get("quantity"),
                "side": h.get("side"),
            }
            for h in holdings
        ],
    }


def analytics(conn: Any, portfolio_id: str, *, window: str = "max") -> dict[str, Any]:
    _require_portfolio(conn, portfolio_id)
    result = analytics_pipeline.analyze_version(conn, portfolio_id, window_spec=window)
    if result is None:
        raise NotFound("portfolio")
    payload = analytics_pipeline.result_payload(result, include_series=False)
    frame = payload.get("window") or {}

    metrics: dict[str, Any] = {}
    for public, family, key in PUBLISHED_METRICS:
        group = payload.get(family)
        if not isinstance(group, dict):
            continue
        found = group.get(key)
        if isinstance(found, dict):
            # The status travels with every figure. A metric the engine could not
            # compute is published as a null *with a reason*, never omitted — an
            # absent key is indistinguishable from a field this contract stopped
            # sending.
            metrics[public] = {"value": found.get("value"), "status": found.get("status")}

    return {
        "portfolio_id": portfolio_id,
        "status": payload.get("status"),
        "window": {
            "start": frame.get("start"),
            "end": frame.get("end"),
            "observations": frame.get("observations"),
            "years": frame.get("years"),
        },
        "metrics": metrics,
        "conventions": payload.get("conventions"),
        "config_hash": payload.get("config_hash"),
    }


def risk(conn: Any, portfolio_id: str) -> dict[str, Any]:
    _require_portfolio(conn, portfolio_id)
    bundle = risk_pipeline.build_state(conn, portfolio_id)
    payload = risk_pipeline.risk_payload(conn, bundle, cells=False, series=False)
    decomposition = payload.get("decomposition") or {}
    return {
        "portfolio_id": portfolio_id,
        "version": bundle.version_no,
        "modeled_volatility": (decomposition.get("volatility") or {}).get("value"),
        "status": payload.get("status"),
        "observations": bundle.state.observations,
        "gross_exposure": bundle.state.gross_exposure,
        "net_exposure": bundle.state.net_exposure,
        "contributions": [
            {
                "ticker": c.get("ticker"),
                "weight": c.get("weight"),
                "risk_share": c.get("share"),
            }
            for c in (decomposition.get("contributions") or [])
        ],
        "config_hash": (payload.get("conventions") or {}).get("config_hash"),
        "note": (
            "Modeled volatility at fixed weights — not the realized volatility of "
            "what the portfolio did. Linear in the underlying, so it does not fully "
            "describe a book holding options."
        ),
    }


def alignment(conn: Any, portfolio_id: str) -> dict[str, Any]:
    _require_portfolio(conn, portfolio_id)
    payload = alignment_pipeline.alignment_payload(
        alignment_pipeline.build_alignment(conn, portfolio_id)
    )
    return {
        "portfolio_id": portfolio_id,
        "portfolio_score": _score(payload.get("portfolio_score")),
        "tolerance_score": _score(payload.get("tolerance")),
        "gap": payload.get("gap"),
        "band": payload.get("band"),
        "band_label": payload.get("band_label"),
        "direction": payload.get("direction"),
        "status": payload.get("status"),
        "config_hash": payload.get("config_hash"),
        "note": (
            "Both scores read one physical quantity: the 95% six-month probable "
            "decline. Nothing here recommends a trade, a weight or a security."
        ),
    }


def scenarios(conn: Any) -> dict[str, Any]:
    payload = scenarios_pipeline.catalogue(conn)
    shipped = payload.get("historical") or payload.get("scenarios") or []
    return {
        "scenarios": [
            {
                "key": entry.get("key"),
                "name": entry.get("name"),
                "kind": entry.get("kind"),
                "start": entry.get("start"),
                "end": entry.get("end"),
                "rationale": entry.get("rationale"),
            }
            for entry in shipped
        ]
    }


def run_scenario(conn: Any, portfolio_id: str, scenario_key: str) -> dict[str, Any]:
    from ramos.scenarios import registry

    _require_portfolio(conn, portfolio_id)
    definition = registry.scenario(scenario_key)
    if definition is None:
        raise NotFound("scenario")
    payload = scenarios_pipeline.scenario_payload(
        scenarios_pipeline.run_safely(conn, definition, portfolio_id)
    )
    return {
        "portfolio_id": portfolio_id,
        "scenario": scenario_key,
        "evidence": payload.get("evidence"),
        "status": payload.get("status"),
        "total_return": payload.get("total_return"),
        "max_drawdown": payload.get("max_drawdown"),
        "window": {"start": payload.get("start"), "end": payload.get("end")},
        "coverage": payload.get("coverage"),
        "note": (
            "An observed replay: what this allocation would have returned across a "
            "window that actually happened. Not a forecast."
        ),
    }


def options(conn: Any, portfolio_id: str) -> dict[str, Any]:
    _require_portfolio(conn, portfolio_id)
    payload = options_pipeline.payload(conn, portfolio_id)
    return {
        "portfolio_id": portfolio_id,
        "totals": payload.get("totals"),
        "market_value": payload.get("market_value"),
        "delta_notional": payload.get("delta_notional"),
        "complete": payload.get("complete"),
        "excluded": payload.get("excluded"),
        "units": payload.get("units"),
        "risk_limitation": payload.get("risk_limitation"),
    }


def list_reports(conn: Any, *, portfolio_id: str | None = None) -> dict[str, Any]:
    rows = deliverables_store.list_reports(conn, portfolio_id=portfolio_id or None)
    return {
        "reports": [
            {
                "id": r.get("report_id"),
                "kind": r.get("kind"),
                "title": r.get("title"),
                "status": r.get("status"),
                "portfolio": r.get("portfolio_name"),
                "portfolio_version": r.get("portfolio_version_no"),
                "snapshot_id": r.get("snapshot_id"),
                "created_at": _iso(r.get("created_at")),
            }
            for r in rows
        ],
        "count": len(rows),
    }


def read_report(conn: Any, report_id: str) -> dict[str, Any]:
    record = deliverables_store.load_report(conn, report_id)
    if record is None:
        raise NotFound("report")
    model = record.get("model") or {}
    return {
        "id": report_id,
        "kind": record.get("kind"),
        "title": record.get("title"),
        "status": record.get("status"),
        "created_at": _iso(record.get("created_at")),
        "snapshot_id": record.get("snapshot_id"),
        "sections": [
            {"key": s.get("key"), "title": s.get("title"), "status": s.get("status")}
            for s in (model.get("sections") or [])
        ],
        "note": (
            "A report renders a stored snapshot. Reading one recomputes nothing, so "
            "these are the figures it was generated with."
        ),
    }
