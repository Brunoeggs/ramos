"""The master-enrichment admin screen: what is covered, what is waiting, and two buttons.

One screen, behind `TENANT_MANAGE`. It exists because the enrichment workflow has
a manual step in the middle of it — a person opens a workbook, presses Refresh
All, and saves — and a workflow with a manual step needs a surface that says what
the machine is waiting for. Without one, the operator's only way to find out
whether Ramos has seen their refresh is to look at a client workbook and see
whether a column is still `#N/A`.

**The advisor never sees this.** Not because it is unlinked, but because the route
inventory gates all three paths on `TENANT_MANAGE` and the middleware refuses the
path to anybody else. The account menu also hides the link, and that hiding is a
courtesy rather than a control — the same rule §31 of the platform work
established for every other admin screen.

What the screen has to make legible, in order of how easy it is to get wrong:

1. **Which securities are waiting for a Bloomberg refresh.** A security added to
   a model an hour ago is in the workbook and has no values yet. That is the
   operator's entire job, so it is the first thing on the page and it names the
   tickers rather than counting them.
2. **Which values are stale or failed.** Per field, because the fields have
   different refresh cadences and a target price going stale is ordinary while a
   GICS industry going stale is not.
3. **Which securities are retained but inactive.** Otherwise "74 active, 21
   retained" reads as 95 things needing attention when 21 of them need none.
4. **Where each field actually comes from.** All twelve quote Bloomberg now --
   the four reference facts Ramos cannot know, and the eight legacy statistical
   columns the dashboard also computes independently. Only the dividend
   frequency has a Ramos-derived path, and it is labelled where it is used. An
   operator refreshing this workbook deserves to know that the client file's
   beta is not the beta on their own Risk screen, and why both are right.
"""

from __future__ import annotations

import os

import logging
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ramos.api import design as d
from ramos.api.design import esc, icon
from ramos.api.security import csrf_for, request_id_of, require_principal
from ramos.db import enrichment as store
from ramos.db.engine import DatabaseNotConfigured, session
from ramos.deliverables.format import long_day, stamp
from ramos.enrichment.types import Field, Status
from ramos.enrichment import workbook
from ramos.enrichment.workbook import WorkbookLocked, WorkbookUnreadable
from ramos.pipeline import enrichment as pipeline

log = logging.getLogger(__name__)
router = APIRouter(tags=["admin"])

PATH = "/admin/enrichment"
SECTION = "settings"


def _back(message: str, *, ok: bool = True) -> RedirectResponse:
    key = "done" if ok else "error"
    return RedirectResponse(f"{PATH}?{key}={quote(message)}", status_code=303)


def _csrf(request: Request) -> str:
    return f'<input type="hidden" name="csrf_token" value="{esc(csrf_for(request))}">'


# --------------------------------------------------------------------- screen


@router.get(PATH, response_class=HTMLResponse)
def enrichment_screen(request: Request, error: str = "", done: str = "") -> Response:
    who = require_principal(request)
    try:
        with session() as conn:
            universe = store.universe_state(conn)
            # Filtered to this workspace. `security_enrichment` is deliberately
            # untenanted, so the unfiltered read counts every tenant's values --
            # which the state strip presented as this workspace's own.
            _all = store.all_values(conn)
            _mine = {r["ticker"] for r in universe}
            values = [r for r in _all if r["ticker"] in _mine]
            runs = store.recent_syncs(conn, limit=8)
            last_import = store.last_sync(conn, "import")
            last_sync = store.last_sync(conn, "sync")
            state = pipeline.import_state(conn, values=values)
            disputes = _disputes(conn, universe)
    except DatabaseNotConfigured as exc:
        return d.database_down(str(exc), title="Enrichment", section_key=SECTION)

    path = pipeline.workbook_path(who.tenant_id)
    active = [r for r in universe if r["is_active"]]
    retained = [r for r in universe if not r["is_active"]]
    waiting = [r for r in active if not r["in_workbook"]]

    body = d.page_head(
        "Master enrichment",
        sub=(
            "Twelve columns of the client workbook quote this Bloomberg master. "
            "Four are reference facts Ramos has no way to know; eight are the "
            "legacy statistical columns — return, beta, Sharpe, volatility, "
            "R-squared — which the dashboard also computes independently "
            "from Unusual Whales and may legitimately differ on. Refreshing this "
            "workbook is what fills the client file; it changes nothing on any "
            "screen. Advisors consume the result and never see this page."
        ),
        strip=d.state_strip(
            (
                ("active", f"{len(active)}"),
                ("retained", f"{len(retained)}"),
                ("awaiting refresh", f"{len(waiting)}"),
                ("values held", f"{len(values)}"),
                # Not a count. `values held` reads the same whether an import
                # found nothing or never ran, and the difference is the one an
                # operator needs first.
                ("last import", _state_word(state)),
            )
        ),
    )
    # Read ONCE, here, and passed down. The screen has to be able to say the
    # workbook on disk is older than this Ramos can read -- which is the whole
    # of the production incident: the file was layout 3, Download correctly
    # refused it, and nothing on this page ever mentioned the mismatch. The
    # operator's browser saved the refusal's HTML as `enrichment.htm`, which
    # looks like a broken download rather than an instruction, and the
    # condition was ultimately cleared from a shell.
    stale = pipeline.workbook_layout_is_stale(path)
    stamped = _stamped_version(path)

    body += _banner(error, done)
    body += _layout_section(
        request, stale=stale, stamped=stamped, exists=path.exists()
    )
    body += _state_section(state, workbook_exists=path.exists())
    body += _controls(request, path=str(path), exists=path.exists(), stale=stale)
    body += _waiting_section(waiting, path=str(path))
    body += _coverage_section(active, values)
    body += _sources_section()
    body += _disputes_section(disputes)
    body += _retained_section(retained)
    body += _log_section(runs, last_sync=last_sync, last_import=last_import)

    return HTMLResponse(d.page(body, title="Enrichment / Ramos", section=SECTION))


#: Returned by `_disputes` when the comparison itself failed. A distinct value
#: rather than an empty list, because an empty list is what agreement looks like.
_UNCHECKED = "\x00unchecked"


def _state_word(state: Any) -> str:
    """Four words for the four states, short enough for a strip cell."""
    if state.last_status == "unrecorded":
        # Values on record with no run logged. `completed` would be defensible --
        # an import did complete -- but it would sit in the strip contradicting
        # the callout right below it, which is the one place saying the log is
        # missing.
        return "not logged"
    if state.found_nothing:
        return "read nothing"
    return {
        pipeline.NEVER_IMPORTED: "never run",
        pipeline.IMPORTED: "completed",
        pipeline.PARTIAL: "partial",
        pipeline.FAILED: "failed",
    }.get(state.state, state.state)


def _state_section(state: Any, *, workbook_exists: bool) -> str:
    """Whether an import has ever run, said in a sentence rather than a count.

    Only rendered when there is something to say. A completed import over a full
    store is the ordinary case and does not need a callout telling the operator
    that things are working -- a screen that announces normality trains people to
    skip the place where the abnormal will appear.
    """
    if state.state == pipeline.IMPORTED and state.values and not state.found_nothing:
        return ""

    tone = "warn" if state.never or state.state == pipeline.FAILED else "info"
    text = state.headline
    if state.never and workbook_exists:
        # The exact position this deployment was in: the file is on disk, so
        # somebody has synced and may well have refreshed it in Excel, and the
        # only missing step is the last one.
        text += (
            " The workbook is on disk, so the remaining step is Import "
            "refreshed workbook below."
        )
    elif state.never:
        text += " Start with Sync security universe below."
    elif state.values:
        text += (
            f" {state.values} value"
            + ("s" if state.values != 1 else "")
            + f" from Bloomberg are on record for {state.securities} "
            + ("security" if state.securities == 1 else "securities")
            + ", from earlier imports."
        )
    else:
        text += " No Bloomberg value is on record for any security."
    return d.callout(esc(text), tone=tone, icon_name="alert" if tone == "warn" else "info")


def _disputes(conn: Any, universe: list[dict]) -> list[str]:
    """Fields where two sources both have an answer and the answers differ.

    Resolved through `pipeline.resolve`, not by a second query, so what is
    reported here is a disagreement between the value the client workbook would
    print and the value it would not -- rather than between two rows, one of
    which might have been unquotable anyway.
    """
    tickers = [r["ticker"] for r in universe if r["is_active"]]
    if not tickers:
        return []
    try:
        resolved = pipeline.resolve(conn, tickers, now=datetime.now(timezone.utc))
    except Exception:  # noqa: BLE001 - an advisory section, never the screen
        # Returning an empty list would render nothing, and nothing is exactly
        # what two agreeing sources render. The one screen built to surface a
        # disagreement would then look identical whether there was none or the
        # detector had broken.
        log.exception("enrichment: could not resolve for the disagreement list")
        return [_UNCHECKED]
    out: list[str] = []
    for ticker in sorted(resolved):
        for value in resolved[ticker].values():
            if value.disputed:
                out.append(f"{ticker} — {value.disagreement()}")
    return out


def _disputes_section(disputes: list[str]) -> str:
    """The sources that disagree, for the operator only.

    Deliberately not in the client workbook. The advisor gets the value
    precedence chose and no commentary on it; the person who can investigate a
    fortnight's difference in a pay date is the one reading this screen.
    """
    if not disputes:
        return ""
    if disputes == [_UNCHECKED]:
        return d.callout(
            "The sources could not be compared for this page, so no "
            "disagreement is shown — which is not the same as there being none. "
            "Reload to try again.",
            tone="warn",
            icon_name="alert",
        )
    items = "".join(f"<li>{esc(line)}</li>" for line in disputes)
    return d.section(
        "<p class=\"note\">Both sources hold a usable value and the two differ. "
        "The client workbook prints the one source precedence chose, shown "
        "first below. Nothing here is wrong on its face — a consensus target "
        "moves, and two vendors can date the same payment differently — but a "
        "disagreement is worth knowing about rather than discovering from a "
        "client.</p>"
        f"<ul class=\"doc-list\">{items}</ul>",
        heading="Where the sources disagree",
    )


def _banner(error: str, done: str) -> str:
    if error:
        return d.callout(esc(error), tone="crit", icon_name="alert", alert=True)
    if done:
        return d.callout(esc(done), icon_name="check")
    return ""


def _stamped_version(path: Any) -> int | None:
    """The layout a file claims, or `None` when it will not say.

    `workbook.stamped_version` opens the workbook, and openpyxl raises on a file
    it cannot parse -- a truncated write, a half-finished `os.replace`, a
    synced folder caught mid-copy. `workbook_layout_is_stale` already swallows
    that and answers `True`, but the screen called `stamped_version` a SECOND
    time, directly and unguarded, so a corrupt file would have raised straight
    out of the one route whose entire job is to say the workbook is broken and
    offer the repair. The screen would 500 in exactly the state it exists for.

    `None` is the same answer the caller already renders as "unreadable", so the
    corrupt case and the no-version-cell case converge on one honest word.
    """
    try:
        if not path.exists():
            return None
        return workbook.stamped_version(path)
    except Exception as exc:  # noqa: BLE001 - unreadable is a state, not a crash
        log.info("enrichment: could not read %s's layout version: %s", path, exc)
        return None


def _layout_section(
    request: Request, *, stale: bool, stamped: int | None, exists: bool
) -> str:
    """Say so, on the page, when the workbook on disk cannot be read.

    Rendered only when something is wrong, for the reason `_state_section` gives
    about announcing normality. When something IS wrong this is the first thing
    under the banner, because every other control on the screen is either
    unusable or misleading until it is fixed:

      * Download refuses, and a refused download is a redirect the browser saves
        as an HTML file -- the exact shape of the production report.
      * Import refuses, naming a sheet the operator cannot add by hand.
      * Sync is the remedy but is named for the universe rather than for the
        workbook, so nothing on the page connects it to the problem.

    The button posts `force=1` so the repair is deterministic rather than
    conditional on the universe having also changed.
    """
    if not stale:
        return ""

    if not exists:
        headline = "There is no master workbook for this workspace yet."
        detail = (
            "Nothing has written one. Build it now -- it takes a moment and "
            "changes nothing else."
        )
    else:
        version = stamped if stamped is not None else "unreadable"
        headline = (
            f"The master workbook on disk is layout {version}; this Ramos "
            f"writes and reads layout {workbook.SCHEMA_VERSION}."
        )
        detail = (
            "Download and Import are refused while that is true, because the "
            "file cannot be imported and a refused download arrives as a web "
            "page rather than a workbook. Rebuilding replaces it with the "
            "current layout. Values already imported are kept: they are written "
            "back into the new file, so no Bloomberg refresh is lost."
        )

    button = (
        f'<form method="post" action="{PATH}/sync" class="inline-form"'
        ' data-pending-message="Rebuilding the master workbook at the current'
        ' layout. This may take a moment.">'
        f"{_csrf(request)}"
        '<input type="hidden" name="force" value="1">'
        '<button type="submit" class="btn primary" '
        'data-pending-label="Rebuilding...">'
        f'{icon("refresh")}<span class="btn-label">'
        f"Rebuild workbook (layout {workbook.SCHEMA_VERSION})</span></button>"
        '<span class="u-sr" role="status" data-pending-status></span>'
        "</form>"
    )
    return d.section(
        d.callout(
            f"<p><strong>{esc(headline)}</strong></p><p>{esc(detail)}</p>{button}",
            tone="warn",
            icon_name="alert",
        ),
        heading="Workbook layout",
    )


def _controls(
    request: Request, *, path: str, exists: bool, stale: bool = False
) -> str:
    """The two buttons, and the four steps between them.

    The steps are on the screen rather than in a manual because the middle two
    happen in Excel, where Ramos cannot put a hint. An operator who has done it
    twenty times does not read them; the one doing it after three months away is
    the reason they are here.
    """
    token = _csrf(request)
    sync = (
        f'<form method="post" action="{PATH}/sync" class="inline-form"'
        ' data-pending-message="Recomputing the security universe and writing the'
        ' workbook. This may take a moment.">'
        f"{token}"
        '<button type="submit" class="btn primary" '
        'data-pending-label="Synchronizing…">'
        f'{icon("refresh")}<span class="btn-label">Sync security universe</span>'
        "</button>"
        # `aria-busy` on the button is a state assistive technology can query and
        # mostly does not announce, so the button alone leaves a screen-reader
        # user with no signal across a wait measured in seconds. Empty at render
        # so a polite region announces once, when `app.js` writes into it.
        '<span class="u-sr" role="status" data-pending-status></span>'
        "</form>"
    )
    load = (
        f'<form method="post" action="{PATH}/import" class="inline-form"'
        ' data-pending-message="Reading the saved workbook. This may take a'
        ' moment.">'
        f"{token}"
        '<button type="submit" class="btn" data-pending-label="Importing…"'
        # `aria-disabled`, not `disabled`. Native `disabled` takes the control out
        # of the tab order entirely, so a keyboard or screen-reader user never
        # reaches it and never learns why it is unavailable -- and the reason is
        # a sentence further down the page attached to nothing.
        # `components.css` already styles `.btn[aria-disabled="true"]` the same
        # way, and letting a click through costs nothing: the route already
        # refuses a missing workbook with a message.
        + ("" if exists else ' aria-disabled="true" aria-describedby="import-why"')
        + ">"
        f'{icon("inbox")}'
        '<span class="btn-label">Import refreshed workbook</span>'
        "</button>"
        '<span class="u-sr" role="status" data-pending-status></span>'
        "</form>"
    )

    # ---- A', the manual transport.
    #
    # On a machine where Ramos and Excel share a disk these are redundant: Sync
    # writes the file, the operator refreshes it in place, Import reads it back.
    # They exist for the deployment where they do NOT share a disk -- and they
    # remain the way out when the workstation agent is not running.
    #
    # A link, not a form. A download changes nothing on the server, so it is a
    # GET; making it a POST for symmetry with the other two would mean a CSRF
    # token on a route that reads a file.
    # `stale` disables it for the same reason `exists` does, and it is the
    # more important of the two: a stale-layout download does not fail
    # visibly, it returns a redirect the browser saves as `enrichment.htm`.
    # Offering the control in that state is offering a download that cannot
    # work.
    fetch = (
        f'<a class="btn" href="{PATH}/master" download'
        + (
            ""
            if (exists and not stale)
            else ' aria-disabled="true" aria-describedby="import-why"'
        )
        + ">"
        f'{icon("download")}'
        '<span class="btn-label">Download master workbook</span>'
        "</a>"
    )

    # `enctype` is not optional and its absence is silent: without it the browser
    # sends the filename as a plain form field and no bytes at all, and the route
    # reports "choose a workbook" for an upload the operator watched happen.
    send = (
        f'<form method="post" action="{PATH}/master" class="inline-form"'
        ' enctype="multipart/form-data"'
        ' data-pending-message="Uploading and importing the refreshed workbook.">'
        f"{token}"
        '<label class="u-sr" for="workbook-file">Refreshed master workbook</label>'
        '<input type="file" id="workbook-file" name="workbook" accept=".xlsx" required>'
        '<button type="submit" class="btn" data-pending-label="Uploading…">'
        f'{icon("inbox")}'
        '<span class="btn-label">Upload refreshed master</span>'
        "</button>"
        '<span class="u-sr" role="status" data-pending-status></span>'
        "</form>"
    )

    # `id` so the Import button's `aria-describedby` can point at it. Without
    # that association the sentence is on the page and belongs to nothing.
    where = (
        f'<p class="note" id="import-why">'
        f"The workbook is at <code>{esc(path)}</code>."
        + ("" if exists else " It does not exist yet — Sync creates it.")
        + "</p>"
    )

    steps = (
        "<ol class=\"steps\">"
        "<li><b>Sync</b> here, whenever the active models have changed. Ramos "
        "adds a row and its Bloomberg formulas for every new security, and marks "
        "as inactive anything that has left every active model. It never deletes "
        "a row and never overwrites a value already gathered.</li>"
        "<li><b>Open</b> the workbook in Excel with the Bloomberg add-in loaded, "
        "and press <b>Refresh All</b>. Wait until no cell reads "
        "<code>#N/A Requesting Data…</code>.</li>"
        "<li><b>Save</b> and close it. Excel writes the calculated values into "
        "the file, and stamps the sheet with the moment it calculated them.</li>"
        "<li><b>Import</b> here, if you want the dashboard's coverage figures "
        "and this screen to reflect the refresh straight away. Ramos reads the "
        "saved values — never the formulas — and records where each came from "
        "and when.</li>"
        "</ol>"
        '<p class="note"><b>Download master workbook</b> and <b>Upload '
        'refreshed master</b> are for the case where Excel is on a different '
        "computer from Ramos — download it, refresh and save it there, upload "
        "it back. The upload runs exactly the same import as step 4, so "
        "everything below applies to it unchanged. When the workstation agent "
        "is running it does both automatically and neither button is needed."
        "</p>"
        "<p class=\"note\">Step 4 is optional for the client workbook. "
        "<b>Every Download Excel re-reads the saved master first</b>, so a "
        "refresh-and-save reaches the next advisor download whether or not "
        "anyone presses Import. This screen and the coverage table below are "
        "what step 4 updates.</p>"
    )

    return d.section(
        where + steps,
        heading="The workflow",
        actions=sync + load + fetch + send,
    )


def _waiting_section(waiting: list[dict], *, path: str) -> str:
    """The securities whose rows exist and whose values do not.

    First on the page, and it names them. This is the one thing the operator
    actually has to act on, and a count alone ("3 awaiting refresh") does not tell
    them whether it is three names they recognise or three they have never heard
    of — which changes whether the refresh is worth interrupting their day for.
    """
    if not waiting:
        return d.section(
            d.empty(
                "Every active security is in the workbook",
                "Nothing is waiting for a Bloomberg refresh. Values may still be "
                "stale — see coverage below.",
            ),
            heading="Awaiting a Bloomberg refresh",
        )
    names = ", ".join(esc(r["ticker"]) for r in waiting)
    return d.section(
        d.callout(
            f"<b>{len(waiting)} securit{'y' if len(waiting) == 1 else 'ies'} "
            f"need a refresh:</b> {names}."
            "<p class=\"note\" style=\"margin-top:var(--s-2)\">Their rows and "
            "formulas are in the workbook. Open it, Refresh All, save, then "
            "Import here.</p>",
            tone="warn",
            icon_name="alert",
        ),
        heading="Awaiting a Bloomberg refresh",
        note=f"Workbook: {esc(path)}",
    )


def _coverage_section(active: list[dict], values: list[dict]) -> str:
    """Per-field coverage over the active securities, with the failures named.

    Counted over *active* securities only. Including the retained ones would put
    the denominator up by however many have ever been held, and a coverage figure
    that falls every time a model is edited is a figure nobody trusts.
    """
    if not active:
        return d.section(
            d.empty(
                "No active models hold any securities",
                "Enrichment tracks the union of every active model's holdings. "
                "Activate a model with holdings and sync.",
            ),
            heading="Coverage",
        )

    ids = {r["security_id"] for r in active}
    tickers = {r["security_id"]: r["ticker"] for r in active}

    rows: list[list[str]] = []
    for field in Field:
        best: dict[str, dict] = {}
        for record in values:
            if record["security_id"] not in ids or record["field"] != field.value:
                continue
            held = best.get(record["security_id"])
            if held is None or pipeline.rank(field, record["source"]) < pipeline.rank(
                field, held["source"]
            ):
                best[record["security_id"]] = record

        current = sum(1 for r in best.values() if r["status"] == Status.CURRENT.value)
        stale = sum(1 for r in best.values() if r["status"] == Status.STALE.value)
        failed = [
            tickers[r["security_id"]]
            for r in best.values()
            if r["status"] == Status.REFRESH_FAILED.value
        ]
        missing = sorted(tickers[s] for s in ids - set(best))

        rows.append(
            [
                f"<b>{esc(field.label)}</b><br>"
                f'<span class="note">column {esc(field.spec.column)} · '
                f"{esc(_sources_phrase(field))}</span>",
                f'<span class="u-num">{current}</span>',
                f'<span class="u-num">{stale}</span>',
                _named(failed),
                _named(missing),
            ]
        )

    table = _grid(
        ["Field", "Current", "Stale", "Refresh failed", "No value"],
        rows,
        caption=f"Enrichment coverage across {len(active)} active securities",
    )
    return d.section(
        table,
        heading="Coverage",
        note=(
            "A stale value is a real measurement that is older than its field's "
            "refresh interval; it is still used and the client workbook discloses "
            "its age. A failed refresh keeps the value it had. Only "
            "<b>No value</b> leaves the client cell reporting #N/A."
        ),
    )


def _named(tickers: list[str]) -> str:
    if not tickers:
        return '<span class="note">—</span>'
    shown = ", ".join(esc(t) for t in tickers[:6])
    # "+2 more" rather than "+2": read aloud, a bare number after a list of
    # tickers is ambiguous with the count at the start of the same cell.
    more = f" +{len(tickers) - 6} more" if len(tickers) > 6 else ""
    return f'<span class="u-num">{len(tickers)}</span> <span class="note">{shown}{more}</span>'


def _sources_phrase(field: Field) -> str:
    return " then ".join(s.label for s in field.preferred_sources())


def _sources_section() -> str:
    """Where each field comes from, and why.

    On the screen rather than only in the documentation because the operator
    running the Bloomberg refresh is the person most likely to assume all four
    columns depend on them. Two of them do not, and knowing which changes what a
    failed refresh means.
    """
    rows = [
        [
            f"<b>{esc(f.label)}</b>",
            esc(f.spec.column),
            esc(_sources_phrase(f)),
            _WHY[f],
        ]
        for f in Field
    ]
    body = _grid(
        ["Field", "Column", "Source order", "Why"],
        rows,
        caption="Where each enrichment field comes from",
    )
    body += (
        '<p class="note" style="margin-top:var(--s-3)">These columns quote the '
        "Bloomberg master workbook, which you refresh by hand. They are "
        "<b>not</b> where the dashboard's figures come from: every screen "
        "computes its own beta, Sharpe, volatility, R-squared and returns from "
        "Unusual Whales, and the two may legitimately differ — the client "
        "template asks Bloomberg for a raw daily beta against the SPX "
        "<i>index</i>, and Ramos regresses against the benchmark <i>ETF's</i> "
        "total-return series over the portfolio's own shared calendar. "
        "<b>GICS Sector</b> (column E) is still Ramos's own sector, which is not "
        "the GICS taxonomy the heading names — that mismatch predates this work "
        "and is recorded in the template map.</p>"
    )
    return d.section(body, heading="Field sources")


#: Why each field's source is what it is, shown on the admin screen. Every field
#: needs an entry: the grid iterates `Field`, so a missing one is a `KeyError` on
#: a page an operator opens, and that is deliberate -- a field nobody could
#: explain has no business supplying a client's workbook.
_STATISTIC = (
    "A legacy client column. Bloomberg's for every security or unavailable — "
    "never mixed with Ramos's own, because the portfolio figure above it is a "
    "weighted sum of this column and two methodologies would average into one "
    "number with nothing to say so."
)

_WHY: dict[Field, str] = {
    Field.GICS_INDUSTRY: (
        "The only true gap. The vendor returns an <code>industry</code>, but in "
        "its own uppercase taxonomy — <code>SEMICONDUCTORS</code> where GICS says "
        "Semiconductors &amp; Semiconductor Equipment. The column names GICS."
    ),
    Field.TARGET_12M: (
        "Bloomberg's <code>BEST_TARGET_PRICE</code>. The vendor's "
        "<code>analyst_target_price</code> is still read and still stored, and "
        "shows below as a disagreement where the two differ — but the client "
        "column quotes one source so that the whole column is one consensus."
    ),
    Field.NEXT_PAY_DATE: (
        "Bloomberg's <code>DVD_PAY_DT</code>, <b>whatever it says</b>. This is "
        "the security's most recently <i>declared</i> pay date, so on any given "
        "day roughly a third of them have already gone by — and they are "
        "reproduced as they stand, because a valid historical date is data and "
        "the master is the source of truth for this column. The vendor's "
        "<code>next_dividend_date</code> is still read and shows below as a "
        "disagreement where the two differ; it never wins, because it measures "
        "the ex-dividend date (five of five observed disagreements had it 10 to "
        "30 days early)."
    ),
    Field.PRIOR_YEAR_RETURN: (
        _STATISTIC + " <code>CUST_TRR_RETURN_HOLDING_PER</code> over the last "
        "complete calendar year. The template hardcodes the dates; Ramos rolls "
        "them, so the window follows the year instead of freezing in 2025."
    ),
    Field.YTD_RETURN: _STATISTIC + " <code>RT080</code>.",
    Field.BETA: (
        _STATISTIC + " <code>BETA_RAW_OVERRIDABLE</code> — a <b>raw daily</b> "
        "beta against the <b>SPX index</b> over a trailing twelve months. The "
        "dashboard's beta is an OLS slope against the benchmark ETF's "
        "total-return series over the book's own calendar. Different numbers, "
        "both correct."
    ),
    Field.SHARPE: (
        _STATISTIC + " <code>SHARPE_RATIO(CALC_INTERVAL=range(-1y, 0d))</code>. "
        "Asked per security rather than as the template's spilled array, because "
        "the master holds one security per row."
    ),
    Field.VOLATILITY: (
        _STATISTIC + " <code>RK162</code>, falling back to <code>RK002</code> "
        "exactly as the template does."
    ),
    Field.R_SQUARED: (
        _STATISTIC + " <code>RK398</code>, which is already a fraction — not "
        "divided by a hundred, and the template does not divide it either."
    ),
    Field.ANNUAL_DIVIDEND: (
        _STATISTIC + " <code>DVD_SH_LAST</code>, the last declared per-share "
        "dividend."
    ),
    Field.DIVIDEND_YIELD: _STATISTIC + " <code>DV178</code>.",
    Field.DIVIDEND_FREQUENCY: (
        "Derived from Ramos's own trailing-year payment count when it maps "
        "cleanly onto a schedule. Three payments is a missed quarter and five is "
        "a special dividend; both fall through rather than being rounded."
    ),
}


def _retained_section(retained: list[dict]) -> str:
    if not retained:
        return ""
    rows = [
        [
            f"<b>{esc(r['ticker'])}</b>",
            esc(r["name"] or "—"),
            esc(long_day(r["last_seen_active_at"].date()))
            if r.get("last_seen_active_at")
            else '<span class="note">—</span>',
        ]
        for r in retained[:40]
    ]
    body = _grid(
        ["Ticker", "Name", "Last held"],
        rows,
        caption=f"{len(retained)} securities retained but not in any active model",
    )
    return d.section(
        body,
        heading="Retained",
        note=(
            "These are in no active model. Their rows and their enrichment are "
            "kept deliberately: a security returning to a model finds its values "
            "waiting rather than costing another terminal refresh. Nothing here "
            "is ever deleted automatically."
        ),
    )


def _log_section(
    runs: list[dict], *, last_sync: dict | None, last_import: dict | None
) -> str:
    facts = []
    if last_sync:
        facts.append(
            f"Last sync {esc(stamp(last_sync['finished_at']))} — "
            f"{esc(last_sync['status'])}"
        )
    if last_import:
        facts.append(
            f"Last import {esc(stamp(last_import['finished_at']))} — "
            f"{last_import['values_ok']} value"
            f"{'s' if last_import['values_ok'] != 1 else ''} in, "
            f"{last_import['values_failed']} failed"
        )
        if last_import.get("workbook_as_of"):
            facts.append(
                "Workbook last calculated "
                f"{esc(stamp(last_import['workbook_as_of']))}"
            )
    head = "<p class=\"note\">" + " · ".join(facts) + "</p>" if facts else ""

    if not runs:
        return d.section(
            head
            + d.empty(
                "Nothing has run yet",
                "Sync the universe to create the workbook.",
            ),
            heading="Recent operations",
        )

    rows = [
        [
            _operation(r),
            _status_pill(r["status"]),
            esc(stamp(r["finished_at"])),
            esc(str(r.get("detail", {}).get("message", "")) or "—"),
        ]
        for r in runs
    ]
    return d.section(
        head + _grid(
            ["Operation", "Outcome", "Finished", "What happened"],
            rows,
            caption="The last few enrichment operations",
        ),
        heading="Recent operations",
    )


def _operation(run: dict) -> str:
    """The kind, and for an import the click that caused it.

    Both the Import button and every advisor Excel download log `kind='import'`,
    deliberately — they are the same operation, and "when was the master last
    imported?" must not become two questions with two answers. But an operator
    reading this table would otherwise find imports at times nobody was on this
    screen, with no way to tell whose click they were. So the trigger is named.

    `manual` is left unlabelled: an unqualified `import` in a list an operator
    reached by pressing Import is the one that needs no explanation, and a row
    from before this field existed carries no trigger at all and reads the same
    way — which is correct, because every one of those was a button press.
    """
    kind = esc(run["kind"])
    trigger = str((run.get("detail") or {}).get("trigger") or "")
    if kind == "import" and trigger == "export":
        return f"{kind} <span class=\"note\">· on download</span>"
    return kind


_TONE = {
    "ok": "pos",
    "partial": "warn",
    "nothing": "quiet",
    "locked": "warn",
    "failed": "crit",
}


def _status_pill(status: str) -> str:
    return f'<span class="evidence {_TONE.get(status, "quiet")}">{esc(status)}</span>'


def _grid(headers: list[str], rows: list[list[str]], *, caption: str) -> str:
    head = "<tr>" + "".join(f"<th>{h}</th>" for h in headers) + "</tr>"
    body = "".join(
        "<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows
    )
    return d.table(head, body, caption=caption)


# --------------------------------------------------------------------- actions


@router.post(f"{PATH}/sync")
async def sync_universe(request: Request) -> Response:
    """Recompute the universe and rewrite the workbook if it changed.

    **`force=1` makes it rewrite regardless**, and that is what the repair
    button on the screen posts. `_sync` already rebuilds a stale-layout file
    without it -- `workbook_layout_is_stale` is the first term of its
    `unchanged` gate -- so force is not what fixes the upgrade case. It is what
    makes the repair DETERMINISTIC: an operator told to press a button to fix a
    broken workbook must not have to reason about whether the universe also
    changed, and must not be told 'the workbook was left alone' by the one
    control offered as the remedy.

    Still a POST carrying a CSRF token. The RC4 property that a GET never
    mutates the workbook is untouched; this is the explicit state-changing
    action that property assumed would exist.

    Every failure comes back as a message on the screen, never as a stack trace
    and never as a JSON body — this route answers a form submission, so an
    `HTTPException` would replace the application with `{"detail": ...}` and
    leave no way back but the browser's own button. That is the convention
    `api/monitoring.py` established and the export routes follow.
    """
    who = require_principal(request)
    form = await request.form()
    force = str(form.get("force") or "").strip() in ("1", "true", "yes", "on")
    try:
        with session() as conn:
            result = pipeline.sync(
                conn, user_id=who.user_id, tenant_id=who.tenant_id, force=force
            )
    except DatabaseNotConfigured as exc:
        return _back(str(exc), ok=False)
    except pipeline.SyncRefused as exc:
        return _back(str(exc), ok=False)
    except (WorkbookLocked, WorkbookUnreadable) as exc:
        return _back(str(exc), ok=False)
    except Exception as exc:  # noqa: BLE001
        rid = request_id_of(request)
        log.exception("enrichment: sync failed (request %s)", rid)
        return _back(
            f"The synchronization did not complete. Reference {rid}. "
            f"({type(exc).__name__})",
            ok=False,
        )

    if result.status == "locked":
        return _back(result.message, ok=False)

    parts = [result.message]
    if result.added:
        parts.append(f"Added {', '.join(result.added)}.")
    if result.reactivated:
        parts.append(f"Reactivated {', '.join(result.reactivated)}.")
    if result.retired:
        parts.append(
            f"Marked inactive (rows and values kept): {', '.join(result.retired)}."
        )
    if result.awaiting_refresh:
        parts.append(
            f"{len(result.awaiting_refresh)} awaiting a Bloomberg refresh."
        )
    return _back(" ".join(parts))


@router.post(f"{PATH}/import")
def import_refreshed(request: Request) -> Response:
    """Read the saved workbook's cached values. Calls no vendor and no terminal."""
    who = require_principal(request)
    try:
        with session() as conn:
            result = pipeline.import_workbook(
                conn, user_id=who.user_id, tenant_id=who.tenant_id
            )
    except DatabaseNotConfigured as exc:
        return _back(str(exc), ok=False)
    except WorkbookUnreadable as exc:
        return _back(str(exc), ok=False)
    except Exception as exc:  # noqa: BLE001
        rid = request_id_of(request)
        log.exception("enrichment: import failed (request %s)", rid)
        return _back(
            f"The import did not complete. Reference {rid}. "
            f"({type(exc).__name__})",
            ok=False,
        )

    message = result.message
    if result.notes:
        message += " " + " ".join(result.notes)
    return _back(message, ok=result.status in {"ok", "partial"})


# ---------------------------------------------------------------------------
# A' -- the manual transport.
#
# MIGRATION AND EMERGENCY ONLY. Once the workstation agent is running, the
# normal workflow is Open -> Refresh All -> Save and nothing else: the agent
# fetches the universe and returns the values without either of these routes
# being touched. They stay because a transport that only works when a daemon is
# healthy is one with no way out when it is not.
#
# Both use the SAME core as the agent will -- `pipeline.import_workbook` for the
# read and `pipeline.activate_from_values` beneath it for the activation. There
# is no second set of rules here, and there must never be: the whole reason A'
# was built first is that it builds most of C.
# ---------------------------------------------------------------------------

#: A workbook of 500 securities x 12 fields, with formulas, is a few hundred
#: kilobytes; the firm's own is 26 KB. 8 MiB is two orders of magnitude of
#: headroom and still bounded -- this process has no worker queue, so an
#: unbounded upload is an unbounded allocation.
MAX_UPLOAD_BYTES = 8 * 1024 * 1024


@router.get(f"{PATH}/master")
def download_master(request: Request) -> Response:
    """Send the master workbook to the operator's machine.

    The A' half of "get the workbook to Excel". Under Option C the agent builds
    it locally and this is never called.

    Streamed from disk rather than rebuilt: rebuilding here would produce a file
    stamped with a generation the *screen* did not show, and an operator who
    downloaded twice would get two workbooks with different stamps for the same
    universe. `Sync security universe` is the one thing that writes it.

    **With one exception, and it is the whole reason this function is not three
    lines: a STALE LAYOUT is regenerated first.** The file on disk was written by
    whichever release last ran a sync, and a layout upgrade does not reach back
    and rewrite it. So after the v4 release the button handed the operator a v3
    workbook -- `Control` and `Universe`, no `ETF_Master` -- which this
    application's own importer then correctly refused, naming a sheet the
    operator had no way to add. Reported from production exactly that way.

    `sync` already knows how to fix it: `_workbook_layout_is_old` is in its
    `unchanged` predicate precisely so a layout bump forces a rewrite. What was
    missing is that nothing *called* it -- the mutating handlers fire
    `sync_quietly` only when a model changes, and a workspace whose models are
    settled never rewrote. Downloading is the one moment the freshness of that
    file provably matters, so it is checked here and delegated to `sync`, which
    stays the only writer.

    The generation-stamp argument above is untouched by this: a current-layout
    workbook is still streamed exactly as it sits. A stale-layout one had no
    usable stamp to preserve, because it could not be imported at all.
    """
    who = require_principal(request)
    try:
        path = pipeline.workbook_path(who.tenant_id)
        # Order matters. `workbook_layout_is_stale` answers True for a MISSING
        # file as well as a wrong-version one, so testing it first made the
        # never-synced case fall into the version-mismatch branch and told the
        # operator their workbook was "layout unreadable" -- asserting a broken
        # file exists when none was ever written, and leaving the accurate
        # message below unreachable. `_layout_section` distinguishes the two;
        # this now does too.
        if not path.exists():
            return _back(
                "There is no master workbook yet. Run Sync security universe "
                "first -- it writes the file this downloads.",
                ok=False,
            )
        if pipeline.workbook_layout_is_stale(path):
            # REFUSED, not rebuilt, and the refusal is the fix. Three reasons,
            # each of which alone would be enough:
            #
            # 1. This is a GET. `export.xlsx` was moved to POST precisely
            #    because a GET with side effects is triggerable by any page
            #    through an `<img>` or a prefetch and the middleware asks for no
            #    CSRF token on a method it treats as safe. Rebuilding here would
            #    put a database and filesystem write back on exactly that
            #    footing, for the highest-privilege role in the system.
            # 2. `sync` does not raise when it cannot write. A lost
            #    `store.claim` -- ordinary contention with the workstation agent
            #    or with the background sync any model edit fires -- comes back
            #    as `SyncResult(status="locked")`. A rebuild-then-stream would
            #    have read that as success and served the stale file anyway,
            #    which is the production defect verbatim.
            # 3. `wb.save` replaces the file. If the operator has the workbook
            #    open mid-refresh, a rebuild triggered by their own download
            #    click can discard the refresh they are part-way through.
            #
            # So the operator is TOLD instead. That is the whole of the original
            # bug: they downloaded a v3 workbook, the importer refused it naming
            # a sheet they had no way to add, and nothing connected the two.
            version = _stamped_version(path)
            return _back(
                f"This workspace's master workbook is layout "
                f"{version if version is not None else 'unreadable'}, and this "
                f"Ramos writes and reads layout {workbook.SCHEMA_VERSION}. "
                "Downloading it would hand you a file the import step then "
                "refuses. Run Sync security universe -- it rewrites the "
                "workbook at the current layout -- and download it again.",
                ok=False,
            )
        data = path.read_bytes()
    except DatabaseNotConfigured as exc:
        return _back(str(exc), ok=False)
    except (WorkbookLocked, WorkbookUnreadable) as exc:
        return _back(str(exc), ok=False)
    except OSError as exc:
        rid = request_id_of(request)
        log.exception("enrichment: could not read the master (request %s)", rid)
        return _back(
            f"The master workbook could not be read. Reference {rid}. "
            f"({type(exc).__name__})",
            ok=False,
        )
    except Exception as exc:  # noqa: BLE001 - reported, never a stack trace
        # The tail every other handler in this module has, and this one lacked.
        # A route that answers a click must not hand the operator a framework
        # error page; `sync_universe`, `import_refreshed` and `upload_master`
        # all end their chain this way and this one now does too.
        rid = request_id_of(request)
        log.exception("enrichment: the master download failed (request %s)", rid)
        return _back(
            f"The master workbook could not be prepared. Reference {rid}. "
            f"({type(exc).__name__})",
            ok=False,
        )

    return Response(
        content=data,
        media_type=(
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        ),
        headers={
            # The filename the operator's own workflow already knows. Quoted
            # and with no user-supplied component: it is built from a constant
            # and the server-resolved tenant, never from a request.
            "Content-Disposition": f'attachment; filename="{path.name}"',
            # A master workbook is not a page. Without this a browser may serve
            # a stale copy after a re-sync, which is the one file where an old
            # copy costs a Bloomberg refresh.
            "Cache-Control": "no-store",
        },
    )


@router.post(f"{PATH}/master")
async def upload_master(request: Request) -> Response:
    """Take a refreshed workbook back from the operator's machine.

    The A' half of "get the values back to Ramos", and it converges on exactly
    the path the saved-on-disk import uses: the bytes are written to the
    workspace's own master path, then `import_workbook` reads it as it always
    has. That is deliberate -- an upload that parsed the file by a different
    route would be a second import path whose rules could drift from the
    agent's.

    Written through a temp file and `os.replace`, the same atomic publish
    `workbook.save` uses, so a half-received upload can never become the master.
    """
    who = require_principal(request)

    try:
        form = await request.form()
    except Exception as exc:  # noqa: BLE001 - a malformed body, not a crash
        return _back(f"That upload could not be read ({type(exc).__name__}).", ok=False)

    upload = form.get("workbook")
    if upload is None or not hasattr(upload, "read"):
        return _back("Choose a workbook file to upload.", ok=False)

    name = getattr(upload, "filename", "") or ""
    if not name.lower().endswith(".xlsx"):
        # openpyxl refuses any other extension outright, so this is a clearer
        # message rather than a different outcome.
        return _back(
            f"{name or 'That file'} is not an .xlsx workbook.", ok=False
        )

    data = await upload.read()
    if not data:
        return _back("That file is empty.", ok=False)
    if len(data) > MAX_UPLOAD_BYTES:
        return _back(
            f"That workbook is {len(data) // 1024} KB and the limit is "
            f"{MAX_UPLOAD_BYTES // 1024} KB.",
            ok=False,
        )
    if not data.startswith(b"PK"):
        # Every .xlsx is a zip. Cheaper to say so here than to let openpyxl
        # raise on a file somebody renamed.
        return _back(
            "That file is not a workbook -- an .xlsx is a zip archive and this "
            "one is not.",
            ok=False,
        )

    try:
        path = pipeline.workbook_path(who.tenant_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Same directory, real extension last: `os.replace` across volumes is
        # not atomic, and openpyxl refuses a path whose suffix it does not know.
        temp = path.with_name(f".{path.stem}.upload.{os.getpid()}{path.suffix}")
        try:
            temp.write_bytes(data)
            os.replace(temp, path)
        finally:
            if temp.exists():
                temp.unlink(missing_ok=True)
    except DatabaseNotConfigured as exc:
        return _back(str(exc), ok=False)
    except OSError as exc:
        rid = request_id_of(request)
        log.exception("enrichment: could not store the upload (request %s)", rid)
        return _back(
            f"The upload could not be saved. Reference {rid}. "
            f"({type(exc).__name__})",
            ok=False,
        )

    # From here it is the ordinary import, with the ordinary rules.
    try:
        with session() as conn:
            result = pipeline.import_workbook(
                conn, user_id=who.user_id, tenant_id=who.tenant_id,
                trigger="upload",
            )
    except DatabaseNotConfigured as exc:
        return _back(str(exc), ok=False)
    except WorkbookUnreadable as exc:
        return _back(str(exc), ok=False)
    except Exception as exc:  # noqa: BLE001
        rid = request_id_of(request)
        log.exception("enrichment: uploaded import failed (request %s)", rid)
        return _back(
            f"The upload was saved but could not be imported. Reference {rid}. "
            f"({type(exc).__name__})",
            ok=False,
        )

    message = result.message
    if result.notes:
        message += " " + " ".join(result.notes)
    return _back(message, ok=result.status in {"ok", "partial"})
