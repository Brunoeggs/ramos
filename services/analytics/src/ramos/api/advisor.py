"""The advisor's read-only model surface.

An advisor -- the `VIEWER` role, and the firm's own word for that job -- reads
models, shows a client what one holds, and sends them a spreadsheet. They do
not build books. The PM/Admin experience is unchanged and untouched: this
module adds a second rendering of two screens and edits neither of the first.

---------------------------------------------------------------------------
WHY THE BRANCH IS HERE AND NOT IN THE PM RENDERER
---------------------------------------------------------------------------

`api/models.py` routes to one of these two functions at the top of
`models_index` and `model_overview`, and is otherwise untouched. The
alternative -- threading a role through `_row`, `_actions`, `_tabs`,
`page_head` and the cockpit -- would put a dozen conditionals inside markup
that every PM reads every day, and every one of them would be a place the PM's
own screen could regress. Two renderers that share their data services is the
shape this codebase already uses for one screen per section.

**The branch is PRESENTATION and authorizes nothing.** Every mutation an
advisor must not perform is refused by `platform.routes.ACCESS` and
`platform.policy.decide` in the middleware, before any handler runs, because
`_VIEWER` does not hold `PORTFOLIO_WRITE` -- and that is true whether this
module exists or not. What the branch buys is that an advisor is not shown
seven controls that will all refuse them, and is not sent into an analytical
workspace built for somebody else's job.

**What the branch DOES enforce server-side** is the model set: the landing
page lists `pipeline.advisor.active_models`, whose `WHERE` excludes drafts and
archived models in the database, and the detail refuses anything that query
did not return. A draft is not hidden from the advisor's HTML -- it is not in
it.

---------------------------------------------------------------------------
ONE REFRESH MECHANISM, AND NO NEW PRIVILEGE
---------------------------------------------------------------------------

The Refresh control posts to `/models/{id}/market-refresh`, which calls
`pipeline.refresh.run` -- the same function the PM's topbar button calls and
the same function every Excel download already calls. There is no second
refresh implementation and no second orchestration.

The route is classified `WORKBOOK_EXPORT`, **not** `PORTFOLIO_WRITE`, and that
is not a weakening. `WORKBOOK_EXPORT` was split out of `PORTFOLIO_WRITE` in
the hardening pass precisely because this flow's writes land in shared
market-reference data -- `price_bar`, `corporate_action`, fund composition,
`security_volatility` -- and never in a `portfolio`, a `portfolio_version` or
a `position`. An advisor holding it can already reach `pipeline.refresh.run`
today through `POST /models/{id}/export.xlsx`; this route reaches the same
function with the same cooldown, the same advisory lock and the same
per-run security cap, and declines to hand back a file. **No permission was
added, none was widened, and no role's grant changed.**
`test_advisor_role_models.py` asserts that by counting rows rather than by
asserting the permission, which is what catches a future change that makes
this a write route wearing a read-sounding name.

---------------------------------------------------------------------------
WHAT REFRESH DOES NOT DO, SAID ON THE SCREEN
---------------------------------------------------------------------------

`pipeline.refresh.run` fetches the PRICE vendor. It does not and cannot
refresh the Bloomberg master: that is a round trip through a Bloomberg
workstation and an import classified `TENANT_MANAGE`, which an advisor does
not hold and must not. So eight of the eighteen columns cannot move when this
button is pressed, and the page says which freshness claim is which rather
than letting a refreshed price vouch for a six-week-old reference figure. A
control that promised otherwise would be the one dishonesty this screen
exists to avoid.
"""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import quote
from uuid import UUID

from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse

from ramos.advisor import modelsheet
from ramos.alignment.portfolio import ScoreStatus
from ramos.api import design as d
from ramos.api import funds as funds_ui
from ramos.api.design import esc
from ramos.db.engine import DatabaseNotConfigured, session
from ramos.pipeline import advisor as advisor_pipeline
from ramos.platform.types import Role

log = logging.getLogger(__name__)

#: The 404 both refusals answer with. One sentence for "no such model", "not
#: yours" and "not an active model", because three would make the application
#: an oracle for which models exist elsewhere.
NO_MODEL = "no such model"


def is_advisor(principal: Any) -> bool:
    """Whether this caller gets the advisor experience.

    **The ROLE, deliberately, and not the absence of a permission.** The
    product decision is about a job -- the firm's Advisor is `VIEWER`, its
    Portfolio Manager is `MEMBER` -- and a future role that happened to lack
    `PORTFOLIO_WRITE` for some unrelated reason should not silently inherit a
    different product.

    Fails towards the PM screen, which is what every caller gets today and
    which refuses every mutation server-side regardless. Neither direction of
    this check is a security boundary; both are presentation.
    """
    return getattr(principal, "role", None) is Role.VIEWER


# ============================================================ the landing page


def _card(model: dict[str, Any], score: Any) -> str:
    """One active model, as a link. No management affordances at all.

    Not `models._row`: that row carries the holdings/policy/version meta line
    and the archive, restore and delete controls, every one of which is a PM
    concern and three of which the server would refuse. A row whose buttons
    refuse is worse than a row without them -- it teaches a reader that the
    application is broken rather than that the job is somebody else's.
    """
    description = (
        f'<span class="model-desc">{esc(model["description"])}</span>'
        if model.get("description")
        else ""
    )
    return (
        '<div class="model-item">'
        f'<a class="model-row" href="/models/{esc(model["id"])}">'
        '<span class="model-main">'
        f'<span class="model-name">{esc(model["name"])}</span> {description}'
        "</span> "
        # The trailing spaces are load-bearing rather than formatting:
        # abutting inline elements get no whitespace synthesized into the
        # accessible name, so without them "/ 32" runs into the next token and
        # two numbers announce as one.
        f"{_score(score)} "
        f'{d.icon("chevron-right", cls="model-go")}'
        "</a></div>"
    )


def _score(score: Any) -> str:
    """The client-facing risk score on a card, or which absence this is.

    `pipeline.modelrisk`'s displayed figure -- the strategic model's own band
    midpoint, resolved from its name. The legacy 1-99 score is never a
    fallback here for the same reason it is never one on the PM list: an
    advisor comparing rows must not be reading two axes down one column.
    """
    from ramos.alignment import modelscale

    label = '<span class="u-sr">Ramos Portfolio Risk Score: </span>'
    if score is None or getattr(score, "score", None) is None:
        word = "No risk score"
        note = ""
        if score is not None:
            note = (getattr(score, "note", "") or "").strip()
            if score.status is ScoreStatus.RISK_UNAVAILABLE:
                word = "No risk model"
            elif score.status is ScoreStatus.ERROR:
                word = "Score failed"
        return (
            '<span class="model-score is-absent">'
            f'{label}{d.absent(note or "Not available.", word=word)}</span>'
        )
    return (
        '<span class="model-score">'
        f"{label}"
        # An integer: the displayed figure is a band midpoint and always is
        # one. `.1f` would invent a tenth of a point this number does not
        # carry.
        f'<span class="u-num">{score.score:g}</span>'
        f'<span class="rs-of"> / {int(modelscale.SCORE_MAX)}</span></span>'
    )


def models_list(request: Request) -> str:
    """The advisor's Models landing page: active models, and nothing else.

    No Active/Drafts tabs -- there is one state an advisor may see, and a tab
    strip with one tab is a control that teaches a reader there is another.
    No New model, no archive toggle, no per-row actions.
    """
    del request  # the principal is already resolved; this takes no parameters
    from ramos.pipeline import modelrisk as modelrisk_pipeline

    try:
        with session() as conn:
            models = advisor_pipeline.active_models(conn)
            scores: dict[str, Any] = {}
            if models:
                try:
                    scores = modelrisk_pipeline.scores_for(
                        conn, [str(m["id"]) for m in models]
                    )
                except Exception:  # noqa: BLE001
                    # The page is "find one and open it" first. Losing the
                    # score costs a figure; losing the page costs the only
                    # route into every model.
                    log.exception("advisor: the risk scores could not be read")
                    scores = {}
    except DatabaseNotConfigured as exc:
        return d.database_down(str(exc), title="Models", section_key="models")

    if models:
        body = (
            '<div class="model-list">'
            + "".join(_card(m, scores.get(str(m["id"]))) for m in models)
            + "</div>"
        )
    else:
        body = d.empty(
            "No active models",
            "<p>Nothing is published to advisors in this workspace yet. A "
            "portfolio manager makes a model active; until then there is "
            "nothing here to show a client.</p>",
        )

    head = d.page_head(
        "Models",
        sub="The active models in this workspace, as they stand right now.",
    )
    return d.page(
        head + body,
        title="Models",
        section="models",
        crumb=d.crumbs([], "Models"),
    )


# ============================================================== the model page


def _cell(row: modelsheet.Row, spec: modelsheet.ColumnSpec, model_id: str) -> str:
    """One cell: the value, or the marked gap and why.

    **A MISSING VALUE AFFECTS THIS CELL AND NOTHING ELSE.** Not the row, not
    the column, not the page. `d.absent` is the application's one localised
    absence and carries its reason on a described node, so the explanation
    reaches a keyboard and a screen reader rather than only a hovering mouse.

    There is no zero anywhere in here. A blank dividend per share must read as
    "Ramos does not hold one", never as a security that pays nothing.
    """
    if spec.kind is modelsheet.Kind.TICKER:
        return _ticker(row, model_id)

    value = getattr(row, spec.field, None)
    if value is None:
        return d.absent(spec.absence)
    if spec.kind is modelsheet.Kind.TEXT:
        return esc(value)
    if spec.kind is modelsheet.Kind.MONEY:
        return d.money(value)
    if spec.kind is modelsheet.Kind.PERCENT:
        return d.pct(value)
    if spec.kind is modelsheet.Kind.SIGNED_PERCENT:
        return d.signed_pct(value)
    if spec.kind is modelsheet.Kind.RATIO:
        return d.ratio(value)
    if spec.kind is modelsheet.Kind.QUANTITY:
        return d.decimal(value)
    if spec.kind is modelsheet.Kind.DATE:
        return d.day(value)
    # Unreachable: `Kind` is closed and every member is handled above. Escaped
    # rather than raised, because one unhandled kind must not cost the table.
    return esc(value)


def _ticker(row: modelsheet.Row, model_id: str) -> str:
    """The ticker, and for a fund the way into its composition.

    CLICKABLE IFF RESOLVABLE -- the RC11 rule, unchanged and re-used rather
    than re-derived. `row.opens_composition` is true only for a security
    something authoritative has typed AS a fund which is also a position on
    this model's CURRENT version, which is exactly what
    `pipeline.funds._holds` authorizes the destination on. A cell that
    knowingly links to a 404 is worse than plain text: the reader cannot tell
    a missing destination from a broken one.

    The drill-down rechecks all of it server-side. This offers navigation; it
    grants nothing.
    """
    word = f'<span class="tick">{esc(row.ticker)}</span>'
    if not row.opens_composition:
        return word
    return (
        f'<a href="{esc(funds_ui.href(model_id, row.ticker))}">'
        f'<span class="u-sr">Fund detail for {esc(row.ticker)}: </span>'
        f"{word}</a>"
    )


_NUMERIC = frozenset(
    {
        modelsheet.Kind.MONEY,
        modelsheet.Kind.PERCENT,
        modelsheet.Kind.SIGNED_PERCENT,
        modelsheet.Kind.RATIO,
        modelsheet.Kind.QUANTITY,
    }
)


def _num_class(spec: modelsheet.ColumnSpec) -> str:
    """` class="num"` for a numeric column, and nothing for the rest.

    `.num` is `components.css`'s own right-aligned mono treatment. Written
    through a helper because the alternative is a conditional carrying escaped
    quotes inside an f-string expression, which is a `SyntaxError` on the 3.11
    this project declares as its minimum and silently fine on a newer
    interpreter -- a trap this codebase has already been caught by once.
    """
    return ' class="num"' if spec.kind in _NUMERIC else ""


def _table(sheet: advisor_pipeline.Sheet) -> str:
    """The eighteen columns, in their order, with the workbook's own bands.

    Two header rows. The first is the band strip -- Description & Allocation,
    Performance, Risk, Distribution -- whose spans are computed from the
    column list in `modelsheet.bands()` rather than written down, so a band
    cannot claim a span the columns do not support. The second is the
    eighteen headings themselves.

    `scope` is written explicitly on every `<th>` here rather than left to
    `d.table`'s injection, because a spanning band header wants
    `scope="colgroup"` and the injector's default is `scope="col"` -- which
    would tell a screen reader that `Performance` labels one column.

    The ticker is a `<th scope="row">`: it is the row's label, it is what the
    sticky first column keys on, and it is what lets every other cell announce
    as "STX, Last Price, 92.14" rather than as a loose number.
    """
    bands = "".join(
        f'<th scope="colgroup" colspan="{span}" class="sheet-band">'
        f"{esc(group.value)}</th>"
        for group, span in modelsheet.bands()
    )
    names = modelsheet.headings(sheet.prior_year)
    columns = "".join(
        f'<th scope="col"{_num_class(spec)}>{esc(name)}</th>'
        for spec, name in zip(modelsheet.COLUMNS, names)
    )
    head = f"<tr>{bands}</tr><tr>{columns}</tr>"

    body_rows = []
    for row in sheet.rows:
        cells = []
        for spec in modelsheet.COLUMNS:
            rendered = _cell(row, spec, sheet.model_id)
            if spec.kind is modelsheet.Kind.TICKER:
                cells.append(f'<th scope="row" class="tick">{rendered}</th>')
            else:
                klass = ' class="num"' if spec.kind in _NUMERIC else ""
                cells.append(f"<td{klass}>{rendered}</td>")
        body_rows.append(f'<tr>{"".join(cells)}</tr>')

    table = d.table(
        head,
        "".join(body_rows),
        caption=f"{sheet.model_name}: holdings, allocation and current values",
        tall=True,
        id="advisor-model-sheet",
    )
    # The same additive-class idiom `api/stats.py` uses for the correlation
    # grid: one screen-scoped class layered onto the shared primitive, for CSS
    # only. Nothing in `app.js` reads it.
    return table.replace("<table", '<table class="advisor-sheet"', 1)


def _summary(sheet: advisor_pipeline.Sheet) -> str:
    """The compact authoritative block, and what is withheld from it.

    **The table never depends on any of this.** Every figure here may be
    absent, and each absent one is one line rather than a reason to withhold
    the eighteen columns.
    """
    s = sheet.summary

    def cell(
        label: str,
        value: float | None,
        render: Any,
        why: str,
        *,
        note: str = "",
    ) -> str:
        """One figure, or the marked gap and the reason it is one.

        The reason is always about THIS figure. "One or more holdings has no
        Bloomberg beta" and "the master has never been imported" are different
        facts, and a generic "not available" under a weighted total is exactly
        the sentence that makes a partial sum look like a small one.
        """
        return d.figure(
            label,
            render(value) if value is not None else d.absent(why),
            note=note,
        )

    partial = (
        "A weighted total is refused when any holding is missing its figure: "
        "the covered part would describe some of the book while reading as "
        "all of it."
    )
    cells = [
        cell(
            "Investment Amount",
            s.investment_amount,
            d.money,
            "This model is held as weights, so Ramos does not know an amount "
            "for it. The three dollar columns are absent for the same reason.",
            note=(
                ""
                if s.investment_basis == "measured"
                else "assumed, not measured from held quantities"
            ),
        ),
        cell(
            modelsheet.prior_year_heading(sheet.prior_year),
            s.prior_year_return,
            d.signed_pct,
            partial,
        ),
        cell("YTD Total Return", s.ytd_return, d.signed_pct, partial),
        cell("Beta", s.beta, d.ratio, partial),
        cell(
            "Estimated Annual Income",
            s.estimated_annual_income,
            d.money,
            "A holding with no projected income makes the total absent rather "
            "than smaller.",
        ),
        cell(
            "Estimated Monthly Income",
            s.estimated_monthly_income,
            d.money,
            "It is the annual figure divided by twelve, and that is absent.",
        ),
        cell(
            "Average Dividend Yield",
            s.average_dividend_yield,
            d.pct,
            "It is annual income over the investment amount, and one of those "
            "is absent.",
        ),
    ]
    withheld = "; ".join(
        f"{esc(name)} &mdash; {esc(why)}" for name, why in modelsheet.WITHHELD
    )
    return d.figures(cells) + f'<p class="note">Not shown, and why: {withheld}.</p>'


def _provenance(p: advisor_pipeline.Provenance) -> str:
    """Two freshness claims, each named, never merged into one.

    A refreshed price must not vouch for a Bloomberg reference figure the
    owner last imported six weeks ago. `live` became `connected` in this
    codebase for exactly this class of reason: a chip that knows one thing
    must not be read as claiming another.
    """
    states = {
        "current": "up to date",
        "stale": "behind",
        "degraded": "incomplete",
        "unknown": "not known",
    }
    market = (
        d.day(p.market_as_of)
        if p.market_as_of
        else d.absent("No stored prices reach this model yet.")
    )
    when = f" &middot; refreshed {esc(d.when(p.refreshed_at))}" if p.refreshed_at else ""
    # **The last run's own verdict, beside the date it produced.** These two
    # fields were computed and then read by nothing, which is how a screen
    # comes to show a confident date over a refresh that did not work: the
    # freshness chip's `degraded` covers a partial PRICE fetch, but a run whose
    # last status was `failed` leaves the date standing with no word about it.
    outcome = ""
    if p.refresh_failed:
        outcome = (
            " &middot; the last refresh did not complete"
            f"{f' ({esc(p.refresh_status)})' if p.refresh_status else ''}"
        )
    lines = [
        f'<span class="sheet-prov-k">Market data</span> {market} '
        f'<span class="sheet-prov-n">({esc(states.get(p.market_state, p.market_state))})'
        f"{when}{outcome}</span>"
    ]

    if p.enrichment_problem:
        reference = d.absent(p.enrichment_problem)
    elif p.enrichment_at:
        reference = esc(d.when(p.enrichment_at))
    elif p.enrichment_source:
        # The legacy live store carries no activation time. Named rather than
        # left blank: "imported, date unknown" and "never imported" are
        # different facts.
        reference = '<span class="sheet-prov-n">imported, date not recorded</span>'
    else:
        reference = d.absent(
            "The master Bloomberg workbook has never been imported into this "
            "workspace."
        )
    lines.append(
        f'<span class="sheet-prov-k">Bloomberg reference data</span> {reference}'
    )
    if p.uncovered:
        shown = ", ".join(esc(t) for t in p.uncovered[:8])
        more = (
            f" and {len(p.uncovered) - 8} more" if len(p.uncovered) > 8 else ""
        )
        lines.append(
            '<span class="sheet-prov-k">Not covered by that import</span> '
            f"{shown}{more}"
        )
    return '<div class="sheet-prov">' + "".join(
        f"<div>{line}</div>" for line in lines
    ) + "</div>"


def _controls(model_id: str) -> str:
    """Refresh and Download Excel: the advisor's two operational controls.

    Both are POSTs and both already carry a CSRF token by the time the reader
    sees them -- `design.page` runs `with_csrf` over the whole assembled
    document, so an ordinary `<form method="post">` needs nothing here.

    The Refresh label says market data because that is what it refreshes. The
    Bloomberg columns are filled by an owner's round trip through a Bloomberg
    workstation, and a button promising to move them would be lying about the
    eight columns it cannot touch.
    """
    return (
        f'<form class="sheet-action" method="post" '
        f'action="/models/{esc(model_id)}/market-refresh">'
        '<button type="submit" class="btn" data-pending-label="Refreshing&hellip;" '
        'title="Fetch the latest prices and distributions for this model\'s '
        'securities. Bloomberg reference data is refreshed separately, by an '
        'owner, from the master workbook.">'
        f'{d.icon("refresh")}<span class="btn-label">Refresh market data</span>'
        "</button></form>"
        f'<form class="sheet-action" method="post" data-export '
        f'action="/models/{esc(model_id)}/export.xlsx">'
        '<button type="submit" class="btn" data-pending-label="Preparing&hellip;" '
        'title="Download this model as the client Excel workbook">'
        f'{d.icon("download")}<span class="btn-label">Download Excel</span>'
        "</button>"
        '<span class="u-sr" role="status" data-export-status></span>'
        "</form>"
    )


def model_page(
    model_id: UUID,
    *,
    export_error: str = "",
    refreshed: str = "",
    refresh_note: str = "",
    refresh_error: str = "",
) -> str:
    """One model, read-only, as the firm's model-construction sheet.

    No workspace is entered, deliberately. `design.page` draws the fifteen-row
    analytical rail from `workspace.active()`, and an advisor has no business
    in Scenarios, Strategies or the risk decomposition -- so the screen simply
    does not enter one and the rail stays the four top-level rows. That is a
    product decision expressed by construction rather than by fifteen
    conditionals.

    A 404 for anything `opened_model` did not return: a draft, an archived
    model, another workspace's model, an id that names nothing. One message
    for all four.
    """
    key = str(model_id)
    try:
        with session() as conn:
            record = advisor_pipeline.opened_model(conn, key)
            if record is None:
                raise HTTPException(404, NO_MODEL)
            try:
                sheet = advisor_pipeline.model_sheet(conn, key)
            except advisor_pipeline.ExportUnavailable as exc:
                return _refused(record, str(exc))
    except DatabaseNotConfigured as exc:
        return d.database_down(str(exc), title="Models", section_key="models")

    # THREE outcomes, three appearances, and the middle one is the point. A
    # partial refresh is neither a failure nor a success, and collapsing it
    # into either is how a control comes to misreport itself. The query
    # parameter's NAME carries the tone, so a hand-edited URL can change the
    # words in the callout but never promote a warning to a success.
    notices = ""
    if refresh_error:
        notices += d.callout(
            esc(refresh_error), tone="crit", icon_name="alert", alert=True
        )
    elif refresh_note:
        notices += d.callout(
            esc(refresh_note), tone="warn", icon_name="alert", alert=True
        )
    elif refreshed:
        notices += d.callout(esc(refreshed), icon_name="check", alert=True)
    if export_error:
        notices += d.callout(
            esc(export_error), tone="crit", icon_name="alert", alert=True
        )
    for warning in sheet.warnings:
        # The reading's own refusals and disclosures, verbatim. These are what
        # `cockpit.warnings` carries -- a blocked analysis, a weight-basis
        # drift -- and dropping them here would put the advisor in front of a
        # table whose caveats only the spreadsheet mentions.
        notices += d.callout(esc(warning), tone="warn", icon_name="alert")

    head = d.page_head(
        sheet.model_name,
        sub="Current model &mdash; holdings, allocation and current values.",
        strip=_score(sheet.score),
        actions=_controls(sheet.model_id),
    )
    return d.page(
        head + _provenance(sheet.provenance) + notices + _summary(sheet) + _table(sheet),
        title=f"{sheet.model_name} - Model",
        section="models",
        crumb=d.crumbs([("Models", "/models")], sheet.model_name),
    )


def _refused(record: dict[str, Any], why: str) -> str:
    """The model exists and cannot be read. Say which, with a way back.

    A refusal is a screen with the application still around it, never a JSON
    body: `raise HTTPException` here would replace the page with
    `{"detail": ...}` -- no shell, no heading, no way back but the browser's
    button. The convention `api/monitoring.py` established.
    """
    return d.page(
        d.page_head(str(record.get("name") or "Model"), sub="Current model")
        + d.callout(esc(why), tone="crit", icon_name="alert", alert=True)
        + d.empty(
            "This model cannot be shown right now",
            "<p>The reason above is what Ramos found. Nothing has been "
            "changed, and a portfolio manager can resolve it.</p>",
        ),
        title="Model",
        section="models",
        crumb=d.crumbs([("Models", "/models")], str(record.get("name") or "Model")),
    )


# ================================================================ the refresh


def refresh(model_id: UUID, request: Request) -> Any:
    """Refresh this model's market data, then come back to the sheet.

    ONE mechanism: `pipeline.refresh.run`, the same call the PM's topbar
    control and every Excel download make. No second orchestration, no second
    cooldown, no second way to spend the deployment's one shared vendor
    credential.

    Every outcome comes back as a sentence on the sheet, including the ones
    that fetched nothing. A run refused by the ninety-second cooldown is a
    fact about the reader's click, and reporting it as success is how a button
    becomes a silent no-op.
    """
    from ramos.api.security import principal_of
    from ramos.pipeline import refresh as refresh_pipeline

    back = f"/models/{quote(str(model_id))}"
    who = principal_of(request)
    user_id = str(getattr(who, "user_id", "") or "") or None

    try:
        with session() as conn:
            # The same refusal the page itself makes, and made FIRST. Without
            # it an advisor could spend a vendor call on a draft or on another
            # workspace's model by posting an id -- the middleware authorizes
            # the PERMISSION, and this is the product contract on top of it.
            if advisor_pipeline.opened_model(conn, str(model_id)) is None:
                raise HTTPException(404, NO_MODEL)
            run = refresh_pipeline.run(conn, str(model_id), user_id=user_id)
    except DatabaseNotConfigured as exc:
        return RedirectResponse(
            f"{back}?refresh_error={quote(str(exc))}", status_code=303
        )
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        # A refusal is a screen. The reader pressed a button and is owed a
        # sentence, not a stack trace and not a JSON body.
        log.exception("advisor: refresh failed for %s", model_id)
        return RedirectResponse(
            f"{back}?refresh_error={quote(f'The refresh could not run ({exc}).')}",
            status_code=303,
        )

    message = _refresh_summary(run)
    status = run.status
    # FAILED and REFUSED are refusals, not results. A run that never reached
    # the vendor is not a refreshed model.
    if status in (
        refresh_pipeline.RefreshStatus.FAILED,
        refresh_pipeline.RefreshStatus.REFUSED,
    ):
        return RedirectResponse(
            f"{back}?refresh_error={quote(message)}", status_code=303
        )
    # **A PARTIAL RUN IS NOT A SUCCESS, AND NEITHER IS ONE CARRYING NOTES.**
    # This branch is the review finding. `pipeline.refresh.run` sets `message`
    # only on its early-return paths, so PARTIAL and UPDATED both arrive with
    # an empty one -- and routing them together put "Refresh partial." under a
    # checkmark while `securities` and `notes`, which name the tickers that
    # failed, were never read at all.
    #
    # `UPDATED` is included when it carries notes, deliberately, and that is
    # wider than the finding. `status_for` returns UPDATED for a security whose
    # adjustment basis came back `unknown` -- correctly, because every price
    # arrived and a basis is a data-quality fact rather than a freshness one --
    # and appends `unclassified()` to `notes`. That note says the model cannot
    # be analysed. Reporting it with a checkmark and no words would be the
    # quietest possible way to deliver it.
    if status is not refresh_pipeline.RefreshStatus.UPDATED or run.notes:
        return RedirectResponse(
            f"{back}?refresh_note={quote(message)}", status_code=303
        )
    return RedirectResponse(f"{back}?refreshed={quote(message)}", status_code=303)


#: How many failed tickers a sentence names before it starts counting. Long
#: enough to be actionable, short enough that the callout stays a sentence.
_NAMED = 8


def _refresh_summary(run: Any) -> str:
    """One truthful line about what the refresh did, from the run's own fields.

    Modelled on `pipeline.refresh.UniverseRefresh.summary`, which the batch
    path already has and which the single-model `RefreshRun` does not. Built
    here rather than added to `RefreshRun` because the PM's own control reads
    the run log instead of a message, and giving a shared dataclass a second
    presentation is how two screens come to describe one run differently.

    **`notes` is appended, never dropped.** It carries the fund-composition
    and volatility shortfalls and, on an otherwise complete run, the
    securities whose adjustment basis is still undecided -- which is the
    sentence that tells an advisor why a model's analytics are blocked. The
    engine computed it; discarding it at the last step would make this control
    quieter than the screen it returns to.
    """
    from ramos.pipeline import refresh as refresh_pipeline

    total = len(run.securities)
    failed = [o.ticker for o in run.securities if not o.ok]
    stated = (run.message or "").strip()

    if run.status is refresh_pipeline.RefreshStatus.REFUSED:
        head = stated or "The refresh was declined."
    elif run.status is refresh_pipeline.RefreshStatus.NOTHING:
        # A run that called nobody is a fact about the click, and the generic
        # word "nothing" reads as "this model holds no securities".
        head = stated or "There was nothing to refresh for this model."
    elif run.status is refresh_pipeline.RefreshStatus.FAILED:
        head = stated or f"None of the {total} securities could be refreshed."
    elif failed:
        named = ", ".join(failed[:_NAMED])
        more = f" and {len(failed) - _NAMED} more" if len(failed) > _NAMED else ""
        head = (
            f"{total - len(failed)} of {total} securities refreshed; "
            f"{named}{more} unavailable."
        )
    elif run.status is refresh_pipeline.RefreshStatus.PARTIAL:
        # Every price arrived and something else did not -- fund composition,
        # volatility. Named as what it is rather than as a price problem.
        head = (
            f"All {total} securities priced; some other vendor data could not "
            "be refreshed."
        )
    else:
        head = f"{total} of {total} securities refreshed."

    notes = " ".join(note.strip() for note in run.notes if note and note.strip())
    return f"{head} {notes}".strip() if notes else head


__all__ = [
    "NO_MODEL",
    "is_advisor",
    "model_page",
    "models_list",
    "refresh",
]
