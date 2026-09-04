"""The public API, version 1. A separate surface, not the internal one exposed.

The temptation this module exists to resist is obvious: the browser already talks
to `/api/...` routes that return JSON, so publishing those is a one-line change.
It is also the wrong change, and §34 says so plainly. Those payloads are the
internal shape of a screen's needs — they carry database identifiers, engine
status vocabularies, config hashes and debug fields, and they change whenever a
screen does. A published contract that moves every time somebody edits a chart is
not a contract.

So this is a translation layer with four properties:

**Versioned.** `/api/v1`. The internal routes stay unversioned and internal.

**Reshaped, not forwarded.** Every response is built here from named fields. When
Phase 9 renames something in a payload, this file stops compiling rather than
publishing the new name.

**Key-authenticated and tenant-scoped.** The tenant comes from the key. A caller
who supplies another workspace's identifier supplies a value nothing reads (§40).

**One error shape, always.** `{"error": {"code", "message", "request_id"}}`, with
no exception type, no SQL and no path in it — the request id is the handle, and
what it points at is in the server log (§39).
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ramos.api.security import client_ip_of, request_id_of
from ramos.config import ENGINE_VERSION, settings
from ramos.db import platform as pstore
from ramos.db.engine import DatabaseNotConfigured, session, unscoped_session
from ramos.pipeline import readonly
from ramos.platform.types import ActorKind, Principal, Scope

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["public-api"])

API_VERSION = "1.0"

#: Routes whose work is measured in seconds rather than milliseconds. Counted
#: against a tighter limit, because one key running scenario replays in a loop can
#: saturate this machine while a key listing portfolios cannot (§38).
HEAVY = frozenset({"analytics", "risk", "alignment", "scenario", "options"})


class ApiError(Exception):
    """A failure with a stable code. The only thing this module raises outward."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _error(request: Request, exc: ApiError) -> JSONResponse:
    return JSONResponse(
        {
            "error": {
                "code": exc.code,
                "message": exc.message,
                "request_id": request_id_of(request),
            }
        },
        status_code=exc.status,
    )


def _principal(request: Request) -> Principal:
    """The caller. The middleware has already refused anonymous requests here."""
    who = getattr(request.state, "principal", None)
    if who is None:  # pragma: no cover - the route table prevents this
        raise ApiError("not_authenticated", "Authentication required.", 401)
    return who


def _guard(request: Request, kind: str) -> None:
    """Rate limit, and record the call. Both from the audit trail.

    The audit row is written first and the count read from it, so the log is the
    counter and there is no second store to fall out of step with it. A key that
    exceeds its allowance is refused with `429` and a message naming the window.
    """
    who = _principal(request)
    if who.actor is not ActorKind.API_KEY or not who.api_key_id:
        return

    limits = settings.security
    heavy = kind in HEAVY
    ceiling = limits.api_heavy_per_minute if heavy else limits.api_rate_per_minute

    try:
        with unscoped_session() as conn:
            used = pstore.api_calls_since(
                conn, who.api_key_id, minutes=1, heavy=heavy if heavy else None
            )
            if used >= ceiling:
                pstore.record_audit(
                    conn,
                    action="api.rate_limited",
                    result="denied",
                    tenant_id=who.tenant_id,
                    user_id=who.user_id,
                    actor=ActorKind.API_KEY,
                    resource_type="endpoint",
                    resource_id=kind,
                    client_ip=client_ip_of(request),
                    request_id=request_id_of(request),
                    detail={"api_key_id": who.api_key_id, "heavy": heavy},
                )
                raise ApiError(
                    "rate_limited",
                    f"Too many requests. This key may make {ceiling} "
                    f"{'analytical ' if heavy else ''}calls per minute.",
                    429,
                )
            pstore.record_audit(
                conn,
                action="api.call",
                result="allowed",
                tenant_id=who.tenant_id,
                user_id=who.user_id,
                actor=ActorKind.API_KEY,
                resource_type="endpoint",
                resource_id=kind,
                client_ip=client_ip_of(request),
                request_id=request_id_of(request),
                detail={"api_key_id": who.api_key_id, "heavy": heavy},
            )
    except ApiError:
        raise
    except DatabaseNotConfigured:
        raise ApiError("unavailable", "The service is unavailable.", 503) from None
    except Exception:  # noqa: BLE001 - metering must not deny a legitimate call
        log.exception("rate-limit accounting failed [%s]", request_id_of(request))


def _handled(request: Request, kind: str, work) -> Any:
    """Run one endpoint with the whole error contract around it.

    Every route body goes through here, so there is no path by which an
    unexpected exception reaches a caller as a traceback or as FastAPI's default
    error shape (§27, §39).
    """
    try:
        _guard(request, kind)
        with session() as conn:
            return work(conn)
    except readonly.NotFound as exc:
        # One message for "no such object" and "belongs to another workspace".
        # Distinguishing them would turn this API into an oracle for which
        # identifiers exist elsewhere (§19).
        return _error(request, ApiError("not_found", f"No such {exc}.", 404))
    except ApiError as exc:
        return _error(request, exc)
    except DatabaseNotConfigured:
        return _error(request, ApiError("unavailable", "The service is unavailable.", 503))
    except Exception:  # noqa: BLE001
        rid = request_id_of(request)
        log.exception("public API failure on %s [%s]", kind, rid)
        return _error(
            request,
            ApiError("internal_error", "The request could not be completed.", 500),
        )


def _score(block: Any) -> dict[str, Any] | None:
    """One side of an alignment reading: the number, and whether it can be used.

    The status travels with it because Phase 5's rule is that an unavailable score
    contributes nothing *and says so* — a published `null` with no status would be
    indistinguishable from a field this API had stopped sending.
    """
    if not isinstance(block, dict):
        return None
    return {"value": block.get("score"), "status": block.get("status")}


def _iso(value: Any) -> str | None:
    """A timestamp as ISO text, whichever type the store handed back.

    The stores are inconsistent — some return a `datetime`, some the string they
    read — and a published field's type must not depend on which one it came
    through.
    """
    if value is None or value == "":
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def _not_found(what: str) -> ApiError:
    """One message for "no such object" and "not yours".

    Deliberately identical (§19). Distinguishing them turns the API into an oracle
    for which identifiers exist in other workspaces.
    """
    return ApiError("not_found", f"No such {what}.", 404)


# --------------------------------------------------------------------- contract


@router.get("")
def contract(request: Request) -> Any:
    """What this API is. The only route reachable without a key."""
    return {
        "api_version": API_VERSION,
        "engine_version": ENGINE_VERSION,
        "authentication": {
            "scheme": "bearer",
            "header": "Authorization: Bearer ramos_sk_...",
            "note": (
                "Keys are created in the application under Settings, shown once, "
                "and scoped to the workspace that created them. A key cannot reach "
                "another workspace by supplying its identifiers."
            ),
        },
        "scopes": [{"name": s.value, "grants": s.label} for s in Scope],
        "endpoints": [
            "GET /api/v1/portfolios",
            "GET /api/v1/portfolios/{id}",
            "GET /api/v1/portfolios/{id}/analytics",
            "GET /api/v1/portfolios/{id}/risk",
            "GET /api/v1/portfolios/{id}/alignment",
            "GET /api/v1/portfolios/{id}/scenarios/{key}",
            "GET /api/v1/portfolios/{id}/options",
            "GET /api/v1/scenarios",
            "GET /api/v1/reports",
            "GET /api/v1/reports/{id}",
        ],
        "errors": {
            "shape": {"error": {"code": "string", "message": "string", "request_id": "string"}},
            "codes": [
                "not_authenticated",
                "not_found",
                "rate_limited",
                "unavailable",
                "internal_error",
                "unprocessable",
            ],
        },
        "limits": {
            "per_minute": settings.security.api_rate_per_minute,
            "analytical_per_minute": settings.security.api_heavy_per_minute,
        },
        "writes": (
            "None. Every endpoint is read-only; there is no route here that "
            "changes a portfolio, generates a report or places an order."
        ),
    }


# ------------------------------------------------------------------- endpoints
#
# Every route below is four lines: guard, call the shared service, return. The
# reshaping lives in `pipeline.readonly` so that the MCP server reaches the domain
# through the same function this does, rather than through a second one that
# happens to agree (§41).


@router.get("/portfolios")
def list_portfolios(request: Request) -> Any:
    return _handled(request, "portfolios", lambda conn: readonly.list_portfolios(conn))


@router.get("/portfolios/{portfolio_id}")
def read_portfolio(request: Request, portfolio_id: str) -> Any:
    return _handled(
        request, "portfolios", lambda conn: readonly.read_portfolio(conn, portfolio_id)
    )


@router.get("/portfolios/{portfolio_id}/analytics")
def portfolio_analytics(request: Request, portfolio_id: str, window: str = "max") -> Any:
    return _handled(
        request,
        "analytics",
        lambda conn: readonly.analytics(conn, portfolio_id, window=window),
    )


@router.get("/portfolios/{portfolio_id}/risk")
def portfolio_risk(request: Request, portfolio_id: str) -> Any:
    return _handled(request, "risk", lambda conn: readonly.risk(conn, portfolio_id))


@router.get("/portfolios/{portfolio_id}/alignment")
def portfolio_alignment(request: Request, portfolio_id: str) -> Any:
    return _handled(
        request, "alignment", lambda conn: readonly.alignment(conn, portfolio_id)
    )


@router.get("/portfolios/{portfolio_id}/options")
def portfolio_options(request: Request, portfolio_id: str) -> Any:
    return _handled(request, "options", lambda conn: readonly.options(conn, portfolio_id))


@router.get("/scenarios")
def scenario_catalogue(request: Request) -> Any:
    return _handled(request, "scenarios", lambda conn: readonly.scenarios(conn))


@router.get("/portfolios/{portfolio_id}/scenarios/{scenario_key}")
def run_scenario(request: Request, portfolio_id: str, scenario_key: str) -> Any:
    return _handled(
        request,
        "scenario",
        lambda conn: readonly.run_scenario(conn, portfolio_id, scenario_key),
    )


@router.get("/reports")
def list_reports(request: Request, portfolio: str = "") -> Any:
    return _handled(
        request,
        "reports",
        lambda conn: readonly.list_reports(conn, portfolio_id=portfolio or None),
    )


@router.get("/reports/{report_id}")
def read_report(request: Request, report_id: str) -> Any:
    return _handled(request, "reports", lambda conn: readonly.read_report(conn, report_id))
