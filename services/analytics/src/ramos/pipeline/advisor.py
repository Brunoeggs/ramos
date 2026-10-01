"""One model, as the advisor's read-only sheet needs it.

Orchestration only. Every figure comes from `pipeline.export.read` -- the same
`Reading` the client Excel workbook is built from -- and the arithmetic lives
in `ramos/advisor/modelsheet.py`, which is pure. There is no second data path
for the advisor, which is the whole point: the web sheet and the spreadsheet
the advisor downloads from the same screen quote one reading.

---------------------------------------------------------------------------
THIS FUNCTION MUST NOT CALL A VENDOR, AND IT DOES NOT
---------------------------------------------------------------------------

`export.read` is the read half of the export and nothing else: it builds the
cockpit bundle, resolves version weights and resolves the stored enrichment.
The two side-effecting steps of a download -- `read_master_for_export`, which
opens the saved Bloomberg `.xlsx`, and `refresh_for_export`, which calls the
price vendor -- live one layer up in the route handler and are NOT reached
from here.

That matters because this runs on a GET. A GET that spends the deployment's
single shared vendor credential is triggerable by any page anywhere through a
link prefetch, and the middleware does not ask for a CSRF token on a method it
treats as safe. Both Excel downloads are POSTs for exactly that reason; this
screen renders from what is already stored, and the Refresh control beside it
is the POST.

---------------------------------------------------------------------------
THE NINETEEN-ROW CAP IS NOT INHERITED
---------------------------------------------------------------------------

The client workbook refuses a twentieth holding, because the template reserves
rows 13-31 and inserting rows would move neither the conditional format, the
merged disclosure, the drawing anchor nor the `SUMPRODUCT` ranges. That
refusal is raised in `export.render`/`cells.build_edits`, not in
`export.read`, so a web table built from `read` has no such limit and must not
acquire one. An HTML table has no reserved range.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from ramos.advisor import modelsheet
from ramos.db import portfolios as portfolio_store
from ramos.enrichment import etf
from ramos.pipeline import export as export_pipeline
from ramos.pipeline import funds as funds_pipeline
from ramos.pipeline import modelrisk as modelrisk_pipeline
from ramos.pipeline import refresh as refresh_pipeline

#: Re-exported so the route may catch the refusal without importing the export
#: pipeline for one name. It is the same class: a second exception type wearing
#: the same meaning is how one of them stops being caught.
ExportUnavailable = export_pipeline.ExportUnavailable

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Provenance:
    """Where this sheet's two families of figure came from, and when.

    **TWO CLAIMS, NEVER ONE.** Ramos's own columns -- price, allocation,
    market value, total shares, annual yield, projected income -- come from
    the vendor price feed and move when somebody refreshes. The Bloomberg
    columns -- GICS industry, target price, both total returns, Sharpe, pay
    date, dividend per share, frequency -- come from the master workbook and
    move only when the owner refreshes it on a Bloomberg machine and imports
    it. Collapsing them into one "last updated" would let a refreshed price
    vouch for a reference figure that is six weeks old.
    """

    #: The date the vendor-sourced figures reach. A DATE, never the click:
    #: the provider publishes daily bars, and a time beside it would invent a
    #: precision the feed does not have.
    market_as_of: date | None = None
    #: `current` | `stale` | `degraded` | `unknown`, from the refresh's own
    #: `Freshness.state()`.
    market_state: str = "unknown"
    #: When this model's market data was last refreshed, successfully or not.
    refreshed_at: datetime | None = None
    refresh_status: str = ""
    refresh_failed: bool = False

    #: `snapshot` or `legacy_live_store` -- which enrichment read path served
    #: the Bloomberg columns. Named rather than inferred from a missing id.
    enrichment_source: str = ""
    #: When the active enrichment snapshot was activated. The best available
    #: answer to "when was the Bloomberg master last imported".
    enrichment_at: datetime | None = None
    #: Set when the workspace has crossed the migration boundary and there is
    #: nevertheless no usable snapshot. Reported; never silently backfilled.
    enrichment_problem: str = ""
    #: Held securities the active snapshot carries no value for.
    uncovered: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Sheet:
    """Everything the advisor's model page draws, read once."""

    model_id: str
    model_name: str
    rows: tuple[modelsheet.Row, ...]
    summary: modelsheet.Summary
    prior_year: int | None
    provenance: Provenance
    #: The two values this rendering was computed with. Carried so the screen
    #: can populate its own inputs with what it actually used, rather than
    #: with what it was asked for.
    scenario: modelsheet.Scenario | None = None
    #: The client-facing Risk Score Range, as a `modelrisk.ModelAssignment`
    #: from `pipeline.modelrisk.displayed_for_portfolio` -- the two integers a
    #: portfolio manager assigned to this model and stored on `portfolio`.
    #:
    #: READ ONLY HERE. An advisor sees it and has no way to set it: the write
    #: lives on the builder, behind `PORTFOLIO_WRITE`, which `_VIEWER` does not
    #: carry -- so the refusal is the middleware's and holds whether or not
    #: this page draws a control.
    #:
    #: NOT the measured figure (`modelrisk.score`), and NOT the per-holding
    #: Beta, Standard Deviation, R-Squared or Sharpe Ratio in the sheet's own
    #: Risk band -- those are Bloomberg readings of securities. Nothing on this
    #: page depends on risk analytics being available.
    score: Any = None
    version_no: int | None = None
    #: Refusals and disclosures the reading itself produced, shown verbatim.
    warnings: tuple[str, ...] = field(default_factory=tuple)


def active_models(conn: Any) -> list[dict[str, Any]]:
    """The active, non-archived models of this workspace.

    **SERVER-SIDE, and the filter is the query's own `WHERE`.** A draft or an
    archived model is not rendered and is not in the payload -- there is no
    client-side hiding to defeat, and a reader who opens the page source finds
    nothing about a model they were not shown.

    The tenant filter is the row-level policy on `portfolio`, which is on this
    query whether or not this function remembers it. Workspace-scoped rather
    than user-scoped, deliberately and unchanged: every member of a workspace
    is meant to see its models, and filtering by the signed-in user would hide
    a colleague's book from somebody entitled to it.

    Not hard-coded to five, and nothing here counts. A sixth model that is
    active appears the moment it is.
    """
    return portfolio_store.list_portfolios(
        conn,
        include_archived=False,
        status=portfolio_store.PortfolioStatus.ACTIVE.value,
    )


def opened_model(conn: Any, model_id: Any) -> dict[str, Any] | None:
    """The one active model this id names, or `None`.

    **THE LIST AND THE DETAIL ARE ONE QUERY.** An advisor may open exactly
    what the landing page offered, because the offer and the permission to
    open are derived from the same `active_models` call rather than from two
    filters somebody must keep in step. A draft, an archived model, a model in
    another workspace and an id that names nothing all return `None`, and the
    route answers one 404 for all four -- "not yours", "does not exist" and
    "not active" are one answer, or the application is an oracle.

    This is the server-side refusal that makes typing a draft's URL useless.
    It is not a hidden button.
    """
    key = str(model_id)
    return next((m for m in active_models(conn) if str(m["id"]) == key), None)


def _funds_and_links(conn: Any, model_id: str, tickers: list[str]) -> tuple[
    frozenset[str], frozenset[str], dict[str, str]
]:
    """Which tickers are confirmed funds, and which the drill-down resolves.

    Two reads, two questions, and they are kept apart for the reason RC11
    recorded: being a fund is a fact about the security, being reachable is a
    fact about this model's current version, and a link needs both. Either
    read failing costs the LINKS and never the table -- a plain ticker is a
    correct ticker.
    """
    funds: frozenset[str] = frozenset()
    linkable: frozenset[str] = frozenset()
    # The raw `asset_type`, carried so the shared `classification_cell` can be
    # called with the value it expects. `funds` stays the gate; both come from
    # this one read, so they cannot disagree about what a security is.
    types: dict[str, str] = {}
    try:
        facts = portfolio_store.security_facts(conn, tickers)
        funds = frozenset(
            t for t, f in facts.items() if etf.is_confirmed_fund(f.asset_type)
        )
        types = {t: f.asset_type for t, f in facts.items() if f.asset_type}
    except Exception:  # noqa: BLE001 - one column, never the table
        log.exception("advisor: could not type the securities of %s", model_id)
    # THE SAME UNION THE MANAGER'S TABLES USE, and the reason this is a union
    # rather than the `is_confirmed_fund` test it replaced: the firm's own
    # funds are `asset_type='other'`, so the vendor test alone answered no for
    # exactly the securities an advisor most needs to open.
    # `fund_identities_for` supplies the other half from a stored composition,
    # which is evidence rather than a name.
    #
    # ITS OWN TRY, NOT THE ONE ABOVE, and the separation is the whole of a
    # review finding. While one expression carried both halves of the union, a
    # failure resolving compositions discarded the VENDOR-typed set with it --
    # so a fault about EGGY cost the advisor the SPY and CLIP links too. Two
    # failure domains, because they answer two questions and either answer is
    # worth having without the other.
    try:
        funds |= funds_pipeline.fund_identities_for(conn, tickers)
    except Exception:  # noqa: BLE001 - the drill-down, never the table
        log.exception("advisor: could not resolve compositions for %s", model_id)
    try:
        # THE SAME JOIN `pipeline.funds._holds` authorizes with, so the offer
        # and the refusal are derived from one definition of held and cannot
        # disagree. Fail-closed: no set, no links.
        linkable = frozenset(portfolio_store.current_position_tickers(conn, model_id))
    except Exception:  # noqa: BLE001
        log.exception("advisor: could not resolve linkable tickers for %s", model_id)
    return funds, linkable, types


def _provenance(conn: Any, model_id: str, reading: Any) -> Provenance:
    """The two freshness claims, each from the reader that can support it."""
    market_as_of = getattr(reading.workbook, "as_of", None)
    state = str(getattr(reading.workbook, "data_state", "unknown") or "unknown")
    refreshed_at = None
    status = ""
    failed = False
    try:
        fresh = refresh_pipeline.freshness(conn, model_id)
        refreshed_at = fresh.last_at
        status = fresh.last_status or ""
        failed = bool(fresh.last_failed)
    except Exception:  # noqa: BLE001
        # A freshness read that failed must not 500 the page it decorates.
        # `unknown` is then the truth: this request does not know how current
        # the data is, which is a different statement from "it is current".
        log.exception("advisor: freshness unavailable for %s", model_id)

    told = reading.enrichment
    if told is None:
        return Provenance(
            market_as_of=market_as_of,
            market_state=state,
            refreshed_at=refreshed_at,
            refresh_status=status,
            refresh_failed=failed,
        )
    return Provenance(
        market_as_of=market_as_of,
        market_state=state,
        refreshed_at=refreshed_at,
        refresh_status=status,
        refresh_failed=failed,
        enrichment_source=told.source or "",
        enrichment_at=told.activated_at,
        enrichment_problem=told.problem or "",
        uncovered=tuple(told.uncovered),
    )


def model_sheet(
    conn: Any,
    model_id: str,
    *,
    investment: float | None = None,
    fee: float | None = None,
) -> Sheet:
    """One model's twenty-one columns, its summary and its provenance.

    Raises `ExportUnavailable` for the refusals `export.read` already makes --
    no such model, a version that cannot be found, a book that prices out
    non-positive, a share-quantity book with an unpriced holding, a model with
    no holdings. Those are the advisor's to read rather than a server fault,
    and the route renders each as a callout on a page that still has the
    application around it.

    Nothing BELOW that raises. A missing Bloomberg value, an untypable
    security, a failed freshness read: each costs its own cell or its own
    line, never the table.
    """
    key = str(model_id)
    reading = export_pipeline.read(conn, key)
    workbook = reading.workbook

    tickers = [
        str(h.ticker).upper() for h in workbook.holdings if getattr(h, "ticker", None)
    ]
    funds, linkable, types = _funds_and_links(conn, key, tickers)
    # ONE resolution of the two inputs, against the real workbook, reused by
    # the rows and the summary. Resolving twice would let a rejected amount
    # reach one and not the other; resolving in the route would default the
    # amount before this book's own NAV is known.
    plan = modelsheet.Scenario.of(workbook, investment=investment, fee=fee)
    rows = modelsheet.rows_for(
        workbook,
        funds=funds,
        linkable=linkable,
        asset_types=types,
        scenario=plan,
    )

    score = None
    try:
        # THE CLIENT-FACING SCORE, and the only one. One query, no risk
        # engine, nothing that can fail for want of a benchmark or a
        # covariance matrix -- which is why the table does not depend on risk
        # analytics being available.
        score = modelrisk_pipeline.displayed_for_portfolio(conn, key)
    except Exception:  # noqa: BLE001 - a header figure, never the page
        log.exception("advisor: the risk score could not be read for %s", key)

    return Sheet(
        model_id=key,
        model_name=workbook.model_name,
        rows=rows,
        summary=modelsheet.summary_for(workbook, rows, plan),
        scenario=plan,
        prior_year=workbook.prior_year,
        provenance=_provenance(conn, key, reading),
        score=score,
        version_no=workbook.version_no,
        warnings=tuple(workbook.warnings),
    )
