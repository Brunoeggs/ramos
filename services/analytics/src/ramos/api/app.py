"""The web application: ASGI entry point, JSON API, and the dashboard.

Run it. There is nothing else in the loop:

    uvicorn ramos.api.app:app --host 0.0.0.0 --port 8000

Then open http://localhost:8000. `scripts/start.ps1` is a convenience wrapper
around exactly that command — it frees the port first and opens a browser — and
it is optional. This module is the application; uvicorn is the server; the
browser is the client. Nothing else needs to be running.

The frontend is served from `api/static/` by the mount below, as real `.css` and
`.js` files with their own cache headers. Screens are rendered server-side and
work with JavaScript switched off; the script layer adds sorting, filtering, the
security lookup and the rail, none of which anything depends on.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import date, datetime
from typing import Any

import logging

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
)
from fastapi.staticfiles import StaticFiles

from ramos.api import design as d
from ramos.api.design import esc, icon
from ramos.config import DOCS_DIR, ENGINE_VERSION, settings

#: The interactive API explorer is off unless a deployment asks for it. It is a
#: complete, navigable map of every route and every model — useful on a laptop,
#: and not something a deployment has any reason to publish. When it is enabled it
#: is still behind a login: `platform.routes` classifies `/docs`, `/redoc` and
#: `/openapi.json` as authenticated (§29).
_docs = settings.security.expose_docs

app = FastAPI(
    title="Ramos Analytics",
    version=ENGINE_VERSION,
    description="Portfolio construction and risk analytics engine.",
    docs_url="/docs" if _docs else None,
    redoc_url="/redoc" if _docs else None,
    openapi_url="/openapi.json" if _docs else None,
)

#: The frontend. Mounted before the routers so `/static/...` never falls through
#: to a screen route, and `html=False` so a missing asset 404s instead of quietly
#: serving a directory listing or an index page.
app.mount("/static", StaticFiles(directory=d.STATIC_DIR, html=False), name="static")

#: What Postgres raises when a non-UUID string is compared against a uuid column.
#: Resolved once, and falling back to a class nothing raises when psycopg is absent,
#: so this module still imports without the database extra installed.
try:  # pragma: no cover - depends on an optional extra
    from psycopg.errors import InvalidTextRepresentation as _BadIdentifier
except Exception:  # pragma: no cover

    class _BadIdentifier(Exception):
        pass

# Imported after `app` exists because both routers import helpers from this
# module's design layer; including them here rather than at the bottom keeps the
# route table in one place.
from ramos.api.analytics import router as analytics_screen  # noqa: E402
from ramos.api.comparison import router as comparison_screen  # noqa: E402
from ramos.api.risk import router as risk_screen  # noqa: E402
from ramos.api.alignment import router as alignment_screen  # noqa: E402
from ramos.api.riskprofile import router as risk_profile_screen  # noqa: E402
from ramos.api.portfolios import router as portfolio_api  # noqa: E402
from ramos.api.scenarios import router as scenarios_screen  # noqa: E402
from ramos.api.activity import router as activity_screen  # noqa: E402
from ramos.api.monitoring import router as monitoring_screen  # noqa: E402
from ramos.api.projection import router as projection_screen  # noqa: E402
from ramos.api.reports import router as reports_screen  # noqa: E402
from ramos.api.transition import router as transition_screen  # noqa: E402
from ramos.api.sections import router as section_screens  # noqa: E402
from ramos.api.views import router as portfolio_screens  # noqa: E402
from ramos.api.auth import router as auth_screens  # noqa: E402
from ramos.api.admin import router as admin_screens  # noqa: E402
from ramos.api.agent import router as agent_api  # noqa: E402
from ramos.api.documentation import router as documentation_screens  # noqa: E402
from ramos.api.enrichment import router as enrichment_screens  # noqa: E402
from ramos.api.funds import router as fund_screens  # noqa: E402
from ramos.api.optimizer import router as optimizer_screen  # noqa: E402
from ramos.api.options import router as options_screen  # noqa: E402
from ramos.api.publicapi import router as public_api  # noqa: E402
from ramos.api.currency import router as currency_routes  # noqa: E402
from ramos.api.models import router as model_screens  # noqa: E402
from ramos.api.discovery import router as discovery_screen  # noqa: E402
from ramos.api.platform_hub import router as platform_screens  # noqa: E402
from ramos.api.security import BodyTooLarge, SecurityMiddleware  # noqa: E402
from ramos.jobs.seed import seed_quietly  # noqa: E402

app.include_router(portfolio_api)
app.include_router(portfolio_screens)
app.include_router(analytics_screen)
app.include_router(comparison_screen)
app.include_router(risk_screen)
app.include_router(alignment_screen)
app.include_router(risk_profile_screen)
app.include_router(scenarios_screen)
app.include_router(reports_screen)
app.include_router(monitoring_screen)
app.include_router(transition_screen)
app.include_router(projection_screen)
app.include_router(activity_screen)
app.include_router(section_screens)
app.include_router(auth_screens)
app.include_router(admin_screens)
app.include_router(enrichment_screens)
app.include_router(documentation_screens)
# The workstation agent. Separate from `/api/v1`, which is read-only by
# construction -- see the module docstring.
app.include_router(agent_api)
app.include_router(optimizer_screen)
app.include_router(options_screen)
app.include_router(public_api)
app.include_router(currency_routes)
# Phase 9. Included after the screens they delegate to, so an import cycle
# cannot form: `models.py` imports each screen module lazily, inside the
# handler, for exactly this reason.
app.include_router(model_screens)
# The fund drill-down lives one level inside a model, so it is registered with
# the workspace screens and resolves its ambient model through the same
# `models.in_workspace` wrapper every other section uses.
app.include_router(fund_screens)
app.include_router(discovery_screen)
app.include_router(platform_screens)

# ------------------------------------------------------------------ security
#
# Added last so that it wraps every router above. This is the only place identity,
# authorization, CSRF and the tenant scope are established; there is no route that
# reaches a handler without passing through it, which is what lets the handlers
# themselves stay free of access-control code.
app.add_middleware(SecurityMiddleware, routes_owner=app)


@app.exception_handler(BodyTooLarge)
def _body_too_large(request: Request, exc: BodyTooLarge) -> JSONResponse:
    """A body that ran past the cap while being read, rather than while declared.

    The middleware refuses an oversized `Content-Length` before the handler is
    reached; this is the chunked case, where the size is only discovered part way
    through. Answered the same way, so a caller cannot tell which check caught
    them and learn the limit's shape by probing.
    """
    from ramos.api.security import request_id_of

    logging.getLogger(__name__).info("oversized body on %s", request.url.path)
    return JSONResponse(
        {"detail": "That request is too large.", "request_id": request_id_of(request)},
        status_code=413,
    )


@app.exception_handler(_BadIdentifier)
def _malformed_identifier(request: Request, exc: _BadIdentifier) -> JSONResponse:
    """A path parameter that is not a valid identifier is a 404, not a 500.

    Postgres raises `InvalidTextRepresentation` when a string that is not a UUID
    is compared against a uuid column. The query itself is parameterised — nothing
    is injected, and an attacker's `\'; DROP TABLE ...` arrives as a literal value
    — but the *result* was an unhandled exception, which is a 500 carrying a
    database error class to whoever sent it.

    Answered as "no such object", identically to a well-formed identifier that
    does not exist, so a caller learns nothing from the difference (§19).
    """
    from ramos.api.security import request_id_of

    logging.getLogger(__name__).info(
        "malformed identifier on %s [%s]", request.url.path, request_id_of(request)
    )
    if request.url.path.startswith("/api/v1"):
        body = {
            "error": {
                "code": "not_found",
                "message": "No such object.",
                "request_id": request_id_of(request),
            }
        }
    else:
        body = {"detail": "not found", "request_id": request_id_of(request)}
    return JSONResponse(body, status_code=404)


@asynccontextmanager
async def _lifespan(_: FastAPI):
    """Check the deployment, then reconcile the shipped definitions, once.

    The configuration check comes first and raises, which stops `uvicorn` with
    the reasons printed. That ordering is the point: every problem it looks for
    is one that leaves a *working* application — a session cookie without
    `Secure`, a `Host` allow-list nobody filled in, an unbounded request body.
    Left to be discovered at first use, they are found by whoever the weakness
    is eventually used against.

    The seed then runs unscoped, which is the only condition under which the
    row-level policy permits a system row to be written — so it cannot happen
    from inside a request even by accident.
    """
    settings.security.check_startup()

    # And prove the middleware can still see the routes it exists to protect.
    # The routers are reached through a private FastAPI attribute, so a version
    # that restructures it would leave every check silently skipped rather than
    # failing — see `SecurityMiddleware.verify_inventory`.
    for middleware in app.user_middleware:
        if middleware.cls is SecurityMiddleware:
            unreachable = SecurityMiddleware(app, routes_owner=app).verify_inventory()
            if unreachable:
                listed = "\n".join(f"  - {row}" for row in unreachable[:20])
                more = "" if len(unreachable) <= 20 else f"\n  ... and {len(unreachable) - 20} more"
                raise RuntimeError(
                    "Refusing to start: the security middleware cannot resolve "
                    f"{len(unreachable)} of the routes it is meant to protect. A "
                    "request to one of these would be served with no "
                    "authentication, authorization, CSRF or tenant scope.\n"
                    f"{listed}{more}"
                )
            break

    seed_quietly()
    yield


app.router.lifespan_context = _lifespan


# --------------------------------------------------------------------- helpers


def _query(sql: str, params: tuple = ()) -> list[tuple]:
    from ramos.db.engine import session

    with session() as conn:
        return conn.execute(sql, params).fetchall()


def _db_ok() -> tuple[bool, str]:
    try:
        _query("SELECT 1")
        return True, "connected"
    except Exception as exc:
        return False, str(exc).split("\n")[0][:160]


# ------------------------------------------------------------------ JSON API


@app.get("/api/health")
def health() -> JSONResponse:
    """Liveness, and nothing else, to an anonymous caller.

    This route is `PUBLIC` — it is what a tunnel, a service manager or an uptime
    check probes, and none of those can hold a credential. So it answers the one
    question a probe asks and no other.

    What it used to answer as well: the engine version, whether a vendor API key
    was configured, and the full analytic-convention fingerprint. None of that is
    a secret, and all of it is reconnaissance — it tells an unauthenticated
    caller which build is running and which integrations are live, before they
    have proved anything at all. The detailed view still exists for an operator,
    behind a login, at `/api/health/detail`.

    The database is still consulted, because a process that cannot reach Postgres
    is not serving and a probe that says otherwise is worse than no probe. Only
    the verdict crosses the boundary; the driver's own error text — which names
    hosts, ports and roles — stays in the log.
    """
    ok, detail = _db_ok()
    if not ok:
        logging.getLogger(__name__).warning("health probe: database unreachable: %s", detail)
    return JSONResponse(
        {"status": "ok" if ok else "degraded"},
        status_code=200 if ok else 503,
    )


@app.get("/api/health/detail")
def health_detail(request: Request) -> dict[str, Any]:
    """What the health probe used to say, for a caller who has signed in.

    The driver's own error text is gated further, to an administrator, exactly as
    it is on `/settings`. It names the host, the port and the rejected role —
    which is what an operator needs to tell "wrong password" from "not running",
    and what a viewer in some other workspace has no use for. This route is
    `AUTHENTICATED`, the lowest bar the application has, so without the gate the
    two screens would disagree about the same sentence.
    """
    from ramos.api.sections import _may_manage

    ok, detail = _db_ok()
    privileged = _may_manage(request)
    return {
        "engine_version": ENGINE_VERSION,
        "database": {
            "ok": ok,
            "detail": detail if privileged else ("connected" if ok else "unavailable"),
        },
        "uw_api_key_configured": bool(settings.uw_api_key),
        "conventions": settings.conventions.fingerprint(),
    }


@app.get("/api/securities")
def securities() -> list[dict[str, Any]]:
    rows = _query(
        """
        SELECT s.ticker, s.name, s.asset_type, s.sector_canonical,
               count(b.day)  AS bars,
               min(b.day)    AS first_day,
               max(b.day)    AS last_day,
               c.basis, c.confidence, c.annual_yield_impact
        FROM security s
        LEFT JOIN price_bar b ON b.security_id = s.id AND b.session = 'r'
        LEFT JOIN LATERAL (
            SELECT basis, confidence, annual_yield_impact
            FROM adjustment_classification
            WHERE security_id = s.id
            ORDER BY computed_at DESC LIMIT 1
        ) c ON true
        GROUP BY s.ticker, s.name, s.asset_type, s.sector_canonical,
                 c.basis, c.confidence, c.annual_yield_impact
        ORDER BY s.ticker
        """
    )
    return [
        {
            "ticker": r[0],
            "name": r[1],
            "asset_type": r[2],
            "sector": r[3],
            "bars": r[4],
            "first_day": r[5].isoformat() if r[5] else None,
            "last_day": r[6].isoformat() if r[6] else None,
            "adjustment_basis": r[7],
            "confidence": r[8],
            "annual_yield_impact": float(r[9]) if r[9] is not None else None,
        }
        for r in rows
    ]


@app.get("/api/securities/{ticker}/classification")
def classification(ticker: str) -> list[dict[str, Any]]:
    rows = _query(
        """
        SELECT c.basis, c.confidence, c.events_used, c.mean_dividend_yield,
               c.observed_shift, c.z_if_price_return, c.z_if_total_return,
               c.annual_yield_impact, c.notes, c.engine_version, c.computed_at
        FROM adjustment_classification c
        JOIN security s ON s.id = c.security_id
        WHERE s.ticker = %s
        ORDER BY c.computed_at DESC
        """,
        (ticker.upper(),),
    )
    if not rows:
        raise HTTPException(404, f"no classification for {ticker.upper()}")
    return [
        {
            "basis": r[0],
            "confidence": r[1],
            "events_used": r[2],
            "mean_dividend_yield": float(r[3]) if r[3] is not None else None,
            "observed_shift": float(r[4]) if r[4] is not None else None,
            "z_if_price_return": float(r[5]) if r[5] is not None else None,
            "z_if_total_return": float(r[6]) if r[6] is not None else None,
            "annual_yield_impact": float(r[7]) if r[7] is not None else None,
            "notes": r[8],
            "engine_version": r[9],
            "computed_at": r[10].isoformat(),
        }
        for r in rows
    ]


@app.get("/api/data-quality")
def data_quality() -> list[dict[str, Any]]:
    rows = _query(
        """
        SELECT s.ticker, f.issue, f.severity, f.day_from, f.detail,
               f.detected_at, f.last_seen_at
        FROM data_quality_flag f
        LEFT JOIN security s ON s.id = f.security_id
        WHERE f.resolved_at IS NULL
        ORDER BY f.severity DESC, s.ticker, f.day_from
        """
    )
    return [
        {
            "ticker": r[0],
            "issue": r[1],
            "severity": r[2],
            "day": r[3].isoformat() if r[3] else None,
            "detail": r[4],
            "detected_at": r[5].isoformat(),
            "last_seen_at": r[6].isoformat(),
        }
        for r in rows
    ]


@app.get("/api/risk-free")
def risk_free() -> list[dict[str, Any]]:
    tenor = settings.conventions.risk_free_tenor
    rows = _query(
        """
        SELECT day, annual_rate FROM risk_free_rate
        WHERE tenor = %s ORDER BY day
        """,
        (tenor,),
    )
    return [{"day": r[0].isoformat(), "annual_rate": float(r[1])} for r in rows]


# ================================================================== fragments
#
# Presentation only. Nothing here touches the database or computes a number the
# domain layer already computes — a screen that does arithmetic is a screen that
# disagrees with the API.


#: Retained under its original name: imported by the API tests as the unit that
#: proves an internal issue code never reaches a screen verbatim.
_issue_cell = d.issue_label


def _bars_axis(spans: list[dict], lo: date, hi: date) -> str:
    """Per-security coverage as spans on one shared axis.

    The window every holding shares is the fact that governs what a portfolio can
    honestly be measured over, and it is unreadable as a column of two dates per
    row: the reader has to hold ten pairs of dates in their head and find the
    latest start. Drawn on one axis, it is the shape of the block.
    """
    total = max((hi - lo).days, 1)

    def offset(value: date) -> float:
        return max(0.0, min(100.0, (value - lo).days / total * 100))

    # The shared window: starts at the latest first bar, ends at the earliest
    # last bar. A single recent listing caps the whole set.
    #
    # Drawn as an overlay across every lane rather than inside the first one. As a
    # child of one row's track it was a 22px dash beside the first ticker, which
    # reads as a stray mark; a window is only a window if it crosses the rows it
    # constrains.
    window = ""
    if spans:
        w_start = max(s["first"] for s in spans)
        w_end = min(s["last"] for s in spans)
        if w_end > w_start:
            left = offset(w_start)
            window = (
                f'<div class="tl-window" style="left:{left:.3f}%;'
                f'width:{offset(w_end) - left:.3f}%" '
                f'title="Window shared by every security: {d.day(w_start)} to '
                f'{d.day(w_end)}"></div>'
            )
    overlay = (
        '<div class="tl-overlay" aria-hidden="true"><span></span>'
        f'<div class="tl-window-host">{window}</div><span></span></div>'
    )

    rows = []
    for s in spans:
        left = offset(s["first"])
        width = max(0.35, offset(s["last"]) - left)
        tone = "total-return" if s["basis"] == "total_return" else ""
        if not s["basis"]:
            tone = "unclassified"
        label = (
            f'{s["ticker"]}: {d.day(s["first"])} to {d.day(s["last"])} '
            f'({d.years(s["first"], s["last"])})'
        )
        rows.append(
            '<div class="tl-row">'
            f'<a class="tl-tick" href="/securities/{esc(s["ticker"])}">{esc(s["ticker"])}</a>'
            '<div class="tl-track">'
            f'<span class="tl-span {tone}" style="left:{left:.3f}%;width:{width:.3f}%" '
            f'title="{esc(label)}"></span></div>'
            f'<span class="num" style="color:var(--muted)">{d.years(s["first"], s["last"])}</span>'
            "</div>"
        )

    # A grid line every five years of the range, expressed as a percentage step
    # so it stays put at any width.
    step = max(4.0, min(50.0, 5 * 365.25 / total * 100))
    mid = lo + (hi - lo) / 2
    return (
        f'<div class="timeline" data-timeline style="--tl-gridstep:{step:.3f}%">'
        f'<div class="tl-lanes">{overlay}{"".join(rows)}</div>'
        '<div class="tl-axis"><span></span>'
        f'<span class="tl-axis-scale"><span>{lo.year}</span><span>{mid.year}</span>'
        f"<span>{hi.year}</span></span><span></span></div></div>"
    )


def _series(points: list[tuple[date, float]], *, tenor: str) -> str:
    """The risk-free curve the engine will discount by, as one line.

    Content, not ornament: this series is an input to every risk statistic Phase
    2 computes, and its level is the difference between a Sharpe ratio that means
    something and one that does not. Drawn as an SVG path from the stored
    monthly observations; no chart library, and the numbers are the stored
    numbers.
    """
    if len(points) < 2:
        return d.empty(
            "No rate history stored",
            "Run <code>start.bat ingest</code> to fetch the treasury series.",
        )

    lo = min(p[1] for p in points)
    hi = max(p[1] for p in points)
    span = (hi - lo) or 1.0
    n = len(points) - 1

    def xy(i: int, rate: float) -> str:
        x = i / n * 100
        y = 38 - (rate - lo) / span * 34
        return f"{x:.2f},{y:.2f}"

    line = " ".join(xy(i, p[1]) for i, p in enumerate(points))
    area = f"0,40 {line} 100,40"
    last_day, last_rate = points[-1]

    return (
        f'<div class="series">'
        f'<div class="series-head"><span class="series-now">{last_rate * 100:.2f}%</span>'
        f'<span class="series-when">{d.humanize(tenor)} &middot; {d.day(last_day)}</span></div>'
        '<svg viewBox="0 0 100 40" preserveAspectRatio="none" role="img" '
        f'aria-label="{d.humanize(tenor)} treasury rate, {points[0][0].year} to '
        f'{last_day.year}, currently {last_rate * 100:.2f}%">'
        f'<polygon class="area" points="{area}"/>'
        f'<polyline class="line" points="{line}"/>'
        "</svg>"
        f'<div class="series-scale"><span>{points[0][0].year}</span>'
        f'<span>low {lo * 100:.2f}%</span><span>high {hi * 100:.2f}%</span>'
        f"<span>{last_day.year}</span></div></div>"
    )


def _attention(flags: list[dict]) -> str:
    """Open data-quality flags: what a person has to look at.

    A list rather than a table, because there are few of them and each needs its
    sentence — and the sentence is the entire value of the row.
    """
    if not flags:
        return d.empty(
            "Nothing needs attention",
            "Every ingested security reconciled cleanly against its corporate actions.",
        )
    items = []
    for f in flags:
        items.append(
            "<li>"
            f'<a class="who" href="/securities/{esc(f["ticker"] or "")}">'
            f'{esc(f["ticker"] or "—")}</a>'
            f'<div class="what"><strong>{d.issue_label(f["issue"])}</strong>'
            f'<span class="sev sev-{esc(f["severity"])}">{esc(f["severity"])}</span>'
            f'<span class="when">{d.day(f["day"])}</span></div>'
            f'<p class="why">{d.detail_text(f["detail"])}</p>'
            "</li>"
        )
    return f'<ul class="attn">{"".join(items)}</ul>'


def _securities_table(rows: list[dict]) -> str:
    body = []
    for s in rows:
        impact = s["annual_yield_impact"]
        ticker = esc(s["ticker"])
        body.append(
            f'<tr data-href="/securities/{ticker}">'
            f'<td class="tick"><a href="/securities/{ticker}">{ticker}</a></td>'
            f'<td class="name">{esc(s["name"] or d.DASH)}</td>'
            f'<td class="mono" style="color:var(--muted)">{esc(s["asset_type"] or d.DASH)}</td>'
            f'<td>{d.sector_cell(s["sector"], ticker)}</td>'
            f'<td class="num" data-sort-value="{s["bars"] or 0}">{d.count(s["bars"])}</td>'
            f'<td class="mono" data-sort-value="{esc(s["first_day"] or "")}">'
            f'{d.day(s["first_day"])}</td>'
            f'<td class="mono">{d.day(s["last_day"])}</td>'
            f'<td class="num">{d.years(s["first_day"], s["last_day"])}</td>'
            f'<td>{d.basis_cell(s["adjustment_basis"])}</td>'
            f'<td>{d.conf_cell(s["confidence"])}</td>'
            f'<td class="num" data-sort-value="{impact if impact is not None else ""}">'
            f'{f"{impact * 100:.3f}%" if impact is not None else d.DASH}</td>'
            "</tr>"
        )
    head = (
        '<tr><th data-sort="text">Ticker</th><th data-sort="text">Name</th>'
        '<th data-sort="text">Type</th><th data-sort="text">Sector</th>'
        '<th class="num" data-sort="num">Bars</th>'
        '<th data-sort="text">First bar</th><th data-sort="text">Last bar</th>'
        '<th class="num" data-sort="num">Span</th>'
        '<th data-sort="text">Basis</th><th data-sort="text">Confidence</th>'
        '<th class="num" data-sort="num">Yield impact</th></tr>'
    )
    return d.table(head, "".join(body), sortable=True, id="securities-table")


def _portfolios_table(rows: list[dict]) -> str:
    body = []
    for p in rows:
        pid = esc(p["id"])
        body.append(
            f'<tr data-href="/models/{pid}">'
            f'<td><a href="/models/{pid}">{esc(p["name"])}</a></td>'
            f'<td class="name">{esc(p["description"] or d.DASH)}</td>'
            f'<td>{esc(d.mode_label(p["construction_mode"]))}</td>'
            f'<td>{esc(d.policy_label(p["rebalance_policy"]))}</td>'
            f'<td class="num">{d.count(p["holdings"])}</td>'
            f'<td class="num">v{p["version_no"] or 1}</td>'
            f'<td class="mono" data-sort-value="{esc(p["updated_at"] or "")}">'
            f'{d.when(p["updated_at"])}</td>'
            "</tr>"
        )
    head = (
        '<tr><th data-sort="text">Portfolio</th><th data-sort="text">Description</th>'
        '<th data-sort="text">Sizing</th><th data-sort="text">Rebalance</th>'
        '<th class="num" data-sort="num">Holdings</th>'
        '<th class="num" data-sort="num">Version</th>'
        '<th data-sort="text">Last saved</th></tr>'
    )
    return d.table(head, "".join(body), sortable=True, tall=True, id="portfolios-table")


def _conventions_strip() -> str:
    c = settings.conventions
    return d.figures(
        [
            d.figure("Engine", f"<span>{esc(ENGINE_VERSION)}</span>", lead=True,
                     sub="Stamped on every stored result"),
            d.figure("Return basis", esc(d.humanize(c.return_basis))),
            d.figure("Trading days / year", str(c.trading_days_per_year)),
            d.figure("Risk-free tenor", esc(d.humanize(c.risk_free_tenor))),
            d.figure("Interpolation", esc(c.risk_free_interpolation)),
        ]
    )


# =================================================================== screens


def _no_database(detail: str, *, title: str, section: str) -> str:
    """The screen every database-backed section falls back to when the store is gone.

    The markup lives in `design.database_down` so that the analytics screen tells a
    reader exactly what the dashboard tells them about the same outage. This
    remains as the local spelling the screens in this module already call.
    """
    return d.database_down(detail, title=title, section_key=section)


@app.get("/")
def home() -> RedirectResponse:
    """The front door, which is now the Models list.

    Phase 9. This used to render the dashboard below. Five of that screen's six
    sections are stored-coverage, data-quality and engine-convention material —
    valuable, and not what an advisor opens the product to do. It moved to
    `/platform/overview` intact rather than being trimmed, and the root now goes
    where the work is.
    """
    return RedirectResponse("/models", status_code=303)


@app.get("/platform/overview", response_class=HTMLResponse)
def dashboard() -> str:
    """Stored coverage, in the shape the dashboard always had.

    Unchanged from Phase 0-8 apart from its route and the rail row it marks:
    same six sections, same queries, same figures. Composed by rank rather than by
    section order: what the platform can measure over, what needs a human, what you
    work on, then the inventory underneath. Every figure on it is read from the
    database at request time — there is no sample data here, and a zero is rendered
    as a zero.
    """
    ok, detail = _db_ok()
    if not ok:
        return _no_database(detail, title="Coverage", section="platform")

    conv = settings.conventions
    counts = _query(
        """
        SELECT (SELECT count(*) FROM security),
               (SELECT count(*) FROM price_bar),
               (SELECT count(*) FROM corporate_action),
               (SELECT count(*) FROM data_quality_flag WHERE resolved_at IS NULL),
               (SELECT count(*) FROM portfolio WHERE NOT is_archived),
               (SELECT count(*) FROM security s WHERE s.asset_type = 'etf')
        """
    )[0]
    n_sec, n_bars, _n_ca, n_flags, n_port, n_etf = counts

    rows = securities()
    covered = [s for s in rows if s["first_day"] and s["last_day"]]
    spans = [
        {
            "ticker": s["ticker"],
            "first": date.fromisoformat(s["first_day"]),
            "last": date.fromisoformat(s["last_day"]),
            "basis": s["adjustment_basis"],
        }
        for s in covered
    ]

    if spans:
        lo = min(s["first"] for s in spans)
        hi = max(s["last"] for s in spans)
        w_start, w_end = max(s["first"] for s in spans), min(s["last"] for s in spans)
        span_years = d.years(lo, hi)
        shared = d.years(w_start, w_end) if w_end > w_start else d.DASH
        coverage_sub = f'{d.day(lo)} <span class="joiner">to</span> {d.day(hi)}' 
    else:
        lo = hi = date.today()
        span_years, shared, coverage_sub = d.DASH, d.DASH, "nothing ingested yet"

    strip = d.state_strip(
        [
            ("engine", esc(ENGINE_VERSION)),
            ("basis", esc(d.humanize(conv.return_basis))),
            ("rf", esc(d.humanize(conv.risk_free_tenor))),
            ("uw key", "set" if settings.uw_api_key else "missing"),
            ("as of", f"{datetime.now():%H:%M}"),
        ]
    )
    head = d.page_head(
        "Dashboard",
        sub="Everything below is read from the store at request time.",
        strip=strip,
        actions=(
            '<button type="button" class="btn" data-reload>'
            f'{icon("refresh")}<span class="btn-label">Refresh</span></button>'
            f'<a class="btn primary" href="/models/new">{icon("plus")}'
            "<span>New model</span></a>"
        ),
    )

    band = d.figures(
        [
            d.figure(
                "Verified coverage",
                f"<span>{span_years}</span>",
                note=f"{shared} shared by every holding",
                sub=coverage_sub,
                lead=True,
            ),
            d.figure("Models", f"<span>{d.count(n_port)}</span>",
                     tone="" if n_port else "zero"),
            d.figure("Securities", f"<span>{d.count(n_sec)}</span>",
                     note=f"{n_etf} etf" if n_etf else ""),
            d.figure("Price bars", f"<span>{d.count(n_bars)}</span>"),
            d.figure(
                "Open flags",
                f"<span>{d.count(n_flags)}</span>",
                tone="neg" if n_flags else "zero",
                note="need review" if n_flags else "clean",
            ),
        ]
    )

    flags = data_quality()
    rf_rows = _query(
        "SELECT day, annual_rate FROM risk_free_rate WHERE tenor = %s ORDER BY day",
        (conv.risk_free_tenor,),
    )
    rf_points = [(r[0], float(r[1])) for r in rf_rows]

    coverage_panel = d.panel(
        _bars_axis(spans, lo, hi) if spans else d.empty(
            "No securities ingested",
            "Run <code>start.bat ingest</code> to fetch and persist the default basket, "
            "or add tickers from the portfolio builder.",
            actions=f'<a class="btn" href="/models/new">{icon("plus")}'
            "<span>Open the builder</span></a>",
        ),
        heading="Stored coverage",
        meta=f"{len(spans)} securities &middot; {span_years} span",
        flush=True,
        foot=(
            '<div class="tl-legend" style="padding:0;border:0">'
            '<span><i class="swatch" aria-hidden="true"></i>price-only</span>'
            '<span><i class="swatch total-return" aria-hidden="true"></i>total-return</span>'
            '<span><i class="swatch unclassified" aria-hidden="true"></i>unclassified</span>'
            '<span><i class="swatch window" aria-hidden="true"></i>window shared by all</span>'
            "</div>"
        ),
    )

    right = d.panel(
        _attention(flags),
        heading="Attention",
        meta=f"{len(flags)} open" if flags else "clear",
        flush=True,
    )
    right += d.panel(
        _series(rf_points, tenor=conv.risk_free_tenor),
        heading="Risk-free rate",
        meta=f"{len(rf_points)} observations",
        flush=True,
    )

    from ramos.db import portfolios as store
    from ramos.db.engine import session

    with session() as conn:
        user_id = store.current_user_id(conn)
        portfolios = store.list_portfolios(conn)

    if portfolios:
        port_block = _portfolios_table(portfolios)
    else:
        port_block = (
            '<div class="table-wrap tall">'
            + d.empty(
                "No portfolios yet",
                "Build one holding by holding, or paste a list of tickers and weights and "
                "let the importer read it.",
                actions=(
                    f'<a class="btn primary" href="/models/new">{icon("plus")}'
                    "<span>New model</span></a>"
                    f'<a class="btn" href="/import">{icon("inbox")}<span>Import a list</span></a>'
                ),
            )
            + "</div>"
        )

    body = f"""
{head}
{band}
<div class="split">
  <div class="stack">{coverage_panel}</div>
  <div class="stack">{right}</div>
</div>
{d.section(
    port_block,
    heading="Models",
    meta=f"{len(portfolios)} active",
    actions=f'<a class="btn" href="/models">{icon("layers")}<span>All models</span></a>',
)}
{d.section(
    d.table_bar(
        "", filter_for="securities-table", count_text=f"{len(rows)} rows"
    ) + _securities_table(rows),
    heading="Securities",
    meta=f"{sum(1 for s in rows if s['adjustment_basis'] == 'total_return')} dividend-adjusted",
    note="Adjustment basis is classified per security rather than assumed: the vendor "
         "embeds dividends for some tickers and not others. Open a ticker for the "
         "evidence behind its classification.",
)}
{d.section(_conventions_strip(), heading="Engine conventions",
           note="Stamped onto every stored result. Changing one invalidates cached "
                "analytics by design rather than silently serving numbers computed "
                "under the old assumption.")}
"""
    return d.page(
        body,
        title=f"Coverage / {d.APP_NAME}",
        section="platform",
        crumb=d.crumbs([("Platform", "/platform")], "Coverage"),
        health=d.health_chip(True),
    )


@app.get("/data-spine", response_class=HTMLResponse)
def data_spine() -> str:
    """What the store actually contains, in full.

    The dashboard shows the parts of this that inform a decision; this screen is
    the inventory, including the counts that only matter when something is wrong.
    """
    ok, detail = _db_ok()
    if not ok:
        return _no_database(detail, title="Data spine", section="platform")

    counts = _query(
        """
        SELECT (SELECT count(*) FROM security),
               (SELECT count(*) FROM price_bar),
               (SELECT count(*) FROM corporate_action),
               (SELECT count(*) FROM adjustment_classification),
               (SELECT count(*) FROM risk_free_rate),
               (SELECT count(*) FROM data_quality_flag WHERE resolved_at IS NULL),
               (SELECT count(*) FROM data_quality_flag WHERE resolved_at IS NOT NULL)
        """
    )[0]
    rows = securities()
    flags = data_quality()

    band = d.figures(
        [
            d.figure("Securities", f"<span>{d.count(counts[0])}</span>", lead=True,
                     sub=f"{d.count(counts[1])} regular-session price bars"),
            d.figure("Corporate actions", f"<span>{d.count(counts[2])}</span>"),
            d.figure("Classifications", f"<span>{d.count(counts[3])}</span>"),
            d.figure("Rate points", f"<span>{d.count(counts[4])}</span>"),
            d.figure(
                "Flags",
                f"<span>{d.count(counts[5])}</span>",
                note=f"{d.count(counts[6])} resolved",
                tone="neg" if counts[5] else "zero",
            ),
        ]
    )

    if flags:
        flag_rows = "".join(
            f'<tr><td class="tick"><a href="/securities/{esc(f["ticker"] or "")}">'
            f'{esc(f["ticker"] or d.DASH)}</a></td>'
            f"<td>{d.issue_label(f['issue'])}</td>"
            f'<td><span class="sev sev-{esc(f["severity"])}">{esc(f["severity"])}</span></td>'
            f'<td class="mono">{d.day(f["day"])}</td>'
            f'<td class="wrap" style="min-width:38ch;max-width:58ch">'
            f'{d.detail_text(f["detail"], 220)}</td>'
            f'<td class="mono" style="color:var(--muted)">{d.when(f["last_seen_at"])}</td></tr>'
            for f in flags
        )
        flag_block = d.table(
            '<tr><th data-sort="text">Ticker</th><th data-sort="text">Issue</th>'
            '<th data-sort="text">Severity</th><th data-sort="text">Day</th>'
            "<th>Detail</th><th>Last seen</th></tr>",
            flag_rows,
            sortable=True,
        )
        flag_note = (
            "Open flags are unique per security, issue and day. Re-detection refreshes "
            "them instead of adding duplicates, so this count tracks real problems "
            "rather than ingest runs."
        )
    else:
        flag_block = (
            '<div class="table-wrap">'
            + d.empty(
                "No open flags",
                "Every ingested security reconciled cleanly against its corporate actions.",
            )
            + "</div>"
        )
        flag_note = ""

    body = f"""
{d.page_head(
    "Data spine",
    qualifier="Phase 0",
    sub="Verified total-return series with the adjustment basis proven per security.",
    strip=d.state_strip([
        ("engine", esc(ENGINE_VERSION)),
        ("basis", esc(d.humanize(settings.conventions.return_basis))),
        ("rf", esc(d.humanize(settings.conventions.risk_free_tenor))),
    ]),
)}
{band}
{d.section(
    d.table_bar("", filter_for="securities-table", count_text=f"{len(rows)} rows")
    + _securities_table(rows),
    heading="Securities",
    meta=f"{len(rows)} stored",
    note="Coverage is per security and per session. A short span is not an error — it "
         "is the listing date, and it is what caps the window a portfolio holding it "
         "can be measured over.",
)}
{d.section(flag_block, heading="Data quality", meta=f"{len(flags)} open", note=flag_note)}
{d.section(_conventions_strip(), heading="Conventions")}
"""
    return d.page(body, title=f"Data spine / {d.APP_NAME}", section="platform",
                  crumb=d.crumbs([("Platform", "/platform")], "Data spine"),
                  health=d.health_chip(True))


@app.get("/securities/{ticker}", response_class=HTMLResponse)
def security_detail(ticker: str) -> str:
    """One security, with the evidence behind its adjustment classification.

    This screen exists so the classification is readable. The evidence was
    already computed and already exposed, but only as
    `/api/securities/{ticker}/classification` — which meant the honest answer to
    "why is NVDA total-return?" was "read this JSON". Raw JSON is a debugging
    surface, not an answer.
    """
    ok, detail = _db_ok()
    if not ok:
        return _no_database(detail, title=ticker.upper(), section="discovery")

    symbol = ticker.upper()
    rows = [s for s in securities() if s["ticker"] == symbol]
    if not rows:
        raise HTTPException(404, f"no stored security {symbol}")
    s = rows[0]

    try:
        evidence = classification(symbol)
    except HTTPException:
        evidence = []

    flags = [f for f in data_quality() if f["ticker"] == symbol]

    band = d.figures(
        [
            d.figure(
                "Coverage",
                f'<span>{d.years(s["first_day"], s["last_day"])}</span>',
                note=f'{d.count(s["bars"])} bars',
                sub=f'{d.day(s["first_day"])} <span class="joiner">to</span> '
                    f'{d.day(s["last_day"])}',
                lead=True,
            ),
            d.figure("Type", esc(s["asset_type"] or d.DASH)),
            d.figure("Sector", d.sector_cell(s["sector"], s["ticker"])),
            d.figure("Basis", d.basis_cell(s["adjustment_basis"])),
            d.figure(
                "Yield impact",
                f'<span>{s["annual_yield_impact"] * 100:.3f}%</span>'
                if s["annual_yield_impact"] is not None
                else f'<span>{d.DASH}</span>',
                note="per year",
            ),
        ]
    )

    if evidence:
        ev = evidence[0]
        ev_table = d.table(
            "",
            "".join(
                f'<tr><th>{esc(label)}</th><td class="mono">{value}</td></tr>'
                for label, value in [
                    ("Classified as", d.basis_cell(ev["basis"])),
                    ("Confidence", d.conf_cell(ev["confidence"])),
                    ("Dividend events used", d.count(ev["events_used"])),
                    ("Mean dividend yield", d.pct(ev["mean_dividend_yield"], 4)),
                    ("Observed price shift", d.pct(ev["observed_shift"], 4)),
                    (
                        "Deviation if price-return",
                        f'{ev["z_if_price_return"]:.2f}σ'
                        if ev["z_if_price_return"] is not None
                        else d.DASH,
                    ),
                    (
                        "Deviation if total-return",
                        f'{ev["z_if_total_return"]:.2f}σ'
                        if ev["z_if_total_return"] is not None
                        else d.DASH,
                    ),
                    ("Annual yield impact", d.pct(ev["annual_yield_impact"], 4)),
                    ("Engine version", esc(ev["engine_version"])),
                    ("Computed", d.when(ev["computed_at"])),
                ]
            ),
            kv=True,
        )
        ev_note = (
            "The two deviations are the test: each dividend event's ex-day price move is "
            "compared against what it would be if the vendor's series already contained "
            "the dividend and if it did not. The smaller deviation names the basis. "
            f"{esc(ev['notes'] or '')}"
        )
    else:
        ev_table = (
            '<div class="table-wrap">'
            + d.empty(
                "Not classified",
                "This security has no stored classification, so its adjustment basis is "
                "unknown and it is excluded from analytics rather than assumed.",
            )
            + "</div>"
        )
        ev_note = ""

    history = ""
    if len(evidence) > 1:
        history = d.section(
            d.table(
                '<tr><th>Computed</th><th>Basis</th><th>Confidence</th>'
                '<th class="num">Events</th><th class="num">Yield impact</th></tr>',
                "".join(
                    f'<tr><td class="mono">{d.when(e["computed_at"])}</td>'
                    f'<td>{d.basis_cell(e["basis"])}</td>'
                    f'<td>{d.conf_cell(e["confidence"])}</td>'
                    f'<td class="num">{d.count(e["events_used"])}</td>'
                    f'<td class="num">{d.pct(e["annual_yield_impact"], 4)}</td></tr>'
                    for e in evidence[1:]
                ),
            ),
            heading="Earlier classifications",
            meta=f"{len(evidence) - 1} superseded",
            note="Kept rather than overwritten: a basis that changed between engine "
                 "versions is itself a finding.",
        )

    flag_block = ""
    if flags:
        flag_block = d.section(
            f'<ul class="attn" style="border:var(--hair) solid var(--rule);'
            f'border-radius:var(--r);background:var(--surface)">'
            + "".join(
                f'<li><span class="who">{d.day(f["day"])}</span>'
                f'<div class="what"><strong>{d.issue_label(f["issue"])}</strong>'
                f'<span class="sev sev-{esc(f["severity"])}">{esc(f["severity"])}</span></div>'
                f'<p class="why">{d.detail_text(f["detail"], 260)}</p></li>'
                for f in flags
            )
            + "</ul>",
            heading="Open data-quality flags",
            meta=f"{len(flags)} open",
            note="A flagged bar is repaired in the stored series, not deleted from "
                 "history: the flag is the record that it was repaired and why.",
        )

    body = f"""
{d.page_head(
    symbol,
    qualifier=esc(s["name"] or ""),
    strip=d.state_strip([("bars", d.count(s["bars"])), ("span",
        d.years(s["first_day"], s["last_day"]))]),
    actions=f'<a class="btn" href="/api/securities/{esc(symbol)}/classification">'
            f'{icon("code")}<span>Evidence as JSON</span></a>',
)}
{band}
{d.section(ev_table, heading="Adjustment classification", note=ev_note)}
{history}
{flag_block}
"""
    return d.page(
        body,
        title=f"{symbol} / {d.APP_NAME}",
        # Phase 9: one security is what Discovery is for. The Data spine reaches
        # this screen too, and the breadcrumb names Discovery because that is the
        # destination the rail is marking — a trail that contradicts the rail is
        # worse than a shorter one.
        section="discovery",
        crumb=d.crumbs([("Discovery", "/discovery")], symbol),
        health=d.health_chip(True),
    )


@app.get("/architecture", response_class=HTMLResponse)
def architecture_doc() -> FileResponse:
    path = DOCS_DIR / "architecture.html"
    if not path.is_file():
        raise HTTPException(404, "docs/architecture.html not found")
    return FileResponse(path)


@app.get("/uw-api-findings.md")
def findings_doc() -> FileResponse:
    """Served so the architecture document's relative link resolves."""
    path = DOCS_DIR / "uw-api-findings.md"
    if not path.is_file():
        raise HTTPException(404, "docs/uw-api-findings.md not found")
    return FileResponse(path, media_type="text/plain; charset=utf-8")
