"""The Reports screen: compose a snapshot, generate a document, read it back.

Three routes and one renderer.

`/reports` is the workbench: pick a portfolio, a version and a report type; the
library of what has already been generated sits beside it. `/reports/{id}` renders
one stored report inside the shell. `/reports/{id}/print` renders the same model
with no shell at all — see `design.page(chrome=False)` for why removing the
navigation beats hiding it for a document that leaves the building.

**Nothing in this module computes anything.** `ReportModel` arrives with every
value already a formatted string, composed by `ramos.deliverables.report` from a
stored snapshot. This file turns that model into HTML and does not know what a
CAGR is. That separation is the reason a report is reproducible: the composer is
pure and testable without a browser, and the renderer cannot introduce a number
the composer did not put in the model.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ramos.api import design as d
from ramos.api import workspace
from ramos.api.design import esc
from ramos.db import deliverables as store
from ramos.db import portfolios as portfolio_store
from ramos.db.engine import DatabaseNotConfigured, session
from ramos.deliverables.types import (
    ReportBlock,
    ReportKind,
    ReportModel,
    ReportRetention,
    ReportSection,
    SectionStatus,
    SnapshotScope,
)
from ramos.pipeline import deliverables as pipeline

router = APIRouter()

#: The rail row this screen marks. Reports is the record area of the product:
#: the deliverables and the log of what produced them. Both screens in it mark
#: the one row.
SECTION = "reports"

#: Which snapshot scope each report type needs. Reading it from `ReportKind`
#: rather than from a second table here means a new report kind cannot acquire a
#: scope that its layout does not match.
_SCOPES = {kind: kind.scope for kind in ReportKind}


# ============================================================ the workbench


@router.get("/reports", response_class=HTMLResponse)
def reports_screen(
    portfolio: str = "", kind: str = "", error: str = ""
) -> str:
    try:
        with session() as conn:
            user_id = portfolio_store.current_user_id(conn)
            portfolios = portfolio_store.list_portfolios(conn)
            library = store.list_reports(conn, limit=40)
            snapshots = store.list_snapshots(conn, limit=20)
    except DatabaseNotConfigured as exc:
        return d.database_down(str(exc), title="Reports", section_key=SECTION)

    chosen = portfolio or (str(portfolios[0]["id"]) if portfolios else "")
    body = d.page_head(
        "Reports",
        sub=(
            "A report is a rendering of one immutable snapshot. Opening a report "
            "later never recomputes anything, so its numbers cannot move after it "
            "is generated."
        ),
        strip=d.state_strip(
            [
                ("reports", d.count(len(library))),
                ("snapshots", d.count(len(snapshots))),
            ]
        ),
    )

    if not portfolios:
        return d.page(
            body
            + d.empty(
                "No portfolios yet",
                "<p>A report describes a portfolio version, so there has to be one "
                "to describe.</p>",
                actions='<a class="btn primary" href="/models/new">New model</a>',
            ),
            title="Reports · Ramos",
            section=SECTION,
        )

    if error:
        body += d.callout(esc(error), tone="crit", icon_name="alert", alert=True)

    body += d.section(
        _compose_form(portfolios, chosen, kind),
        heading="Generate",
        note=(
            "Generating runs the engines once, stores the result as a snapshot, "
            "and composes the document from it. The snapshot is what the report "
            "refers to from then on."
        ),
    )
    body += d.section(_library(library), heading="Generated reports")
    body += d.section(_snapshot_table(snapshots), heading="Snapshots")

    return d.page(body, title="Reports · Ramos", section=SECTION)


def _compose_form(portfolios: list[dict], chosen: str, kind: str) -> str:
    options = "".join(
        f'<option value="{esc(str(p["id"]))}"'
        + (" selected" if str(p["id"]) == chosen else "")
        + f">{esc(p['name'])}</option>"
        for p in portfolios
    )
    kinds = "".join(
        f'<option value="{esc(k.value)}"' + (" selected" if k.value == kind else "")
        + f">{esc(k.label)}</option>"
        for k in ReportKind
        if k is not ReportKind.PROPOSAL
    )
    retentions = "".join(
        f'<option value="{esc(r.value)}">{esc(_RETENTION_LABEL[r])}</option>'
        for r in ReportRetention
    )
    return (
        '<form class="report-form" method="post" action="/reports/generate">'
        + (d.workspace_field() or (
            '<div class="field"><label for="rp">Portfolio</label>'
            f'<select id="rp" name="portfolio">{options}</select></div>'
        ))
        + '<div class="field"><label for="rv">Version</label>'
        '<input type="number" id="rv" name="version" min="1" step="1" '
        'placeholder="current" aria-describedby="rv-h">'
        '<span class="hint" id="rv-h">Blank uses the current version, and the '
        'snapshot records which one that was.</span></div>'
        '<div class="field"><label for="rk">Report</label>'
        f'<select id="rk" name="kind">{kinds}</select></div>'
        '<div class="field"><label for="rr">Later readings</label>'
        f'<select id="rr" name="retention">{retentions}</select></div>'
        '<div class="field actions">'
        '<button class="btn primary" type="submit">Generate</button></div>'
        "</form>"
    )


_RETENTION_LABEL = {
    ReportRetention.PRESERVED: "Keep this wording (audit)",
    ReportRetention.RECOMPOSED: "Use current wording",
}


def _library(rows: list[dict]) -> str:
    if not rows:
        return d.empty(
            "No reports yet",
            "<p>Generate one above. Each is pinned to the snapshot it was built "
            "from, so it keeps saying what it said.</p>",
        )
    head = (
        "<tr><th>Report</th><th>Portfolio</th><th class=\"num\">Version</th>"
        "<th>Generated</th><th>Template</th><th>Status</th><th>Snapshot</th>"
        "<th></th></tr>"
    )
    body = "".join(
        "<tr>"
        f'<td>{esc(_kind_label(r["kind"]))}</td>'
        f'<td>{esc(r["portfolio_name"] or "")}</td>'
        f'<td class="num">{d.count(r["portfolio_version_no"])}</td>'
        f'<td>{d.when(r["created_at"])}</td>'
        f'<td class="mono">{esc(r["template_version"])}</td>'
        f"<td>{_status_chip(r['status'])}</td>"
        f'<td class="mono">{esc((r["snapshot_config_hash"] or "")[:12])}</td>'
        f'<td class="num"><a class="btn sm" href="/reports/{esc(r["report_id"])}" '
        f'aria-label="Open the {esc(_kind_label(r["kind"]))} report for '
        f'{esc(r["portfolio_name"] or "this portfolio")}">Open</a> '
        f'<a class="btn sm" href="/reports/{esc(r["report_id"])}/print" '
        f'aria-label="Print view of the {esc(_kind_label(r["kind"]))} report for '
        f'{esc(r["portfolio_name"] or "this portfolio")}">Print</a></td>'
        "</tr>"
        for r in rows
    )
    return d.table(head, body, caption="Reports generated so far", sortable=True)


def _snapshot_table(rows: list[dict]) -> str:
    if not rows:
        return d.empty(
            "No snapshots yet",
            "<p>A snapshot is created whenever a report is generated or a "
            "monitoring rule is evaluated.</p>",
        )
    head = (
        '<tr><th>Scope</th><th>Portfolio</th><th class="num">Version</th>'
        '<th>As of</th><th>Taken</th><th>Status</th><th>Methodology</th>'
        "<th>Data</th></tr>"
    )
    body = "".join(
        "<tr>"
        f'<td>{esc(d.humanize(r["scope"]))}</td>'
        f'<td>{esc(r["portfolio_name"] or "")}</td>'
        f'<td class="num">{d.count(r["portfolio_version_no"])}</td>'
        f'<td class="mono">{d.day(r["as_of"])}</td>'
        f'<td>{d.when(r["created_at"])}</td>'
        f"<td>{_status_chip(r['status'])}</td>"
        f'<td class="mono">{esc((r["config_hash"] or "")[:12])}</td>'
        f'<td class="mono">{esc((r["data_fingerprint"] or "—")[:12])}</td>'
        "</tr>"
        for r in rows
    )
    return d.table(
        head,
        body,
        caption=(
            "Stored analytical snapshots, with the methodology and data "
            "fingerprints that identify them"
        ),
        sortable=True,
    )


def _kind_label(value: str) -> str:
    try:
        return ReportKind(value).label
    except ValueError:
        return d.humanize(value)


def _status_chip(status: str) -> str:
    tone = {
        "ready": "pos",
        "complete": "pos",
        "incomplete": "warn",
        "partial": "warn",
        "generation_error": "neg",
        "error": "neg",
    }.get(status, "quiet")
    return f'<span class="chip {tone}">{esc(d.humanize(status))}</span>'


# ============================================================ generation


@router.post("/reports/generate")
async def generate(request: Request) -> Any:
    """Create a snapshot and compose a report from it, then redirect to it.

    A POST followed by a redirect, the pattern every other write in this app
    uses: a reload must not resubmit, and the screen that follows should be the
    canonical GET. The form works with scripting off, which is the whole reason
    it is a form rather than a fetch.
    """
    form = await request.form()
    portfolio = str(form.get("portfolio") or "")
    kind = str(form.get("kind") or ReportKind.PORTFOLIO_ANALYSIS.value)
    version = str(form.get("version") or "")
    retention = str(form.get("retention") or ReportRetention.PRESERVED.value)

    # Phase 9: a refused generation goes back to the workbench the reader was
    # standing on. Sending them to the global library instead loses both the model
    # and everything they had typed into the form.
    def refuse(message: str) -> RedirectResponse:
        return RedirectResponse(
            workspace.after_post(portfolio, "/reports", "/reports", f"error={message}"),
            status_code=303,
        )

    try:
        report_kind = ReportKind(kind)
        keep = ReportRetention(retention)
    except ValueError:
        return refuse("Unknown+report+type")

    version_no: int | None = None
    if version.strip():
        try:
            version_no = int(version)
        except ValueError:
            return refuse("Version+must+be+a+whole+number")

    try:
        with session() as conn:
            snapshot = pipeline.create_snapshot(
                conn,
                portfolio,
                scope=_SCOPES[report_kind],
                version_no=version_no,
            )
            report_id, _ = pipeline.generate_report(
                conn,
                snapshot.snapshot_id or "",
                report_kind,
                retention=keep,
            )
    except pipeline.PortfolioNotFound:
        return refuse("That+portfolio+was+not+found")
    except DatabaseNotConfigured:
        return refuse("The+database+is+unreachable")
    return RedirectResponse(f"/reports/{report_id}", status_code=303)


# ============================================================ reading


@router.get("/reports/{report_id}", response_class=HTMLResponse)
def report_screen(report_id: str) -> str:
    try:
        with session() as conn:
            found = pipeline.read_report(conn, report_id)
    except DatabaseNotConfigured as exc:
        return d.database_down(str(exc), title="Report", section_key=SECTION)
    if found is None:
        raise HTTPException(status_code=404, detail="No such report")
    row, model = found

    body = d.crumbs([("Reports", "/reports")], model.title)
    body += _document(model, row, printable=False)
    return d.page(
        body,
        title=f"{model.title} · Ramos",
        section=SECTION,
        crumb=d.crumbs([("Reports", "/reports")], model.title),
    )


@router.get("/reports/{report_id}/print", response_class=HTMLResponse)
def report_print(report_id: str) -> str:
    """The same model with no application chrome at all.

    Not the screen with a print stylesheet hiding the rail. Hidden navigation is
    still in the accessibility tree, still in the tab order, and still there for
    anything reading the page without CSS — none of which is what a document
    handed to somebody should contain.
    """
    try:
        with session() as conn:
            found = pipeline.read_report(conn, report_id)
    except DatabaseNotConfigured as exc:
        return d.database_down(str(exc), title="Report", section_key=SECTION)
    if found is None:
        raise HTTPException(status_code=404, detail="No such report")
    row, model = found
    return d.page(
        _document(model, row, printable=True),
        title=model.title,
        chrome=False,
    )


# ============================================================ the renderer


def _num_class(index: int) -> str:
    """`class="num"` for every column but the first.

    A one-line helper rather than an inline conditional inside the f-string: a
    backslash in an f-string expression is PEP 701 syntax, meaning Python 3.12,
    and a SyntaxError on the 3.11 floor this project declares in pyproject.toml.
    """
    return ' class="num"' if index else ""


def _document(model: ReportModel, row: dict[str, Any], *, printable: bool) -> str:
    src = model.source
    head = (
        '<header class="doc-head">'
        f"<h1>{esc(model.title)}</h1>"
        '<div class="doc-meta">'
        f"<span><b>{esc(src.portfolio_name)}</b>"
        + (f" v{d.count(src.portfolio_version_no)}" if src.portfolio_version_no else "")
        + "</span>"
        f"<span>As of {d.day(model.as_of)}</span>"
        f"<span>Generated {d.when(model.created_at)}</span>"
        "</div>"
        "</header>"
    )

    actions = ""
    if not printable:
        actions = (
            '<div class="doc-actions">'
            f'<a class="btn" href="/reports/{esc(model.report_id or "")}/print">'
            "Print view</a>"
            '<a class="btn" href="/reports">All reports</a>'
            "</div>"
        )

    banner = ""
    if model.incomplete_sections:
        names = ", ".join(s.heading for s in model.incomplete_sections)
        banner = d.callout(
            f"<b>This report is incomplete.</b> {esc(names)} could not be filled. "
            "The sections appear below with the reason in place of the figures, "
            "rather than being dropped.",
            tone="warn",
            icon_name="alert",
        )

    provenance = d.table(
        "",
        "".join(
            f"<tr><th>{esc(k)}</th><td>{v}</td></tr>"
            for k, v in (
                ("Report", esc(model.kind.label)),
                ("Template", f'<span class="mono">{esc(model.template_version)}</span>'),
                (
                    "Later readings",
                    esc(_RETENTION_LABEL.get(ReportRetention(row["retention"]), "")),
                ),
                (
                    "Snapshot",
                    f'<span class="mono">{esc(model.snapshot_id or "—")}</span>',
                ),
                (
                    "Methodology",
                    f'<span class="mono">{esc(model.snapshot_config_hash)}</span>',
                ),
                (
                    "Data",
                    f'<span class="mono">'
                    f'{esc(model.snapshot_data_fingerprint or "—")}</span>',
                ),
            )
        ),
        kv=True,
        caption="How this report can be traced back to its analysis",
    )

    sections = "".join(_section(s) for s in model.sections)
    disclosures = (
        '<section class="doc-section disclosures"><h2>Disclosures</h2><ul>'
        + "".join(f"<li>{esc(t)}</li>" for t in model.disclosures)
        + "</ul></section>"
    )

    return (
        f'<article class="doc{" printable" if printable else ""}">'
        + head
        + actions
        + banner
        + sections
        + '<section class="doc-section"><h2>Provenance</h2>'
        + provenance
        + "</section>"
        + disclosures
        + "</article>"
    )


def _section(section: ReportSection) -> str:
    if section.status is not SectionStatus.READY:
        return (
            '<section class="doc-section">'
            f"<h2>{esc(section.heading)}</h2>"
            + d.callout(
                f"<b>Not included.</b> {esc(section.reason)}",
                tone="warn",
                icon_name="info",
            )
            + "</section>"
        )

    blocks = "".join(_block(b, section.heading) for b in section.blocks)
    findings = ""
    if section.findings:
        findings = (
            '<ul class="doc-findings">'
            + "".join(f"<li>{esc(t)}</li>" for t in section.findings)
            + "</ul>"
        )
    return (
        '<section class="doc-section">'
        f"<h2>{esc(section.heading)}</h2>{blocks}{findings}</section>"
    )


def _block(block: ReportBlock, section_heading: str) -> str:
    heading = f"<h3>{esc(block.heading)}</h3>" if block.heading else ""
    note = f'<p class="note">{esc(block.note)}</p>' if block.note else ""

    if block.kind == "note":
        return f'{heading}<p class="doc-note">{esc(block.text)}</p>{note}'

    if block.kind == "list":
        items = "".join(f"<li>{esc(r.value)}</li>" for r in block.rows)
        return f'{heading}<ul class="doc-list">{items}</ul>{note}'

    if block.kind == "table":
        head = "<tr>" + "".join(
            f"<th{_num_class(i)}>{esc(c)}</th>"
            for i, c in enumerate(block.columns)
        ) + "</tr>"
        rows = "".join(
            "<tr>"
            + "".join(
                f"<td{_num_class(i)}>{esc(cell)}</td>"
                for i, cell in enumerate(row)
            )
            + "</tr>"
            for row in block.cells
        )
        return heading + d.table(
            head,
            rows,
            caption=f"{block.heading or section_heading}",
        ) + note

    rows = "".join(
        "<tr>"
        f"<th>{esc(r.label)}</th>"
        f'<td class="num{f" u-{r.tone}" if r.tone in ("pos", "neg") else ""}">'
        f"{esc(r.value)}</td>"
        f'<td class="note">{esc(r.note)}</td>'
        "</tr>"
        for r in block.rows
    )
    return heading + d.table(
        "", rows, kv=True, caption=f"{block.heading or section_heading}"
    ) + note
