"""The fund drill-down: what an ETF a model holds actually contains.

Presentation only. Every figure is quoted from `pipeline.funds.fund_detail`,
which computes nothing `enrichment/etf.py` has not already defined -- there is
no second exposure taxonomy on this screen and no second weight convention.

**A destination, not a modal.** Phase 9's rule is that depth is revealed by
entering an object rather than by listing it, and this screen is that rule
applied one level down: a fund inside a model. It is also the only shape that
survives this codebase's other standing rule -- pages must work with JavaScript
off -- because the classification chip in the holdings table is an ordinary
link, and a link works with scripting disabled, with a middle click, and in a
new tab. A drawer built on `fetch` would do none of those and would have needed
a no-JS fallback that is this page anyway.

**The three absences it has to be able to state.** A fund Bloomberg has not been
asked about yet, a fund whose composition is older than today, and weight the
fund itself does not classify. Each gets a sentence rather than an omission: a
reader who finds nothing cannot tell whether they missed it, the product lacks
it, or this fund has none.
"""

from __future__ import annotations

from datetime import date
from typing import Any
from uuid import UUID

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse

from ramos.api import design as d
from ramos.db.engine import session
from ramos.enrichment.etf import Exposure
from ramos.pipeline.funds import fund_detail

router = APIRouter()

#: The exposure buckets, in the order a reader should meet them. `Unclassified`
#: is last and is always drawn when it is non-zero -- §17's rule, and the one a
#: tidy table quietly breaks.
_BUCKET_ORDER = {bucket.value: i for i, bucket in enumerate(Exposure)}


def href(model_id: Any, ticker: str) -> str:
    return f"/models/{model_id}/funds/{ticker.upper()}"


def classification_cell(
    ticker: str, *, role: str | None, sector: str | None, model_id: Any = None
) -> str:
    """The PM-facing classification column, for one holding.

    Three states and they are different claims:

    - a product label the firm has set, which is a LINK into the fund;
    - a vendor sector, rendered exactly as `sector_cell` always has;
    - neither, which is `sector_cell`'s own marked gap.

    The role is shown INSTEAD OF the sector for a fund, and never merged with
    it. 'High Growth' is not a sector and a column that sometimes holds one and
    sometimes the other -- under one heading, feeding one `SUMPRODUCT`-shaped
    mental model -- is how a marketing decision comes to be aggregated as an
    industry.
    """
    if role and model_id is not None:
        return (
            f'<a class="tag role" href="{d.esc(href(model_id, ticker))}">'
            f"{d.esc(role)}</a>"
        )
    if role:
        return f'<span class="tag role">{d.esc(role)}</span>'
    return d.sector_cell(sector)


@router.get("/models/{model_id}/funds/{ticker}", response_class=HTMLResponse)
def fund_screen(model_id: UUID, ticker: str, as_of: date | None = None) -> str:
    """One fund a model holds.

    The authorization is the model, resolved through the ordinary tenant-scoped
    connection, and `fund_detail` refuses a ticker the model does not hold --
    so a forged ticker 404s exactly as a forged model id already did. See
    `pipeline.funds` for why the ticker is not the anchor.
    """
    from ramos.api import models as models_api

    return models_api.in_workspace(
        model_id, "holdings", lambda: _render(model_id, ticker, as_of)
    )


def _render(model_id: UUID, ticker: str, as_of: date | None) -> str:
    # `session()` with no argument takes the tenant from the ContextVar the
    # security middleware installed for this request -- the same call every
    # other screen makes. Passing one explicitly would bypass that and is how
    # `read_master_for_export` came to skip its import on every non-request
    # caller.
    try:
        with session() as conn:
            detail = fund_detail(conn, str(model_id), ticker, as_of=as_of)
    except Exception as exc:  # noqa: BLE001 - one screen, a readable page
        return d.database_down(str(exc), title="Fund", section_key="models")

    if detail is None:
        # One answer for "not yours", "no such model" and "that model does not
        # hold that fund". Distinguishing them would make the screen an oracle
        # for which funds exist in other workspaces.
        raise HTTPException(404, "Not found.")

    title = detail["name"] or detail["ticker"]
    body = (
        d.page_head(
            title,
            qualifier=detail["ticker"],
            sub=_subtitle(detail),
            strip=_strip(detail),
        )
        + _what_it_is(detail)
        + _composition(detail)
        + _exposure(detail)
        + _fee(detail)
        + _provenance(detail)
    )
    return d.page(body, title=f"{title} - Ramos", section="models")


def _subtitle(detail: dict[str, Any]) -> str:
    role = detail.get("portfolio_role")
    if role:
        return (
            f'<span class="tag role">{d.esc(role)}</span> '
            "&mdash; this firm's own classification for the fund, not a "
            "market sector."
        )
    return "No product classification has been set for this fund."


def _strip(detail: dict[str, Any]) -> str:
    pairs = [("Type", d.humanize(detail["asset_type"] or "unknown"))]
    if detail["holdings_as_of"]:
        pairs.append(("Holdings as of", d.day(detail["holdings_as_of"])))
    if detail["expense_ratio"] is not None:
        pairs.append(("Expense ratio", d.pct(detail["expense_ratio"], 2)))
    return d.state_strip(pairs)


def _what_it_is(detail: dict[str, Any]) -> str:
    profile = detail["profile"]
    if not profile:
        return d.section(
            d.empty(
                "No fund record yet",
                "Bloomberg has not been asked about this fund, or the refreshed "
                "workbook has not been imported. It is included in the master "
                "workbook; the next Refresh All and Import will fill this in.",
            ),
            heading="What this fund is",
        )
    labels = {
        "fund_type": "Fund type",
        "asset_class_focus": "Asset class focus",
        "strategy": "Strategy",
        "inception_date": "Inception",
        "currency": "Currency",
        "exchange": "Exchange",
        "total_assets": "Total assets",
        "id_bb_unique": "Bloomberg unique ID",
    }
    rows = ""
    for key, label in labels.items():
        value = profile.get(key)
        if value is None:
            continue
        if key == "inception_date":
            shown = d.day(value)
        elif key == "total_assets":
            shown = d.money(value)
        else:
            shown = d.esc(value)
        rows += f"<tr><th>{d.esc(label)}</th><td>{shown}</td></tr>"
    return d.section(
        d.table("", rows, kv=True, caption="Fund reference data"),
        heading="What this fund is",
    )


def _composition(detail: dict[str, Any]) -> str:
    holdings = detail["top_holdings"]
    if not holdings:
        return d.section(
            d.empty("No composition stored", d.esc(detail["note"] or "")),
            heading="Top holdings",
        )

    head = (
        "<tr><th>Holding</th><th>Identifier</th><th>Exposure</th>"
        "<th>Maturity</th><th class='num'>Weight</th></tr>"
    )
    rows = ""
    for holding in holdings:
        identifier = holding["ticker"] or holding["id_bb"] or holding["key"]
        maturity = (
            d.day(holding["maturity"]) if holding["maturity"] else d.absent(
                "Not a dated instrument.", word=""
            )
        )
        rows += (
            f"<tr><td>{d.esc(holding['name'] or holding['key'])}</td>"
            f"<td class='mono'>{d.esc(identifier)}</td>"
            f"<td>{d.esc(holding['exposure'])}</td>"
            f"<td>{maturity}</td>"
            f"<td class='num'>{d.pct(holding['weight'], 2)}</td></tr>"
        )

    total = detail["holdings_count"]
    shown = len(holdings)
    meta = (
        f"{d.count(shown)} of {d.count(total)} constituents, "
        f"ranked over the complete snapshot"
    )
    note = ""
    problems = detail.get("weight_problems") or []
    if problems:
        # Reported, never repaired. Renormalising to 100% would assert that
        # whatever is missing resembles what is present.
        note = d.callout(
            "<p><strong>The published weights do not reconcile.</strong></p><p>"
            + "</p><p>".join(d.esc(p) for p in problems)
            + "</p><p>Ramos stores and shows them as published. Scaling them to "
            "100% would assert that whatever is missing resembles what is "
            "present.</p>",
            tone="warn",
        )
    return d.section(
        d.table(head, rows, caption="Top holdings by weight") + note,
        heading="Top holdings",
        meta=meta,
    )


def _exposure(detail: dict[str, Any]) -> str:
    exposures = detail["exposures"]
    if not exposures:
        return ""
    ordered = sorted(exposures, key=lambda e: _BUCKET_ORDER.get(e["bucket"], 99))
    rows = d.bars(
        [(e["bucket"], e["weight"], d.pct(e["weight"], 2)) for e in ordered]
    )
    note = ""
    unclassified = detail["unclassified_weight"]
    if unclassified:
        note = d.callout(
            f"<p><strong>{d.pct(unclassified, 2)} of this fund is "
            "unclassified.</strong> Those constituents' asset class and "
            "instrument type were not supplied. The weight is shown rather "
            "than dropped: a table that omitted it would add up to whatever "
            "happened to be classifiable, under a heading that reads as the "
            "whole fund.</p>"
        )
    return d.section(
        rows + note,
        heading="Exposure",
        meta="By asset class first, then instrument type. A Treasury bill has "
        "no equity sector, so this is not a sector breakdown.",
    )


def _fee(detail: dict[str, Any]) -> str:
    if detail["expense_ratio"] is None:
        return d.section(
            d.empty(
                "No expense ratio",
                "Neither the market-data vendor nor the Bloomberg master holds "
                "a published expense ratio for this fund.",
            ),
            heading="Expense ratio",
        )
    source = detail["expense_ratio_source"] or "unusual_whales"
    field = detail["expense_ratio_field"]
    provenance = f"Source: {d.humanize(source)}"
    if field:
        provenance += f", field <code>{d.esc(field)}</code>"
    if detail["expense_ratio_imported_at"]:
        provenance += f", imported {d.when(detail['expense_ratio_imported_at'])}"
    return d.section(
        d.figures([d.figure("Published expense ratio", d.pct(detail["expense_ratio"], 3))])
        # NOT labelled gross or net. Bloomberg does not publish a confirmed
        # separate gross and net ratio through the tested fields, and choosing
        # one of the two words would be an assertion nobody verified.
        + f'<p class="meta">{provenance}. Published as the fund states it; '
        "Ramos does not label it gross or net, because the source does not.</p>",
        heading="Expense ratio",
    )


def _provenance(detail: dict[str, Any]) -> str:
    rows = ""
    if detail["holdings_source"]:
        rows += (
            f"<tr><th>Composition source</th><td>"
            f"{d.humanize(detail['holdings_source'])}</td></tr>"
            f"<tr><th>Report date</th><td>{d.day(detail['holdings_as_of'])}</td></tr>"
            f"<tr><th>Imported</th>"
            f"<td>{d.when(detail['holdings_imported_at'])}</td></tr>"
        )
    if detail["profile_source"]:
        rows += (
            f"<tr><th>Fund record source</th><td>"
            f"{d.humanize(detail['profile_source'])}</td></tr>"
        )
    available = detail["available_as_of"]
    if len(available) > 1:
        links = ", ".join(
            f'<a href="?as_of={s["as_of"]}">{d.day(s["as_of"])}</a>'
            for s in available
        )
        rows += f"<tr><th>Other report dates</th><td>{links}</td></tr>"
    if not rows:
        return ""
    return d.section(
        d.table("", rows, kv=True, caption="Where this came from"),
        heading="Provenance",
        meta="A composition is dated by the fund's own report date, never by "
        "the moment Ramos read it.",
    )
