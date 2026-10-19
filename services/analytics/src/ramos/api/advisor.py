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
not hold and must not. So eleven of the twenty-one columns cannot move when
this button is pressed, and the page says which claim is which rather
than letting a refreshed price vouch for a six-week-old reference figure. A
control that promised otherwise would be the one dishonesty this screen
exists to avoid.
"""

from __future__ import annotations

from datetime import date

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
from ramos.api import modelorder
from ramos.api.design import esc
from ramos.db.engine import DatabaseNotConfigured, session
from ramos.advisor import disclosure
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
    """The model's Risk Score Range on a card, or which absence this is.

    READ ONLY, AND ON EVERY ADVISOR SURFACE. An advisor sees the range a
    portfolio manager assigned and has no way to change it: there is no input,
    no form and no route that would accept one from this role, and the
    refusal is the middleware's rather than this function's -- `_VIEWER` does
    not carry `PORTFOLIO_WRITE`, so the write is refused before any handler
    runs whether this screen offers a control or not.

    `pipeline.modelrisk`'s displayed figure, which since RC15 is the stored
    range rather than a midpoint resolved from the model's name. The legacy
    1-99 score is never a fallback here for the same reason it is never one on
    the PM list: an advisor comparing rows must not be reading two axes down
    one column.
    """
    from ramos.alignment import modelscale

    label = '<span class="u-sr">Risk Score: </span>'
    if score is None or not getattr(score, "available", False):
        word = "No risk score"
        note = ""
        if score is not None:
            note = (getattr(score, "note", "") or "").strip()
            if score.status is ScoreStatus.RISK_UNAVAILABLE:
                word = "Not classified"
            elif score.status is ScoreStatus.ERROR:
                word = "Score failed"
        return (
            '<span class="model-score is-absent">'
            f'{label}{d.absent(note or "Not available.", word=word)}</span>'
        )
    return (
        '<span class="model-score">'
        f"{label}"
        # `RiskRange.label` decides between `8-10` and `10`, once, for every
        # screen -- see its docstring for why a point range drops the dash.
        f'<span class="u-num">{esc(score.label)}</span>'
        f'<span class="rs-of"> / {modelscale.RANGE_MAX}</span></span>'
    )


def models_list(request: Request) -> str:
    """The advisor's Models landing page: active models, and nothing else.

    No Active/Drafts tabs -- there is one state an advisor may see, and a tab
    strip with one tab is a control that teaches a reader there is another.
    No New model, no archive toggle, no per-row actions.
    """
    # The principal is already resolved; the only parameter this screen reads is
    # the reading order, which is page-local and writes nothing.
    sort_mode = modelorder.parse_mode(request.query_params.get("sort"))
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
        # Ordered for display only, on the rows already fetched. `active_models`
        # itself is untouched, so `opened_model` still authorizes from the same
        # query the list was built from -- the offer and the permission to open
        # stay one call, whatever order the cards are drawn in.
        body = (
            modelorder.control(sort_mode)
            + '<div class="model-list">'
            + "".join(
                _card(m, scores.get(str(m["id"])))
                for m in modelorder.sort_models(models, sort_mode)
            )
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
        return _ticker(row)
    if spec.field == "sector":
        return _sector(row, model_id)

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
        # **A date that has gone by must not read as a schedule.** The master
        # holds `DVD_PAY_DT`, the most recently DECLARED pay date, which is
        # routinely in the past -- measured on the firm's own workbook, eight of
        # twenty-one were. Under a heading that says "Next Pay Date" an advisor
        # sitting with a client reads that as the next payment.
        #
        # The value is reproduced exactly, which is the existing rule and the
        # reason the old date filter was deleted: a valid historical date is
        # data. Only a word is added beside it, and only when the date is
        # genuinely past.
        shown = d.day(value)
        if isinstance(value, date) and value < date.today():
            shown += (
                ' <span class="sheet-past">last declared</span>'
            )
        return shown
    # Unreachable: `Kind` is closed and every member is handled above. Escaped
    # rather than raised, because one unhandled kind must not cost the table.
    return esc(value)


def _ticker(row: modelsheet.Row) -> str:
    """The ticker, as plain text. It is the row's label and nothing else.

    **IT USED TO BE THE FUND LINK AND DELIBERATELY IS NOT ANY MORE.** A
    ticker is an identifier: making the identifier the navigation meant the
    one column a reader scans to FIND a row was also the one that moved them
    off the page, and it put the link in the sticky column where it sat under
    the pointer on every horizontal scroll. The entry point moved one column
    over to GICS Sector, which is the cell that actually has something to say
    about a fund -- see `_sector`.
    """
    return f'<span class="tick">{esc(row.ticker)}</span>'


def _sector(row: modelsheet.Row, model_id: str) -> str:
    """The sector, and for a fund the way into its composition.

    THE SAME RENDERER THE PORTFOLIO MANAGER'S HOLDINGS TAB USES.
    `funds_ui.classification_cell` already decides this exact question --
    an ordinary security shows its sector, a confirmed fund with no vendor
    sector says `Fund` and links, a fund that does carry one shows it and
    links -- so calling it is what keeps the two screens from drifting into
    two answers about one security. A fund's `sector_canonical` is
    `Unclassified` almost by definition, since the vendor taxonomy classifies
    issuers and a fund has none, so in practice an ETF reads `Fund`.

    CLICKABLE IFF RESOLVABLE, unchanged from RC11. `model_id` is passed only
    when `row.opens_composition` is true -- a security something authoritative
    typed AS a fund which is also a position on this model's CURRENT version,
    which is exactly what `pipeline.funds._holds` authorizes the destination
    on. Without a model id `classification_cell` cannot build a href, so the
    gate and the refusal are one decision. The drill-down rechecks all of it
    server-side; this offers navigation and grants nothing.

    ONE CELL, NEVER THE TABLE. `classification_cell` reaches four functions,
    and the guard is the same one `api/views.py::_classification` carries for
    the same call on the same grounds.
    """
    try:
        return funds_ui.classification_cell(
            row.ticker,
            # No role lookup. The firm's product label -- `High Growth` --
            # is not a sector, and this column's heading says GICS Sector.
            # The PM's Holdings tab passes `None` here for its own reasons;
            # this screen passes it because putting a marketing word under a
            # taxonomy heading is the confusion the column exists to avoid.
            role=None,
            sector=row.sector,
            model_id=model_id if row.opens_composition else None,
            asset_type=row.asset_type,
            # The structural verdict this sheet already resolved, handed on
            # rather than recomputed. `row.is_fund` is a vendor type OR a
            # stored composition, so a fund nothing typed -- the firm's own
            # EGG* products -- is offered here on the same evidence the
            # manager's tables use, and an ordinary equity still is not.
            is_fund=row.is_fund,
        )
    except Exception:  # noqa: BLE001
        log.exception("advisor: sector cell failed for %s", row.ticker)
        return d.sector_cell(row.sector, row.ticker)


_NUMERIC = frozenset(
    {
        modelsheet.Kind.MONEY,
        modelsheet.Kind.PERCENT,
        modelsheet.Kind.SIGNED_PERCENT,
        modelsheet.Kind.RATIO,
        modelsheet.Kind.QUANTITY,
    }
)


#: The three columns the live calculator repaints, and the attribute each
#: carries so the script can find it without reading a class or a position.
#: A class is styling and a column index is a contract nobody declared; a
#: `data-` attribute is the only one of the three that says what the cell IS.
_HOOKS = {
    "market_value": "data-market-value",
    "total_shares": "data-total-shares",
    "projected_annual_income": "data-projected-income",
}


def _hook(spec: modelsheet.ColumnSpec) -> str:
    """The calculator's handle on a cell, for the three that depend on it."""
    attribute = _HOOKS.get(spec.field)
    return f" {attribute}" if attribute else ""


def _number(value: float | None) -> str:
    """A number for the script to read back, at full precision.

    Never a formatted string: the script does arithmetic with these, and
    `1,234.56` parses to 1. Absent stays absent -- an empty attribute is what
    the script reads as `null`, so a gap the server drew stays a gap.
    """
    return "" if value is None else repr(float(value))


def _row_data(row: modelsheet.Row) -> str:
    """The three inputs a row's dependent cells are computed from.

    Allocation, last price and annual yield -- none of which the two scenario
    inputs can change. THE ALLOCATION IS PUBLISHED HERE AND NEVER WRITTEN
    BACK: a scenario changes what the book would be worth, never how it is
    divided, and there is no control on this page that could alter it.
    """
    return (
        " data-holding"
        f' data-weight="{esc(_number(row.allocation))}"'
        f' data-price="{esc(_number(row.price))}"'
        f' data-yield="{esc(_number(row.annual_yield))}"'
    )


def _classes(spec: modelsheet.ColumnSpec) -> str:
    """The cell's classes: its section, and `num` when it holds a figure.

    **THE SECTION CLASS IS WHAT MAKES THE BANDS READABLE DOWN THE TABLE.**
    The band strip names four groups across the top and, until this carried
    them into every cell, nothing tied a column in the body back to the group
    it belongs to -- on a table twenty-one columns wide a reader scrolling
    sideways loses the heading and has no way back to it. `spec.group.name`
    rather than `.value`, because the value is a sentence with an ampersand
    and a space in it.

    Written through a helper because the alternative is a conditional carrying
    escaped quotes inside an f-string expression, which is a `SyntaxError` on
    the 3.11 this project declares as its minimum and silently fine on a newer
    interpreter -- a trap this codebase has already been caught by once.
    """
    names = f"sec-{spec.group.name.lower()}"
    if spec.kind in _NUMERIC:
        names += " num"
    return f' class="{names}"'


def _table(sheet: advisor_pipeline.Sheet) -> str:
    """The twenty-one columns, in their order, with the workbook's own bands.

    Two header rows. The first is the band strip -- Description & Allocation,
    Performance, Risk, Distribution -- whose spans are computed from the
    column list in `modelsheet.bands()` rather than written down, so a band
    cannot claim a span the columns do not support. The second is the
    twenty-one headings themselves.

    `scope` is written explicitly on every `<th>` here rather than left to
    `d.table`'s injection, because a spanning band header wants
    `scope="colgroup"` and the injector's default is `scope="col"` -- which
    would tell a screen reader that `Performance` labels one column.

    The ticker is a `<th scope="row">`: it is the row's label, it is what the
    sticky first column keys on, and it is what lets every other cell announce
    as "STX, Last Price, 92.14" rather than as a loose number.
    """
    bands = "".join(
        f'<th scope="colgroup" colspan="{span}" '
        f'class="sheet-band sec-{group.name.lower()}">'
        f"{esc(group.value)}</th>"
        for group, span in modelsheet.bands()
    )
    names = modelsheet.headings(sheet.prior_year)
    columns = "".join(
        f'<th scope="col"{_classes(spec)}>{esc(name)}</th>'
        for spec, name in zip(modelsheet.COLUMNS, names)
    )
    head = f"<tr>{bands}</tr><tr>{columns}</tr>"

    body_rows = []
    for row in sheet.rows:
        cells = []
        for spec in modelsheet.COLUMNS:
            rendered = _cell(row, spec, sheet.model_id)
            if spec.kind is modelsheet.Kind.TICKER:
                # The pinned row label keeps its own opaque background and so
                # takes no section tint -- a translucent sticky cell lets the
                # columns it is meant to cover scroll visibly underneath it.
                cells.append(f'<th scope="row" class="tick">{rendered}</th>')
            else:
                cells.append(
                    f"<td{_classes(spec)}{_hook(spec)}>{rendered}</td>"
                )
        body_rows.append(f"<tr{_row_data(row)}>{''.join(cells)}</tr>")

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
    the twenty-one columns.
    """
    s = sheet.summary

    def cell(
        label: str,
        value: float | None,
        render: Any,
        why: str,
        *,
        note: str = "",
        hook: str = "",
    ) -> str:
        """One figure, or the marked gap and the reason it is one.

        The reason is always about THIS figure. "One or more holdings has no
        Bloomberg beta" and "the master has never been imported" are different
        facts, and a generic "not available" under a weighted total is exactly
        the sentence that makes a partial sum look like a small one.
        """
        shown = render(value) if value is not None else d.absent(why)
        if hook:
            shown = f"<span {hook}>{shown}</span>"
        return d.figure(label, shown, note=note)

    partial = (
        "A weighted total is refused when any holding is missing its figure: "
        "the covered part would describe some of the book while reading as "
        "all of it."
    )

    def income_gap(why: str) -> str:
        """That figure's own rule, and the holdings that actually triggered it.

        The rule on its own is true and unactionable. An advisor sitting with
        a client saw four blank figures and a sentence about weighted totals,
        and could not tell whether the book was wrong, the data was late, or
        Ramos was broken -- which is most of the way to showing no reason at
        all. Naming the holding changes no figure on the sheet; the total
        stays absent, for the same reason it always did.

        CAPPED AT EIGHT WITH THE REMAINDER COUNTED, which is the convention
        this codebase already uses wherever a refusal names its causes. A
        sentence that runs to twenty tickers is one nobody reads beside a
        client.

        Returns `why` untouched when nothing is blocked, because the figure
        can also be absent for a reason that is not a holding at all -- an
        investment amount that could not be resolved, most often -- and
        naming holdings for that would be a confident wrong answer.

        THAT SAFETY IS NOT THIS FUNCTION'S. It holds only because
        `modelsheet.summary_for` leaves `income_blocked_by` empty when the
        cause is book-level; read as a promise made here it is false, and it
        was false for one revision. Every row's income is `None` when the NAV
        is, so the list arrives holding the whole book unless that is checked
        upstream, where the reason is actually known.
        """
        names = s.income_blocked_by
        if not names:
            return why
        shown = ", ".join(names[:8])
        if len(names) > 8:
            shown += f", and {len(names) - 8} more"
        verb = "has" if len(names) == 1 else "have"
        return f"{shown} {verb} no income figure Ramos can quote. {why}"

    cells = [
        _amount_input(s),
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
            income_gap(
                "A holding with no projected income makes the total absent "
                "rather than smaller."
            ),
            hook="data-total-annual",
        ),
        cell(
            "Estimated Monthly Income",
            s.estimated_monthly_income,
            d.money,
            income_gap(
                "It is the annual figure divided by twelve, and that is absent."
            ),
            hook="data-total-monthly",
        ),
        cell(
            "Average Dividend Yield",
            s.average_dividend_yield,
            d.pct,
            income_gap(
                "It is annual income over the investment amount, and one of "
                "those is absent."
            ),
            hook="data-total-yield",
        ),
        _fee_input(s),
        cell(
            "Advisor Fee (Annual)",
            s.advisor_fee_annual,
            d.money,
            "It is the investment amount times the fee, and the amount is "
            "absent.",
            hook="data-fee-annual",
        ),
        cell(
            "Advisor Fee (Monthly)",
            s.advisor_fee_monthly,
            d.money,
            "It is the annual fee divided by twelve, and that is absent.",
            hook="data-fee-monthly",
        ),
        cell(
            "Net Distribution (Monthly)",
            s.net_distribution_monthly,
            d.money,
            # NEVER the negative of the fee. An absent income makes this
            # absent, because that is what subtracting from nothing means --
            # telling a client their distribution is negative when the truth
            # is that Ramos could not total the income would be the worst
            # single sentence this screen could produce.
            income_gap(
                "It is monthly income less the monthly fee, and the income is "
                "absent. It is not the fee on its own."
            ),
            hook="data-net-monthly",
        ),
    ]
    # NO EXPLANATORY PARAGRAPH. This is a sheet an advisor shows a client;
    # the figures name themselves and every absence carries its own reason on
    # the cell it belongs to. A block of prose about what is not shown, and
    # why, is a note to whoever builds this screen next -- it belongs in the
    # source, where it is, and not under a client's nose.
    # **THE BROWSER NEEDS THE SERVER'S FALLBACKS, NOT JUST ITS ARITHMETIC.**
    # `Scenario.of` resolves an unusable amount to the book's own NAV and an
    # unusable fee to the template's rate. A live calculator that mirrors the
    # six formulas but not those two rules paints a 149% fee -- the unit error
    # the cap exists for -- in front of a client, and then silently corrects
    # itself on submit. Published here so one definition drives both.
    fallback = (
        f' data-default-amount="{esc(_number(s.book_investment))}"'
        f' data-default-fee="{esc(repr(float(modelsheet.TEMPLATE_ADVISOR_FEE)))}"'
        f' data-max-fee="{esc(repr(float(modelsheet.MAX_ADVISOR_FEE)))}"'
    )
    # **Two notes, each beside the figures it describes.** Short on purpose --
    # the long paragraph is the firm's own disclosure at the foot of the page,
    # and a client-facing sheet that answers every figure with prose stops
    # being a sheet. Neither note changes a number; both state what the
    # arithmetic above already does. `disclosure.py` holds the wording so the
    # claims and the methodology cannot drift apart in two files.
    notes = (
        '<p class="sheet-method">'
        f"{esc(disclosure.PERFORMANCE_METHODOLOGY_NOTE)}</p>"
        '<p class="sheet-method">'
        f"{esc(disclosure.INCOME_METHODOLOGY_NOTE)}</p>"
    )
    return (
        '<form class="sheet-scenario" method="get" '
        f'action="/models/{esc(sheet.model_id)}" data-scenario{fallback}>'
        + d.figures(cells)
        + '<button type="submit" class="btn sm sheet-scenario-go">Recalculate'
        "</button>"
        + notes
        + "</form>"
    )


#: The two controls, and the ONLY two. Named here so the markup, the
#: JavaScript and the tests agree on one spelling of each.
AMOUNT_FIELD = "investment"
FEE_FIELD = "fee"


def _amount_input(s: modelsheet.Summary) -> str:
    """Investment Amount, as something the advisor may type over.

    **THIS IS A CALCULATOR INPUT AND NOT AN EDIT TO THE MODEL.** It changes
    what this rendering says about what the book would be worth; it changes no
    allocation, writes no version and is never persisted. Reloading returns it
    to the book's own NAV.

    It carries the `nav_source` note unchanged, because a reader moving away
    from an ASSUMED million is doing something different from adjusting a NAV
    Ramos measured from held quantities, and losing that distinction is how an
    illustration comes to be read as a valuation.
    """
    value = "" if s.investment_amount is None else f"{s.investment_amount:.2f}"
    note = "your figure" if s.investment_is_scenario else (
        "" if s.investment_basis == "measured"
        else "assumed, not measured from held quantities"
    )
    field = (
        '<input class="num-in mono-in sheet-in" type="number" step="any" min="0" '
        f'name="{AMOUNT_FIELD}" value="{esc(value)}" '
        'inputmode="decimal" autocomplete="off" '
        'aria-label="Investment amount for this illustration" '
        'data-scenario-amount>'
    )
    return d.figure("Investment Amount", field, note=note)


def _fee_input(s: modelsheet.Summary) -> str:
    """Advisor Fee, as an annual percentage the advisor types.

    **RC13 WITHHELD THIS AND THE REVERSAL IS DELIBERATE.** The old argument
    was that the workbook's 1.49% is the firm's own assumption, which Ramos
    neither writes nor can verify, so quoting it would turn something somebody
    typed into Excel into a figure the application appears to stand behind.
    That was right about QUOTING it. It is answered by making it an INPUT: a
    number the advisor enters in front of a client is theirs, and the value
    the control opens with is a starting point rather than a claim -- see
    `modelsheet.TEMPLATE_ADVISOR_FEE` for exactly where it comes from.

    Shown as a percentage because that is how a fee is spoken and how the
    workbook labels it; the wire value is a fraction, and the conversion
    happens here and in the matching JavaScript and nowhere else.
    """
    percent = f"{s.advisor_fee_rate * 100:.4f}".rstrip("0").rstrip(".")
    field = (
        '<input class="num-in mono-in sheet-in" type="number" step="any" min="0" '
        f'max="{modelsheet.MAX_ADVISOR_FEE * 100:g}" '
        f'name="{FEE_FIELD}" value="{esc(percent)}" '
        'inputmode="decimal" autocomplete="off" '
        'aria-label="Advisor fee, annual percentage" '
        'data-scenario-fee>'
    )
    return d.figure(
        "Advisor Fee (Annual %)",
        f'{field}<span class="sheet-in-unit">%</span>',
        note="your figure" if s.fee_is_scenario else "starting point, not a "
        "Ramos figure",
    )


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
    # **The label names the event this timestamp actually records.** It is the
    # moment Ramos imported (or activated) the master workbook, not the moment
    # Bloomberg recomputed it -- those differ by however long the file sat on
    # the workstation between Refresh All and the upload. The true vendor
    # refresh time is not on this path and reaching it is a schema question,
    # so the honest move is to name what is held rather than to imply what is
    # not. See the Pass 2 report: the real refresh timestamp is a follow-up.
    lines.append(
        '<span class="sheet-prov-k">Bloomberg data imported into Ramos</span> '
        f"{reference}"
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


def _controls(sheet: advisor_pipeline.Sheet) -> str:
    """Refresh and Download Excel: the advisor's two operational controls.

    Both are POSTs and both already carry a CSRF token by the time the reader
    sees them -- `design.page` runs `with_csrf` over the whole assembled
    document, so an ordinary `<form method="post">` needs nothing here.

    The Refresh label says market data because that is what it refreshes. The
    Bloomberg columns are filled by an owner's round trip through a Bloomberg
    workstation, and a button promising to move them would be lying about the
    eight columns it cannot touch.
    """
    model_id = sheet.model_id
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
        + _export_note(sheet)
    )


def _export_note(sheet: advisor_pipeline.Sheet) -> str:
    """Said out loud when the illustration and the workbook would differ.

    **THE DOWNLOAD DOES NOT CARRY THE SCENARIO, AND SILENCE ABOUT THAT WOULD
    BE THE DEFECT.** `pipeline.export.export` builds the client workbook from
    the model's own NAV and leaves the template's own advisor fee exactly
    where it is -- deliberately, because Ramos does not write `U3` and cannot
    verify it. So an advisor who has typed an illustration and then presses
    Download Excel gets a file about the MODEL, not about what is on their
    screen.

    That is the existing architecture's own answer: `export()`'s docstring
    already says the workbook and the screen are not claimed to agree and
    that each says what it is. What was missing was the screen saying it.
    Shown only while a scenario is actually in force, because a sentence that
    is always there is one nobody reads.
    """
    plan = sheet.scenario
    if plan is None or not (plan.investment_is_scenario or plan.fee_is_scenario):
        return ""
    return (
        '<p class="note sheet-export-note">The Excel download carries the '
        "model's own figures. It does not carry the amount or the fee entered "
        "above.</p>"
    )


def model_page(
    model_id: UUID,
    *,
    export_error: str = "",
    refreshed: str = "",
    refresh_note: str = "",
    refresh_error: str = "",
    investment: str = "",
    fee: str = "",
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
                # RAW numbers, resolved ONCE against the real workbook.
                # Resolving here would mean defaulting the amount before the
                # book's own NAV is known, so a reader who typed only a fee
                # would lose it.
                sheet = advisor_pipeline.model_sheet(
                    conn,
                    key,
                    investment=_typed(investment),
                    fee=_fee_fraction(fee),
                )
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
    # **THE READING'S OWN COMMENTARY IS NOT SHOWN HERE, AND THAT IS THE
    # CHANGE.** `workbook.warnings` is written for the person who builds and
    # audits the export: which mnemonics back which columns, that `DVD_PAY_DT`
    # is a most-recently-declared date rather than a forward schedule, when
    # the master was last opened on a Bloomberg machine, that a refresh did
    # not complete. Every sentence is true and every one is implementation
    # provenance. An advisor sits beside a client with this page open.
    #
    # NOTHING IS DELETED. The sentences are still generated by
    # `pipeline.export.read`, still carried on `Sheet.warnings`, still written
    # onto the workbook's `Export Details` tab and still shown to a portfolio
    # manager on the cockpit. Only this screen stops printing them.
    #
    # What the advisor keeps is the part that is about the DATA rather than
    # about the plumbing: the two dated freshness claims in `_provenance`
    # above, and a marked gap on every cell the master does not hold, each
    # carrying its own reason.

    head = d.page_head(
        sheet.model_name,
        sub="Current model &mdash; holdings, allocation and current values.",
        strip=_score(sheet.score),
        actions=_controls(sheet),
    )
    return d.page(
        head
        + _provenance(sheet.provenance)
        + notices
        + _summary(sheet)
        + _table(sheet)
        + _disclosure(),
        title=f"{sheet.model_name} - Model",
        section="models",
        crumb=d.crumbs([("Models", "/models")], sheet.model_name),
        # The live calculator. An EXTERNAL file and never an inline block:
        # the CSP admits `'self'` plus one hashed inline script, the theme
        # bootstrap, and a second would need its own hash in `api/security.py`.
        scripts=("js/advisor.js",),
    )


def _disclosure() -> str:
    """The firm's own Important Disclosures paragraph, on the screen.

    Until now it reached a client only if the advisor downloaded the workbook,
    which made the disclosure a property of the file rather than of the
    presentation. The screen is a presentation too, and this is the same
    paragraph -- `advisor.disclosure` holds it verbatim from the workbook's own
    C33 so the two cannot drift.

    Plain markup on purpose: not a modal, not dismissible, not a tooltip, and
    not inside a `<details>`. A disclosure a reader can close is one that is
    absent for every reader who closed it. It sits last, after the figures it
    qualifies, which is where the workbook puts it too.

    The version strings are stamped beside it so a reader can say which wording
    and which presentation logic they were shown. They identify the SOFTWARE and
    record nothing about any client, any session or anything that was displayed.
    """
    return (
        '<section class="section sheet-disclosure" aria-labelledby="disc-h">'
        f'<h2 id="disc-h" class="sheet-disclosure-h">'
        f"{esc(disclosure.ADVISER_DISCLOSURE_HEADING)}</h2>"
        f'<p class="sheet-disclosure-b">'
        f"{esc(disclosure.ADVISER_PRESENTATION_DISCLOSURE)}</p>"
        '<p class="sheet-disclosure-v">'
        f"Presentation {esc(disclosure.ADVISER_PRESENTATION_VERSION)}"
        f" &middot; disclosure {esc(disclosure.ADVISER_DISCLOSURE_VERSION)}</p>"
        "</section>"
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


def _typed(raw: str) -> float | None:
    """A number a person typed, or nothing.

    Reads the way a person types, not the way a machine writes: commas,
    currency symbols and a trailing percent sign are stripped rather than
    refused. An unparseable entry becomes `None`, which `Scenario.of`
    resolves to the authoritative default -- a page that 500s on a stray
    character would be a worse answer than one that ignores it.
    """
    if raw is None:
        return None
    cleaned = str(raw).strip().replace(",", "").replace("$", "").replace("%", "")
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _fee_fraction(raw: str) -> float | None:
    """The typed annual percentage as a fraction.

    **THE PERCENT-TO-FRACTION CONVERSION LIVES HERE AND IN THE JAVASCRIPT AND
    NOWHERE ELSE.** A fee is spoken and typed as `1.49`; every function from
    `Scenario` down works in fractions. Two places converting is already one
    more than ideal, which is why a test asserts the two agree.
    """
    percent = _typed(raw)
    return None if percent is None else percent / 100.0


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
