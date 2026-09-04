"""The workstation agent's API.

Three routes, and they are the whole of Option C's server side. The agent asks
what must be refreshed, and hands back what Bloomberg said.

WHY THIS IS NOT ON `/api/v1`.

    The public API is read-only *by construction*: every route goes through
    `pipeline.readonly` and never reaches SQL, and CLAUDE.md records that as an
    invariant. The agent must **write** -- one enrichment snapshot per refresh.
    Putting it on `/api/v1` would either break that invariant or hide a write
    behind a read-only facade, and the second is worse. A separate path,
    separately classified in `platform.routes.ACCESS`, keeps both statements
    true.

WHAT THE AGENT CAN REACH, AND WHAT IT CANNOT.

    One permission, `ENRICHMENT_SYNC`, carried by one scope, `enrichment:sync`.
    Notably it does **not** carry `PORTFOLIO_READ`, which every other scope
    does -- because every other scope answers questions about a portfolio and
    this one does not. The agent receives a list of tickers and returns values
    for them; which models those tickers came from is none of its business, and
    a key that could enumerate them would be worth more than the job needs.

    The scope is only *effective* for an owner. An admin holds `APIKEY_MANAGE`
    and can therefore tick the box, but a key's authority is its scopes
    intersected with its owner's role -- and `ENRICHMENT_SYNC` is in no role but
    OWNER -- so a key an admin mints with it is inert. Worth knowing before
    somebody spends an afternoon on an agent that authenticates and is refused.

THE SAME CORE AS A-PRIME.

    `POST /api/agent/enrichment` calls `pipeline.enrichment.activate_from_values`
    -- the identical function the browser upload reaches, with the identical
    validation, generation rules and atomic activation. The only difference is
    the `transport` recorded on the snapshot. There is no second set of rules
    here and there must never be.
"""

from __future__ import annotations

import logging
import math
from datetime import date as _date
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ramos.api.security import client_ip_of, request_id_of, require_principal
from ramos.db import enrichment as store
from ramos.db import platform as pstore
from ramos.db.engine import DatabaseNotConfigured, session
from ramos.enrichment import types as et
from ramos.platform.types import ActorKind
from ramos.enrichment import workbook as wb
from ramos.pipeline import enrichment as pipeline

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/agent", tags=["agent"])

#: A refresh of 500 securities x 12 fields is 6,000 values. Bounded because this
#: process has no worker queue, so an unbounded payload is an unbounded
#: allocation -- and a submission larger than the universe could ever be is a
#: mistake rather than a big workspace.
MAX_VALUES = 12_000

#: SUBMISSION RATE LIMIT: attempts per workspace per window.
#:
#: Sized against what legitimate use looks like, which is the only way to pick a
#: number that never interferes. A refresh happens when the universe changes --
#: a portfolio manager edits a model -- plus whatever re-refreshes the operator
#: chooses. That is a handful a day at the very most, and it has been zero on
#: most days. Twenty an hour is two orders of magnitude above the real rate and
#: still catches a loop within a minute of it starting.
#:
#: What it protects against is not an attacker; a valid `enrichment:sync` key is
#: needed to reach this at all. It is an agent whose retry logic is wrong, a
#: scheduled task that fires every minute because somebody typo'd the interval,
#: and a workstation compromised enough to hold the key but not enough to be
#: subtle. All three look identical from here and all three are stopped the same
#: way.
MAX_SUBMISSIONS_PER_WINDOW = 20
RATE_WINDOW_MINUTES = 60

#: How long the agent should wait before asking again. Served rather than
#: configured on the workstation, so the interval can be changed centrally
#: without touching every machine.
POLL_SECONDS = 300


#: What a busy caller is told to wait. Longer than a submission takes and
#: shorter than the agent's own poll, so a loser retries within one cycle.
RETRY_AFTER_SECONDS = 15


def _error(
    message: str,
    *,
    status: int,
    request: Request,
    code: str,
    retry_after: int | None = None,
) -> JSONResponse:
    headers = {"Retry-After": str(retry_after)} if retry_after else None
    return JSONResponse(
        {"error": code, "message": message, "request_id": request_id_of(request)},
        status_code=status,
        headers=headers,
    )


@router.get("/universe/head")
def universe_head(request: Request) -> Any:
    """The cheapest possible "has anything changed?".

    One row, a few bytes, polled every few minutes. **Polling, not a push**, and
    that is a consequence of two facts rather than a preference: Ramos has no
    scheduler, no worker queue and no job runner, and the Bloomberg workstation
    has no inbound path -- it sits behind the firm's network with nothing
    listening, which is the correct posture and not one to change for this.

    So this is the only latency in the AWS -> workstation direction, and the one
    number worth tuning if a portfolio manager's edit needs to reach the
    workbook faster.
    """
    who = require_principal(request)
    try:
        with session() as conn:
            current = store.current_generation(conn)
            store.record_agent_poll(
                conn,
                agent_id=_agent_id(request, who),
                known_generation=None if current is None else current["generation"],
            )
            conn.commit()
    except DatabaseNotConfigured as exc:
        return _error(str(exc), status=503, request=request, code="unavailable")

    if current is None:
        # A workspace that has never synced. Not an error: the agent should keep
        # asking, and the operator's first Sync will produce generation 1.
        return {
            "generation": None,
            "spec_version": None,
            "poll_seconds": POLL_SECONDS,
            "message": (
                "No security universe has been recorded yet. Run Sync security "
                "universe in Ramos."
            ),
        }

    return {
        "generation": current["generation"],
        "spec_version": current["spec_version"],
        "universe_hash": current["universe_hash"],
        "security_count": current["security_count"],
        "poll_seconds": POLL_SECONDS,
    }


@router.get("/universe")
def universe(request: Request) -> Any:
    """Everything the agent needs to build the workbook locally.

    The securities, the field definitions, and the rolling date windows. The
    agent feeds these to the *existing* `ramos.enrichment.workbook` module, so
    the file it writes is the file Ramos would have written -- it is a client of
    that code, not a second implementation of it.

    The windows are computed here and sent, rather than computed on the
    workstation. They roll daily, and two machines computing "the last complete
    calendar year" from their own clocks would disagree across a timezone or a
    midnight, producing a workbook whose stamp says one thing and whose formulas
    ask for another.
    """
    who = require_principal(request)
    try:
        with session() as conn:
            current = store.current_generation(conn)
            if current is None:
                return _error(
                    "No security universe has been recorded yet. Run Sync "
                    "security universe in Ramos.",
                    status=409,
                    request=request,
                    code="no_universe",
                )
            live = store.active_universe(conn)
            store.record_agent_poll(
                conn,
                agent_id=_agent_id(request, who),
                known_generation=current["generation"],
            )
            conn.commit()
    except DatabaseNotConfigured as exc:
        return _error(str(exc), status=503, request=request, code="unavailable")

    # `windows_for`, the module's own constructor. There is no `for_today`; the
    # day is passed in precisely so the caller decides it, which is the whole
    # reason these are computed here rather than on the workstation.
    windows = et.windows_for(datetime.now(timezone.utc).date())
    return {
        "generation": current["generation"],
        "spec_version": current["spec_version"],
        "universe_hash": current["universe_hash"],
        "schema_version": wb.SCHEMA_VERSION,
        "securities": [
            {
                "security_id": s["security_id"],
                "ticker": s["ticker"],
                "name": s["name"],
                "asset_type": s["asset_type"],
            }
            for s in live
        ],
        "fields": [
            {"field": f.value, "label": f.label, "kind": f.kind.value}
            for f in et.Field
        ],
        "windows": windows.as_kwargs(),
    }


@router.post("/enrichment")
async def submit_enrichment(request: Request) -> Any:
    """Take the resolved Bloomberg values and activate a snapshot.

    Everything that decides whether this is accepted lives in
    `pipeline.enrichment.activate_from_values`, which the browser upload also
    calls. This route validates the *shape* of the payload -- that it is JSON,
    that the values look like values -- and hands the rest over.
    """
    who = require_principal(request)

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - a malformed body is a 400, not a 500
        return _error(
            "The request body is not valid JSON.",
            status=400, request=request, code="bad_request",
        )
    if not isinstance(body, dict):
        return _error(
            "The request body must be a JSON object.",
            status=400, request=request, code="bad_request",
        )

    values = body.get("values")
    if not isinstance(values, list) or not values:
        return _error(
            "`values` must be a non-empty list.",
            status=400, request=request, code="bad_request",
        )
    if len(values) > MAX_VALUES:
        return _error(
            f"{len(values)} values exceeds the {MAX_VALUES} limit.",
            status=413, request=request, code="too_large",
        )

    generation = body.get("generation")
    if not isinstance(generation, int) or generation <= 0:
        return _error(
            "`generation` must be the positive integer this workbook was built "
            "for. Fetch /api/agent/universe and rebuild.",
            status=400, request=request, code="bad_request",
        )

    try:
        cleaned = [_value(v) for v in values]
    except (KeyError, TypeError, ValueError) as exc:
        return _error(
            f"A value in the payload is malformed: {exc}",
            status=400, request=request, code="bad_value",
        )

    try:
        with session() as conn:
            # ---- 1. THE RATE LIMIT, before anything expensive.
            #
            # Checked first because a client in a retry loop should not also be
            # contending for the lock below: that turns one broken agent into
            # lock pressure for a correct one.
            #
            # The attempt is recorded BEFORE it is served, and that ordering is
            # what makes the counter honest -- a submission that is refused, or
            # that is an idempotent repeat, still happened and still cost this
            # process a request. Counting only successes would leave a loop
            # hammering a refusal completely unmetered, which is the exact shape
            # of the failure this exists to stop.
            recent = store.recent_agent_submissions(
                conn, who.tenant_id, minutes=RATE_WINDOW_MINUTES
            )
            pstore.record_audit(
                conn,
                action="agent.enrichment.submit",
                result="allowed" if recent < MAX_SUBMISSIONS_PER_WINDOW else "denied",
                tenant_id=who.tenant_id,
                actor=ActorKind.API_KEY,
                client_ip=client_ip_of(request),
                request_id=request_id_of(request),
                detail={
                    "api_key_id": who.api_key_id,
                    "agent_id": _agent_id(request, who),
                    "value_count": len(cleaned),
                    "generation": generation,
                    "recent_attempts": recent,
                },
            )
            conn.commit()

            if recent >= MAX_SUBMISSIONS_PER_WINDOW:
                # 429, which `agent.client` already treats as retryable and
                # backs off from. Deliberately NOT a 409: a 409 means "this
                # payload will never be accepted, stop" and the agent does stop,
                # which would turn a passing rate limit into a workstation that
                # needs restarting.
                return _error(
                    f"{recent} enrichment submissions in the last "
                    f"{RATE_WINDOW_MINUTES} minutes exceeds the limit of "
                    f"{MAX_SUBMISSIONS_PER_WINDOW}. This is a loop guard, not a "
                    "quota: normal use is a few per day. Nothing was stored and "
                    "the same payload may be resubmitted later -- it will be "
                    "deduplicated if it has already been accepted.",
                    status=429, request=request, code="rate_limited",
                )

            # ---- 2. THE LOCK, so one workspace activates one snapshot at a time.
            #
            # Taken BEFORE the idempotency check inside `activate_from_values`,
            # which is the ordering that makes the guarantee real. Two identical
            # payloads arriving together would otherwise both find no stored
            # fingerprint, both build, and both try to activate -- resolved by
            # the partial unique index into one winner and one serialization
            # error, which is safe but reports a database exception to an agent
            # that did nothing wrong. Serialized here, the loser is told to
            # retry, and on retry it finds the first one's committed snapshot
            # and is deduplicated exactly as a timed-out resend is.
            if not store.claim_submission(conn, who.tenant_id):
                # 503, not 409, for the same reason as above -- and with
                # `Retry-After`, because "come back" without "when" is how a
                # retry loop is born.
                return _error(
                    "Another enrichment submission for this workspace is being "
                    "processed. Nothing was stored. Retry in a moment; if that "
                    "submission was this one resent after a timeout, the retry "
                    "will return the snapshot it created rather than a second.",
                    status=503, request=request, code="busy",
                    retry_after=RETRY_AFTER_SECONDS,
                )

            result = pipeline.activate_from_values(
                conn,
                values=cleaned,
                generation=generation,
                universe_hash=body.get("universe_hash"),
                spec_version=body.get("spec_version"),
                transport="agent",
                api_key_id=who.api_key_id,
            )
            store.record_agent_submit(
                conn,
                agent_id=_agent_id(request, who),
                result=result.status if result.ok else f"{result.status}:{result.reason}",
            )
            conn.commit()
    except DatabaseNotConfigured as exc:
        return _error(str(exc), status=503, request=request, code="unavailable")
    except Exception as exc:
        rid = request_id_of(request)
        log.exception("agent: enrichment submission failed (request %s)", rid)
        return _error(
            f"The submission could not be processed. ({type(exc).__name__})",
            status=500, request=request, code="failed",
        )

    payload = {
        "status": result.status,
        "message": result.message,
        "snapshot_id": result.snapshot_id,
        "generation": result.generation,
        "value_count": result.value_count,
        "is_current": result.is_current,
        "uncovered": list(result.uncovered),
        "reason": result.reason,
    }
    # A refusal is a 409, not a 400: the payload is well-formed and the *state*
    # is what rejects it. The agent's correct response is to re-fetch the
    # universe and rebuild, which is a different action from fixing a bad
    # request, and a status code it can branch on is how it tells them apart.
    return JSONResponse(payload, status_code=200 if result.ok else 409)


def _value(raw: Any) -> dict[str, Any]:
    """One submitted value, checked for shape rather than for truth.

    Whether the value is *right* is Bloomberg's business and the operator's.
    Whether it is a value at all is this function's, and the database's CHECK
    constraints are the backstop underneath it.
    """
    if not isinstance(raw, dict):
        raise TypeError("each value must be an object")
    field = str(raw["field"])
    if field not in {f.value for f in et.Field}:
        raise ValueError(f"unknown field {field!r}")
    status = str(raw.get("status") or "current")
    if status not in {s.value for s in et.Status}:
        raise ValueError(f"unknown status {status!r}")
    # NaN and Infinity, refused here rather than at the database.
    #
    # `json.loads` -- what Starlette uses -- accepts the non-standard `NaN`,
    # `Infinity` and `-Infinity` literals, and the `esv_num_finite` CHECK only
    # excludes NaN, because Postgres 16+ allows an infinite `numeric`. So an
    # infinity could be stored and then printed in a client's Excel column.
    #
    # This codebase treats that as an absolute rule everywhere else --
    # `Metric.of` refuses them, `Reading.__post_init__` refuses them, the
    # payload sweeps refuse them -- and an agent-shaped hole in it would be a
    # hole all the same.
    number = raw.get("value_num")
    if number is not None:
        if isinstance(number, bool) or not isinstance(number, (int, float)):
            raise TypeError("value_num must be a number")
        if not math.isfinite(number):
            raise ValueError("value_num must be finite (not NaN or Infinity)")

    # A malformed date must be a 400 naming the field, not a 500 naming an
    # exception class. `date.fromisoformat` is what the driver would eventually
    # attempt; doing it here makes the refusal specific.
    day = raw.get("value_date")
    if day is not None:
        if not isinstance(day, str):
            raise TypeError("value_date must be an ISO date string")
        _date.fromisoformat(day)

    when = raw.get("source_as_of")
    if when is not None:
        if not isinstance(when, str):
            raise TypeError("source_as_of must be an ISO timestamp string")
        datetime.fromisoformat(when)

    return {
        "security_id": str(raw["security_id"]),
        "field": field,
        "source": et.Source.BLOOMBERG.value,
        "value_text": raw.get("value_text"),
        "value_num": number,
        "value_date": day,
        "status": status,
        "source_as_of": when,
    }


def _agent_id(request: Request, who: Any) -> str:
    """Which workstation this is.

    The agent may name itself with a header, so a firm running two Bloomberg
    machines can tell them apart on the admin screen. It is **not** trusted for
    anything: no decision reads `enrichment_agent_state`, and the key is what
    authorises. A caller that sends nothing gets its key's own identifier, which
    is always available and always distinct.
    """
    named = (request.headers.get("x-ramos-agent") or "").strip()
    if named:
        return named[:64]
    return f"key:{(who.api_key_id or 'unknown')[:32]}"
