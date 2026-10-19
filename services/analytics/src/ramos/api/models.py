"""Models: the list, the selected-model workspace, and the Overview.

Phase 9. This is the front door of the product and the only screen that answers
"which model am I working on". Everything under `/models/{model_id}/...` is the
*existing* Phase 1-8 screen, rendered at a route that already knows the answer.

**Nothing here computes anything.** The Overview reads
`pipeline.analytics.result_payload` and `pipeline.risk.risk_payload` — the same
payloads the Performance and Risk screens render — and quotes them. A second
opinion about volatility on a summary screen is how a figure on the Overview
comes to disagree with the figure one row down in the rail.

**The delegation is explicit, one wrapper per section.** A generic dispatcher was
the obvious first shape and it is wrong here: the screen handlers declare their
query parameters as FastAPI `Query(default=...)` objects, so calling one from
Python without naming every parameter passes the `Query` *object* where the
handler expects a string. Every wrapper below therefore mirrors its target's
signature exactly and lets FastAPI parse the request, which is also what keeps
`/models/{id}/risk?funding=cash` working the way `/risk?funding=cash` always did.

**The workspace grants nothing.** `_open` loads the model through the ordinary
tenant-scoped connection and 404s when the row is not visible, which for another
tenant's id is what row-level security already guaranteed. Only then is the
ambient workspace entered, and it carries a name and an id for the rail to draw.
The route was classified in `platform.routes.ACCESS` and the caller was decided by
the middleware before any of this ran.
"""

from __future__ import annotations

import logging
from typing import Any, Callable
from urllib.parse import quote
from uuid import UUID

from fastapi import (
    APIRouter,
    BackgroundTasks,
    HTTPException,
    Query,
    Request,
)
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ramos.api import design as d
from ramos.api import modelorder
from ramos.api import workspace
from ramos.api.design import esc
from ramos.api.security import require_principal
from ramos.db import portfolios as portfolio_store
from ramos.alignment import modelscale
from ramos.alignment.portfolio import ScoreStatus
from ramos.db.engine import DatabaseNotConfigured, session
from ramos.pipeline import enrichment as enrichment_pipeline
from ramos.pipeline import modelrisk as modelrisk_pipeline
from ramos.portfolio.types import PortfolioStatus

log = logging.getLogger(__name__)

router = APIRouter(tags=["models"])

#: The user-facing word. The database still says `portfolio` and `portfolio_version`
#: because that is the domain model and renaming it would be a migration bought for
#: a label. This constant exists so the presentation word has one definition too.
NOUN = "model"
NOUN_PLURAL = "models"

#: Re-exported from the domain rather than restated. The strings used to be
#: written out here and again twice in `db.portfolios`, which is three places for
#: one two-valued fact.
ACTIVE = PortfolioStatus.ACTIVE.value
DRAFT = PortfolioStatus.DRAFT.value


# ============================================================ the open model


def _load(conn: Any, model_id: str) -> dict | None:
    row = conn.execute(
        """
        SELECT p.name, p.description, p.status, p.is_archived
        FROM portfolio p WHERE p.id = %s
        """,
        (model_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "name": row[0],
        "description": row[1] or "",
        "status": row[2],
        "is_archived": row[3],
    }


def _open(model_id: UUID, section: str) -> workspace.Workspace:
    """Resolve the model in the URL, or refuse.

    The refusal is `404 no such model` for both "does not exist" and "belongs to
    somebody else", because the row-level policy makes the second case
    indistinguishable from the first before this function can tell them apart —
    which is §19's rule and the reason the application is not an oracle for which
    identifiers exist in other workspaces.
    """
    from ramos.pipeline import refresh as refresh_pipeline

    with session() as conn:
        record = _load(conn, str(model_id))
        if record is None:
            raise HTTPException(404, f"no such {NOUN}")
        # Resolved here, on the read that already resolves the name, because the
        # topbar draws it on every workspace page and `design.py` owns no
        # connection. Three indexed queries and no engine — measured below in
        # `test_stats_api`, so a future change that makes this expensive shows up
        # as a failing timing assertion rather than as a slower product.
        try:
            fresh = refresh_pipeline.freshness(conn, str(model_id))
        except Exception:  # noqa: BLE001
            # A freshness read that failed must not 500 the page it decorates.
            # The control renders its `unknown` state, which is the truth: this
            # request does not know how current the data is.
            log.exception("freshness unavailable for %s", model_id)
            fresh = refresh_pipeline.Freshness()

    return workspace.Workspace(
        model_id=str(model_id),
        name=record["name"],
        section=section,
        description=record["description"],
        status=record["status"],
        price_through=fresh.price_through.isoformat() if fresh.price_through else "",
        data_state=fresh.state(),
        refresh_status=fresh.last_status,
        refreshed_at=fresh.last_at.isoformat() if fresh.last_at else "",
        refresh_failed=fresh.last_failed,
        securities=fresh.securities,
    )


def _in_workspace(model_id: UUID, section: str, render: Callable[[], Any]) -> Any:
    """Render one screen with the model ambient.

    `finally` rather than a context manager because the token has to be reset on
    the exact path that raised: a screen that 500s while a workspace is open would
    otherwise leak the workspace into whatever the server handles next on that
    task, and the next page would draw somebody else's model name in the rail.

    The store is read here, before the delegated screen runs, to resolve the name
    the rail draws. Each of those screens handles a database outage itself and
    renders the readable "cannot reach PostgreSQL" page — but this read happens
    first, so without the guard below the same outage produced that page at
    `/analytics` and a bare framework 500 at `/models/{id}/analytics`. Identical
    failure, two different answers, decided by which URL the reader used.
    """
    try:
        ws = _open(model_id, section)
    except DatabaseNotConfigured as exc:
        return HTMLResponse(
            d.database_down(str(exc), title="Models", section_key="models")
        )
    token = workspace.enter(ws)
    try:
        return render()
    finally:
        workspace.leave(token)


#: The workspace wrapper, for the one screen that lives outside this module.
#:
#: `api/funds.py` renders a fund INSIDE a model, so it needs the same ambient
#: workspace every delegated section gets -- the rail block, the breadcrumb and
#: the guaranteed `workspace.leave` on the path that raised. Aliased rather
#: than made public by renaming, because `_in_workspace` has fifteen call sites
#: in this file and a rename that missed one would leave a screen drawing
#: somebody else's model name in the rail.
in_workspace = _in_workspace


def crumb(ws: workspace.Workspace) -> str:
    """`Models / <name> / <section>` in the topbar."""
    item = workspace.item(ws.section)
    trail = [("Models", "/models")]
    if item is not None and item.suffix:
        trail.append((ws.name, workspace.href(ws.model_id, "")))
        return d.crumbs(trail, item.label)
    return d.crumbs(trail, ws.name)


# ============================================================ the list


def _meta_line(row: dict) -> str:
    """The scannable second line of a model row.

    Mono, because every value in it is a measurement or a date, and the mono
    column is what lets the eye compare "8 holdings" against "31 holdings" down a
    list without reading either word.
    """
    parts = [
        f'{d.count(row["holdings"])} holdings',
        esc(d.policy_label(row["rebalance_policy"])),
        f'v{row["version_no"] or 1}',
        f'Updated {d.when(row["updated_at"])}',
    ]
    if row.get("is_archived"):
        parts.append("Archived")
    # A literal space either side of the separator. Abutting inline elements get
    # no whitespace synthesized into the accessible name, so without these the
    # whole row announced as "8 holdingsQuarterlyv1Updated 19 Aug".
    joined = ' <span class="u-sep" aria-hidden="true"></span> '.join(
        f"<span>{p}</span>" for p in parts
    )
    return f'<span class="model-meta">{joined}</span>'


def _actions(row: dict) -> str:
    """The retire/restore/destroy controls for one row.

    Outside the anchor, and it has to be: a `<button>` cannot be nested inside an
    `<a>`, so the row's link and the row's actions are siblings rather than one
    element. The anchor keeps its markup and its single tab stop untouched.

    Unequal on purpose. Archive is one click on any row and is reversible.
    Delete appears only once a model is already archived, so destroying one is
    always two deliberate steps -- and even then it goes to a confirmation page
    rather than doing it.

    Always visible rather than revealed on hover. A hover-only control is absent
    on a touch screen and invisible to a keyboard user until it takes focus, and
    "where did the button go" is a worse problem than a slightly busier row.
    """
    model_id = esc(row["id"])
    name = esc(row["name"])
    if not row.get("is_archived"):
        return (
            f'<form class="model-actions" method="post" '
            f'action="/models/{model_id}/archive">'
            f'<button type="submit" class="btn sm ghost" '
            f'title="Hide {name} from this list. Nothing is deleted.">'
            f"Archive</button></form>"
        )
    return (
        f'<div class="model-actions">'
        f'<form method="post" action="/models/{model_id}/restore">'
        f'<button type="submit" class="btn sm ghost" '
        f'title="Bring {name} back into the list.">Restore</button></form>'
        # A link, not a form: it opens the confirmation page, which is a
        # navigation. The destructive POST lives on that page behind a button
        # that says what it will do.
        f'<a class="btn sm danger" href="/models/{model_id}/delete" '
        f'title="Permanently delete {name}.">Delete</a>'
        f"</div>"
    )


def _score_line(score: Any) -> str:
    """The model's PM-assigned Risk Score Range, or why there is none.

    ONE source, from `pipeline.modelrisk`, which is the same call the model
    page and the advisor's own list make -- there is no second lookup here and
    no arithmetic in this module. The legacy 1-99 figure is deliberately never
    a fallback: a reader comparing rows must not be reading two different axes
    down one column, which is precisely what removing that card from the model
    page was for.

    **The range renders as the range.** `8-10 / 32`, and a single-point range
    as `10 / 32`, both decided once by `RiskRange.label` so this screen, the
    cockpit and the advisor sheet cannot disagree about which form to use.

    An absence says which absence it is, and since RC15 there is a new one
    worth naming precisely: `Not classified` means no portfolio manager has
    set a range yet, which is an ordinary state for a new model and a
    different fact from a fault.
    """
    # The figure is otherwise unlabelled: every other cell on the row says what
    # it is in its own text ("8 holdings", "Quarterly"), and a bare "8-10 / 32"
    # does not. There is no column header on this screen to lean on, so the
    # label travels with the value. Colon and trailing space for the reason
    # `design.absent` gives for its own: without a separator it is announced as
    # one word.
    label = '<span class="u-sr">Risk Score: </span>'
    if score is None or not getattr(score, "available", False):
        note = (
            (score.note or "").strip()
            if score is not None
            else "This model could not be read."
        )
        word = "No risk score"
        if score is not None:
            if score.status is ScoreStatus.RISK_UNAVAILABLE:
                # The ordinary state of a model nobody has classified yet, and
                # it must not read as a failure -- a PM seeing "Score failed"
                # on a model they have simply not got to would go looking for
                # a fault that is not there.
                word = "Not classified"
            elif score.status is ScoreStatus.ERROR:
                # A fault, not a property of the model. Named differently so a
                # regression does not read as ordinary missing data.
                word = "Score failed"
        # `word` rather than the default dash: a dash in this column reads as
        # "nothing here", and the whole point is to say WHICH absence this is.
        # The reason travels as the described node, so it reaches a keyboard
        # and a screen reader rather than only a hovering mouse.
        return (
            '<span class="model-score is-absent">'
            f'{label}{d.absent(note or "Not available.", word=word)}</span>'
        )
    return (
        '<span class="model-score">'
        f"{label}"
        f'<span class="u-num">{esc(score.label)}</span>'
        f'<span class="rs-of"> / {modelscale.RANGE_MAX}</span></span>'
    )


def _row(row: dict, score: Any = None) -> str:
    """One model, as a link, beside its actions.

    An anchor rather than a table row with `data-href`: the job of this screen is
    "find one and open it", so the whole row is the target, it is one tab stop, and
    it works with scripting off. The seven-column table this replaced was built for
    comparing models against each other, which is not what anybody does here.

    The anchor is now wrapped, because interactive content cannot nest inside it
    and the row needed a button. The wrapper carries the separator that
    `.model-row + .model-row` used to; the anchor itself is unchanged.
    """
    description = (
        f'<span class="model-desc">{esc(row["description"])}</span>'
        if row.get("description")
        else ""
    )
    return (
        f'<div class="model-item">'
        f'<a class="model-row" href="/models/{esc(row["id"])}">'
        f'<span class="model-main">'
        f'<span class="model-name">{esc(row["name"])}</span> {description}'
        f"</span> "
        # The trailing space is load-bearing, not formatting. Abutting inline
        # elements get no whitespace synthesized into the accessible name, so
        # without it the row announces as "...Moderate High Growth & Income8
        # holdings" -- and "/ 32" running into "8 holdings" makes two numbers
        # one token. `_meta_line`'s own docstring records this hazard for its
        # internal joins; this is the same hazard one boundary over. Visually
        # inert: these are flex children with their own gap.
        f"{_score_line(score)} "
        f"{_meta_line(row)}"
        f'{d.icon("chevron-right", cls="model-go")}'
        f"</a>"
        f"{_actions(row)}"
        f"</div>"
    )


def _tabs(
    current: str, *, archived: bool, counts: dict[str, int], sort: str = ""
) -> str:
    """Active / Drafts.

    Two states, because two is what the domain has. `aria-current="true"` rather
    than `"page"`: these change which models the list shows, not which page you are
    on, and `"true"` is both the honest value and the one the existing `.segmented`
    styling already keys on — so this introduces no new active-state convention.
    Archived is a filter rather than a third tab, exactly as it was before Phase 9.
    """
    # The sort travels with the tab, or moving between Active and Drafts would
    # silently drop a reading order the user chose. Same reason the archived
    # filter has always been carried here.
    #
    # `esc` is not decoration. This value reaches an `href` attribute, and the
    # caller is a query parameter: `?sort="><img src=x>` would otherwise break
    # out of the attribute on an authenticated page. The caller passes a parsed
    # enum value, so this is the second of two independent refusals rather than
    # the only one.
    suffix = ("&archived=1" if archived else "") + (
        f"&sort={esc(sort)}" if sort else ""
    )

    def tab(key: str, label: str) -> str:
        on = ' aria-current="true"' if key == current else ""
        return (
            f'<a class="seg-item" href="/models?status={key}{suffix}"{on}>'
            f'{esc(label)} <span class="seg-count">{counts.get(key, 0)}</span></a>'
        )

    return (
        f'<nav class="segmented" aria-label="Model state">'
        f'{tab(ACTIVE, "Active")}{tab(DRAFT, "Drafts")}</nav>'
    )


@router.get("/models", response_class=HTMLResponse)
def models_index(
    request: Request,
    status: str = Query(default=ACTIVE),
    archived: int = Query(default=0),
    sort: str = Query(default=""),
    export_error: str = Query(default=""),
    done: str = Query(default=""),
    error: str = Query(default=""),
) -> str:
    """The Models landing page.

    Deliberately thinner than the dashboard it replaces. No risk metric, no
    analytics module, no data-spine diagnostic: the deeper sections exist precisely
    so this screen does not have to carry them, and a list whose every row is a
    small dashboard is slower to choose from, not faster.

    An ADVISOR gets a different screen entirely -- active models only, no
    lifecycle tabs and no management controls -- and the branch is here rather
    than threaded through `_row`, `_actions` and `_tabs` so that nothing below
    this line changed for a portfolio manager. The imports are local for the
    same reason `_open`'s is: `api/advisor.py` reads this module's own
    helpers, and a module-level import either way round is a cycle.
    """
    principal = require_principal(request)
    from ramos.api import advisor as advisor_ui

    if advisor_ui.is_advisor(principal):
        # The lifecycle query parameters are not merely ignored here -- the
        # advisor's list is built by `pipeline.advisor.active_models`, whose
        # `WHERE` excludes drafts and archived models in the DATABASE. So
        # `?status=draft` does not filter a set that contained them; it names
        # a set that was never read.
        return advisor_ui.models_list(request)

    if status not in (ACTIVE, DRAFT):
        status = ACTIVE
    include_archived = bool(archived)
    # Page-local and nothing else: a query parameter, defaulting to Firm Order
    # on every fresh load. Nothing is written, nothing is remembered per user,
    # and an unreadable value is the default rather than a refusal.
    sort_mode = modelorder.parse_mode(sort)

    try:
        with session() as conn:
            rows = portfolio_store.list_portfolios(
                conn, include_archived=include_archived
            )
    except DatabaseNotConfigured as exc:
        return d.database_down(str(exc), title="Models", section_key="models")

    # The Ramos Portfolio Risk Score for every row that will be drawn, in ONE
    # pass, inside the connection already open. `scores_for` is the same
    # computation the model page uses and deliberately skips Phase 2's payload,
    # which cannot affect the score under calibration 2.0.0 -- see its docstring.
    # Scored here rather than inside `_row` so the query count does not depend
    # on how many rows the template happens to render.
    shown_ids = [
        str(r["id"])
        for r in rows
        if r["status"] == status
    ]
    scores: dict[str, Any] = {}
    if shown_ids:
        try:
            with session() as conn:
                scores = modelrisk_pipeline.scores_for(conn, shown_ids)
        except DatabaseNotConfigured:
            scores = {}
        except Exception:  # noqa: BLE001 - a list must render without its scores
            # The page is "find one and open it" first. Losing the score column
            # costs a column; losing the page costs the only route into every
            # model. Each row then renders its own absence with a reason.
            #
            # An ERRORED score per row, not an empty map. `scores = {}` makes
            # every cell fall to `score is None`, which `_score_line` labels
            # "No risk score" -- the same words an unassigned book gets. A
            # broken scoring subsystem would then be indistinguishable, on the
            # page, from a workspace whose models are simply not one of the
            # five. Now it says "Score failed" and says why.
            log.exception("models: the risk scores could not be computed")
            scores = {
                str(pid): modelrisk_pipeline.ModelScore(
                    status=ScoreStatus.ERROR,
                    note=(
                        "The risk scores could not be read for this page. "
                        "That is a fault to investigate, not a property of "
                        "these models."
                    ),
                )
                for pid in shown_ids
            }

    counts = {
        ACTIVE: sum(1 for r in rows if r["status"] == ACTIVE),
        DRAFT: sum(1 for r in rows if r["status"] == DRAFT),
    }
    # The ONLY reordering in this feature, and it is the last thing done to the
    # rows before they are drawn. `rows` itself is untouched, so the counts
    # above and the score pass before it are unaffected, and no collection any
    # engine, export or API consumer reads has moved.
    shown = modelorder.sort_models(
        [r for r in rows if r["status"] == status], sort_mode
    )

    # The batch export, beside the models it covers rather than inside any one
    # of them. Offered only when there is more than one active model: with one,
    # it produces a comparison sheet comparing a model to nothing, and the
    # button next to it in that model's own workspace already does the job.
    #
    # A form rather than a link, for the same reason the single-model control
    # became one: this refreshes market data. And the count is in the label
    # because the one thing this screen can honestly promise before starting is
    # how many models are involved — a per-step progress report would need a job
    # runner this application deliberately does not have, so the button states
    # what it knows and then says "Refreshing…" while it works.
    active_count = counts.get(ACTIVE, 0)
    batch_button = ""
    if active_count > 1:
        batch_button = (
            '<form class="batch-export" method="post" data-export '
            'action="/models/export-all.xlsx">'
            '<button type="submit" class="btn" '
            'data-pending-label="Refreshing…" '
            'title="Refresh the market data every active model needs, once, '
            'then download all of them in one workbook">'
            f'{d.icon("download")}<span class="btn-label">'
            f"Download all {active_count} active</span></button>"
            # A success is a file download: nothing navigates, so there is no
            # page change to announce. `app.js` writes progress in here, and a
            # refusal redirects to this screen's own alert callout.
            '<span class="u-sr" role="status" data-export-status></span>'
            "</form>"
        )

    new_button = (
        '<a class="btn primary" href="/models/new">'
        f'{d.icon("plus")}New model</a>'
    )
    # The PARSED value, never the raw parameter: a closed enum is the only thing
    # that reaches a link here, so a hand-edited `?sort=` cannot be reflected
    # into the page. Empty when the reader never chose one, which keeps the
    # default's URLs clean.
    keep_sort_value = sort_mode.value if sort else ""
    keep_sort = f"&sort={keep_sort_value}" if keep_sort_value else ""
    archive_toggle = (
        f'<a class="btn sm" href="/models?status={status}{keep_sort}">'
        "Hide archived</a>"
        if include_archived
        else f'<a class="btn sm" href="/models?status={status}&archived=1'
        f'{keep_sort}">Show archived</a>'
    )

    if shown:
        body = (
            '<div class="model-list">'
            + "".join(_row(r, scores.get(str(r["id"]))) for r in shown)
            + "</div>"
        )
    elif status == DRAFT:
        body = d.empty(
            "No drafts",
            "<p>A model starts as a draft when you build one here, and becomes "
            "active when you say so. Nothing is a draft until somebody makes it "
            "one.</p>",
            actions=new_button,
        )
    else:
        body = d.empty(
            "No active models",
            "<p>Build one, or activate a draft. A model is a set of holdings and "
            "the policy that keeps them there; everything the platform measures "
            "is measured against one.</p>",
            actions=new_button,
        )

    head = d.page_head(
        "Models",
        sub="Portfolio models in this workspace.",
        actions=batch_button + new_button,
    )
    # A refused batch export lands back here with its reason, rather than
    # replacing the application with FastAPI's JSON body. `alert=True` gives it
    # `role="alert"`, so it is announced rather than merely rendered — this
    # screen is reached by redirect after a download the user was waiting for,
    # and the absence of a file is not self-explanatory.
    refusal = (
        d.callout(esc(export_error), tone="crit", icon_name="alert", alert=True)
        if export_error
        else ""
    )
    # Archive, restore and delete all land back here. `alert=True` on the
    # failure for the same reason the export refusal has it: the user is
    # returning from an action they asked for, and the absence of a change is not
    # self-explanatory.
    if error:
        refusal += d.callout(esc(error), tone="crit", icon_name="alert", alert=True)
    elif done:
        refusal += d.callout(esc(done), icon_name="check")
    sort_extra: list[tuple[str, str]] = [("status", status)]
    if include_archived:
        sort_extra.append(("archived", "1"))
    controls = (
        '<div class="model-controls">'
        f"{_tabs(status, archived=include_archived, counts=counts, sort=keep_sort_value)}"
        f"{modelorder.control(sort_mode, sort_extra)}"
        f'<div class="actions">{archive_toggle}</div>'
        "</div>"
    )
    return d.page(
        head + refusal + controls + body,
        title="Models",
        section="models",
        crumb=d.crumbs([], "Models"),
    )


# ============================================================ create


@router.get("/models/new", response_class=HTMLResponse)
def new_model() -> str:
    """The builder, on a blank model.

    Delegates to Phase 1's `views.new_portfolio` unchanged. `/portfolios/new` is
    still served and still works — the builder's own form posts to whichever of the
    two the reader arrived through, so a bookmarked old URL keeps behaving.
    """
    from ramos.api import views

    return views.new_portfolio()


@router.post("/models/new")
async def create_model(request: Request, background: BackgroundTasks) -> Any:
    from ramos.api import views

    # Forwarded, not re-scheduled: `views.create_portfolio` schedules the
    # enrichment sync itself, and doing it here as well would write the workbook
    # twice for one click.
    return await views.create_portfolio(request, background)


# ============================================================ status


@router.post("/models/{model_id}/status")
async def set_status(
    model_id: UUID, request: Request, background: BackgroundTasks
) -> RedirectResponse:
    """Activate a model, or move it back to drafts.

    The only write on the lifecycle axis, and the only reason `status` is a column
    rather than a guess. It writes one field: no version is created, no `is_current`
    flag moves, and no stored analytical result is invalidated — status is not an
    input to any of them, so nothing recomputes and no `config_hash` changes.
    """
    require_principal(request)
    form = await request.form()
    wanted = str(form.get("status") or "").strip()
    if wanted not in (ACTIVE, DRAFT):
        raise HTTPException(400, "unknown status")
    with session() as conn:  # DatabaseNotConfigured here is a 500, and correctly:
        if _load(conn, str(model_id)) is None:
            raise HTTPException(404, f"no such {NOUN}")
        portfolio_store.set_status(conn, str(model_id), wanted)
    # Activating a draft adds every one of its holdings to the enrichment
    # universe, and moving a model back to drafts removes them unless another
    # active model holds them. This is the single most load-bearing of the eleven
    # triggers, because it is the only one that changes the universe without
    # changing any holding.
    enrichment_pipeline.schedule_sync(background)
    return RedirectResponse(f"/models/{model_id}", status_code=303)


# ==================================================== archive, restore, delete


def _back(message: str = "", *, ok: bool = True, archived: bool = False) -> str:
    """Where every one of these actions returns to, with its outcome.

    Back to the list rather than to the model: three of the four actions here
    remove the model from the list the user was looking at, and returning them to
    a page about a model they just retired is the wrong place to be.
    """
    where = "/models?archived=1" if archived else "/models"
    if not message:
        return where
    key = "done" if ok else "error"
    # `?` or `&` depending on whether the base already carries a query. Getting
    # this wrong produces `/models&done=…`, which is a path, not a parameter --
    # the message vanishes and the list renders as though nothing happened.
    join = "&" if "?" in where else "?"
    return f"{where}{join}{key}={quote(message)}"


@router.post("/models/{model_id}/archive")
def archive_model(model_id: UUID, request: Request) -> RedirectResponse:
    """Retire a model from the list. Reversible, and destroys nothing.

    One field. No version is created, no stored analytical result is invalidated,
    and no `config_hash` moves -- `is_archived` is not an input to any engine. The
    enrichment universe is *not* resynchronised either, and that is deliberate:
    `db.enrichment.active_universe` filters on `NOT p.is_archived` itself, so it
    recomputes the right answer the next time anything asks, and a sync scheduled
    from here would be a second opinion about a query.
    """
    require_principal(request)
    with session() as conn:
        row = _load(conn, str(model_id))
        if row is None:
            raise HTTPException(404, f"no such {NOUN}")
        if row.get("is_archived"):
            return RedirectResponse(
                _back(f"{row['name']} was already archived.", archived=True),
                status_code=303,
            )
        portfolio_store.set_archived(conn, str(model_id), True)
    return RedirectResponse(
        _back(
            f"{row['name']} is archived. It keeps every version, snapshot and "
            "report, and Restore brings it back."
        ),
        status_code=303,
    )


@router.post("/models/{model_id}/restore")
def restore_model(model_id: UUID, request: Request) -> RedirectResponse:
    """Bring an archived model back into the list."""
    require_principal(request)
    with session() as conn:
        row = _load(conn, str(model_id))
        if row is None:
            raise HTTPException(404, f"no such {NOUN}")
        portfolio_store.set_archived(conn, str(model_id), False)
    return RedirectResponse(
        _back(f"{row['name']} is back in the list."), status_code=303
    )


def _impact_list(impact: dict) -> str:
    """What a delete destroys and what it detaches, as two plain lists.

    Counted, because a count is what makes the decision. "This will delete some
    analysis" is a sentence people click through; "this will delete 124 analysis
    snapshots" is one they read.
    """
    #: The one label whose singular is not the plural minus an `s`.
    #:
    #: A map rather than a rule, because the rule that covers "entries" also
    #: mangles a word nobody has added yet, and a confirmation screen reading
    #: "1 activity entrie" undercuts the seriousness of everything around it.
    irregular = {"activity entries": "activity entry"}

    def one(label: str) -> str:
        # Written out rather than as a conditional expression: the compact form
        # binds as `(get() or label[:-1]) if endswith else label`, which is
        # correct and is the kind of correct that a later edit breaks silently.
        if label in irregular:
            return irregular[label]
        if label.endswith("s"):
            return label[:-1]
        return label

    def items(rows) -> str:
        return "".join(
            f"<li><b>{d.count(n)}</b> {esc(label if n != 1 else one(label))}</li>"
            for label, n in rows
        )

    out = ""
    if impact["destroyed"]:
        out += (
            "<p>Permanently destroyed:</p>"
            f'<ul class="doc-list">{items(impact["destroyed"])}</ul>'
        )
    if impact["detached"]:
        out += (
            "<p>Kept, but no longer linked to any model — the figures inside "
            "them do not change:</p>"
            f'<ul class="doc-list">{items(impact["detached"])}</ul>'
        )
    if not out:
        out = "<p>This model has no versions, snapshots or reports yet.</p>"
    return out


@router.get("/models/{model_id}/delete", response_class=HTMLResponse)
def confirm_delete(model_id: UUID, request: Request) -> Response:
    """The confirmation, as a page rather than a dialog.

    A real page, for the reason every screen here is: this application works with
    scripting off, and `onsubmit="return confirm(…)"` guards a destructive action
    only for the people who have JavaScript. It is also the only place with room
    to say what will happen, which a dialog title does not have.

    Reached only from an archived row, so somebody arriving here has already
    retired the model once.
    """
    require_principal(request)
    try:
        with session() as conn:
            row = _load(conn, str(model_id))
            if row is None:
                raise HTTPException(404, f"no such {NOUN}")
            impact = portfolio_store.deletion_impact(conn, str(model_id))
    except DatabaseNotConfigured as exc:
        return d.database_down(str(exc), title="Models", section_key="models")

    name = esc(row["name"])
    body = d.page_head(
        f"Delete {name}?",
        sub="This cannot be undone. There is no recycle bin and no backup.",
    )
    body += d.section(
        _impact_list(impact)
        + '<p class="note">Archiving is the reversible option and this model is '
        "already archived — it is out of the list and out of every batch export, "
        "and it will stay that way without deleting anything.</p>"
        '<div class="actions">'
        f'<form method="post" action="/models/{model_id}/delete">'
        f'<button type="submit" class="btn danger">Permanently delete {name}'
        "</button></form>"
        '<a class="btn" href="/models?archived=1">Keep it</a>'
        "</div>",
        heading="What this removes",
    )
    return HTMLResponse(
        d.page(body, title=f"Delete {row['name']} / Ramos", section="models")
    )


@router.post("/models/{model_id}/delete")
def delete_model(
    model_id: UUID, request: Request, background: BackgroundTasks
) -> RedirectResponse:
    """Destroy a model and everything the database cascades from it.

    Refuses a model that is not archived. Not belt-and-braces: the two-step is
    the design, and a route that accepted any id would make the whole
    archive-first arrangement a suggestion the screen makes rather than a rule the
    application keeps. Somebody who posts here directly gets the same answer as
    somebody who clicks.
    """
    require_principal(request)
    with session() as conn:
        row = _load(conn, str(model_id))
        if row is None:
            raise HTTPException(404, f"no such {NOUN}")
        if not row.get("is_archived"):
            return RedirectResponse(
                _back(
                    f"{row['name']} is not archived. Archive it first — deleting "
                    "a model is deliberately two steps.",
                    ok=False,
                ),
                status_code=303,
            )
        name = row["name"]
        portfolio_store.delete_portfolio(conn, str(model_id))
    # The holdings of a deleted model leave the enrichment universe unless another
    # active model holds them, and unlike archiving there is no query that will
    # notice on its own -- `active_universe` recomputes from what exists, and this
    # no longer exists. The workbook it writes is rebuilt from that, so the sync
    # is what keeps the master workbook from carrying rows for a model nobody has.
    enrichment_pipeline.schedule_sync(background)
    return RedirectResponse(
        _back(f"{name} is deleted."), status_code=303
    )


# ============================================================ the overview


#: The four figures the Overview quotes, each as (label, payload family, metric key).
#:
#: Written out rather than guessed. The first version of this screen read
#: `payload["metrics"]["cagr"]` and checked `status == "ok"`, and every one of
#: those three names was wrong: `result_payload` has no top-level `metrics` key
#: (families are `returns`, `risk`, `drawdown`, `risk_adjusted`), the metric is
#: `annualized_return`, and `MetricStatus` says `available`, never `ok`. Three
#: mismatches that each rendered as a dash, so the screen reported "no data" about
#: a book with nineteen years of it and looked exactly like the honest case.
def _shortcuts(model_id: str) -> str:
    """Four ways further in, named by what they answer.

    Not a card grid of every section — the rail already lists all fourteen. These
    are the four questions an Overview is read to start answering.
    """
    # The label comes from the nav model, not from a second list here. Restating it
    # is how a shortcut ends up saying "Performance" while the row it points at
    # says "Analytics".
    rows = [
        ("holdings", "What the model holds, and at what weight."),
        ("analytics", "What it did, over its own history."),
        ("risk", "Where the risk sits, and what drives it."),
        ("reports", "A figure fixed in time, quotable later."),
    ]
    out = []
    for key, why in rows:
        item = workspace.item(key)
        if item is None:
            continue
        label = item.label
        out.append(
            f'<a class="link-row" href="{workspace.href(model_id, item.suffix)}">'
            f'{d.icon(item.icon)}<span class="link-main">'
            f'<b>{esc(label)}</b><span>{esc(why)}</span></span>'
            f'{d.icon("chevron-right", cls="go")}</a>'
        )
    return f'<div class="link-rows">{"".join(out)}</div>'


@router.get("/models/{model_id}", response_class=HTMLResponse)
def model_overview(
    model_id: UUID,
    request: Request,
    assumption: str = Query(default=""),
    metric: str = Query(default=""),
    export_error: str = Query(default=""),
    refreshed: str = Query(default=""),
    refresh_note: str = Query(default=""),
    refresh_error: str = Query(default=""),
    investment: str = Query(default=""),
    fee: str = Query(default=""),
) -> str:
    """One model, as a cockpit.

    The two query parameters are selections, not access: `assumption` picks the
    risk model's estimation window and `metric` picks the holdings panel's
    contextual column. Both fall back to a documented default rather than
    raising, because they arrive from a hand-editable query string, and neither
    can widen what the caller may see -- the model was resolved through the
    ordinary tenant-scoped connection before either was read.

    An ADVISOR gets the read-only model-construction sheet instead of the
    cockpit, and does not enter the workspace at all -- so the fifteen-row
    analytical rail is never drawn for them. `assumption` and `metric` are
    cockpit selections and mean nothing on that screen; they are not forwarded
    rather than being accepted and ignored.
    """
    principal = require_principal(request)
    from ramos.api import advisor as advisor_ui

    if advisor_ui.is_advisor(principal):
        return advisor_ui.model_page(
            model_id,
            export_error=export_error,
            refreshed=refreshed,
            refresh_note=refresh_note,
            refresh_error=refresh_error,
            # The advisor's two scenario inputs. Query parameters, so the
            # sheet works with scripting off and a particular illustration is
            # a link somebody can send. They reach no writer.
            investment=investment,
            fee=fee,
        )

    try:
        ws = _open(model_id, "overview")
    except DatabaseNotConfigured as exc:
        return d.database_down(str(exc), title="Models", section_key="models")
    token = workspace.enter(ws)
    try:
        from ramos.api import cockpit as cockpit_screen
        from ramos.config import settings
        from ramos.pipeline import cockpit as cockpit_pipeline

        with session() as conn:
            model = cockpit_pipeline.build(
                conn,
                str(model_id),
                assumption_key=assumption,
                column_key=metric,
            )
        if not model.found:
            raise HTTPException(404, f"no such {NOUN}")
        page = cockpit_screen.render(
            model, ws, trading_days=settings.conventions.trading_days_per_year
        )
        if not export_error:
            return page
        # A refused export redirects here rather than replacing the application
        # with a JSON body. The callout is injected after the fact because the
        # cockpit renderer owns its own document, and threading a parameter for
        # this through it would put a route's error handling inside a screen that
        # has nothing else to do with exporting.
        notice = d.callout(
            esc(export_error), tone="crit", icon_name="alert", alert=True
        )
        # `id="main"` rather than a class: `design.page()` emits the landmark as
        # `class="content"` or `class="content document"` depending on chrome,
        # and the id is the part that does not vary. Injecting inside the
        # landmark is what puts the alert where a screen reader jumping to main
        # content will meet it first.
        marker = 'id="main">'
        at = page.find(marker)
        if at < 0:
            return page
        at += len(marker)
        return page[:at] + notice + page[at:]
    finally:
        workspace.leave(token)


# ============================================================ the sections
#
# One wrapper per section. Each one mirrors its target's signature so FastAPI
# parses the request, then forwards. The `portfolio` argument is the path id: this
# is the whole point of the workspace — a screen is told which model it is about
# instead of asking again.


@router.get("/models/{model_id}/holdings", response_class=HTMLResponse)
def ws_holdings(model_id: UUID, version: int | None = None) -> str:
    from ramos.api import views

    return _in_workspace(
        model_id, "holdings", lambda: views.edit_portfolio(model_id, version)
    )


@router.get("/models/{model_id}/analytics", response_class=HTMLResponse)
def ws_analytics(
    model_id: UUID,
    version: int | None = None,
    window: str = Query(default=""),
) -> str:
    from ramos.api import analytics

    return _in_workspace(
        model_id,
        "analytics",
        lambda: analytics.analytics_screen(
            portfolio=str(model_id), version=version, window=window
        ),
    )


@router.get("/models/{model_id}/benchmarks", response_class=HTMLResponse)
def ws_benchmarks(
    model_id: UUID,
    benchmark: str = Query(default="sp500"),
    window: str = Query(default=""),
) -> str:
    from ramos.api import comparison

    return _in_workspace(
        model_id,
        "benchmarks",
        lambda: comparison.benchmarks_screen(
            portfolio=str(model_id), benchmark=benchmark, window=window
        ),
    )


@router.get("/models/{model_id}/risk", response_class=HTMLResponse)
def ws_risk(
    model_id: UUID, request: Request, funding: str = Query(default="cash")
) -> Response:
    from ramos.api import risk

    return _in_workspace(
        model_id,
        "risk",
        lambda: risk.risk_screen(request, portfolio=str(model_id), funding=funding),
    )


@router.get("/models/{model_id}/options", response_class=HTMLResponse)
def ws_options(
    model_id: UUID, request: Request, error: str = "", done: str = ""
) -> Response:
    from ramos.api import options

    return _in_workspace(
        model_id,
        "options",
        lambda: options.options_screen(
            request, portfolio=str(model_id), error=error, done=done
        ),
    )


@router.get("/models/{model_id}/alignment", response_class=HTMLResponse)
def ws_alignment(model_id: UUID) -> Response:
    from ramos.api import alignment

    return _in_workspace(
        model_id,
        "alignment",
        lambda: alignment.alignment_screen(portfolio=str(model_id)),
    )


@router.get("/models/{model_id}/scenarios", response_class=HTMLResponse)
def ws_scenarios(
    model_id: UUID,
    request: Request,
    mode: str = Query(default="historical"),
    scenario: str | None = Query(default=None),
    # DECLARED AND FORWARDED, and leaving it out was a real defect rather than a
    # tidy omission. `scenarios_screen` declares `benchmark: list[str] =
    # Query(default_factory=list)`, so a wrapper that does not pass it hands the
    # screen that **`Query` object itself** as the value -- and it reaches
    # `pipeline.scenarios.replay_comparison`, whose first act is to iterate it.
    # `TypeError: 'Query' object is not iterable`, caught by the screen's own
    # additive-comparison guard, rendered as "The comparison could not be built
    # (TypeError)". Every request to this route, for every model, every scenario
    # and every benchmark selection; the legacy `/scenarios` path was unaffected
    # because FastAPI parses the parameter there.
    #
    # This is the hazard the module docstring already names -- "calling one
    # without naming every parameter passes the `Query` *object* where a string
    # is expected" -- and the reason each wrapper mirrors its target's signature
    # rather than a generic dispatcher forwarding **kwargs.
    # RC16.1: which of the two historical questions is being asked. Declared
    # and forwarded for exactly the reason the paragraph above gives -- a
    # parameter this wrapper does not name reaches the screen as the `Query`
    # object rather than as a string, so inside a workspace the method control
    # would have selected nothing and every link would have answered on the
    # default.
    method: str | None = Query(default=None),
    benchmark: list[str] = Query(default_factory=list),
) -> Response:
    from ramos.api import scenarios

    return _in_workspace(
        model_id,
        "scenarios",
        lambda: scenarios.scenarios_screen(
            request,
            portfolio=str(model_id),
            mode=mode,
            scenario=scenario,
            method=method,
            benchmark=benchmark,
        ),
    )


@router.get("/models/{model_id}/projection", response_class=HTMLResponse)
def ws_projection(
    model_id: UUID,
    wealth: str = "",
    goal: str = "",
    years: str = "",
    ret: str = "",
    vol: str = "",
    contribution: str = "",
    growth: str = "",
    withdrawal: str = "",
    inflation: str = "",
    seed: str = "",
    label: str = "",
) -> str:
    from ramos.api import projection

    return _in_workspace(
        model_id,
        "projection",
        lambda: projection.projection_screen(
            portfolio=str(model_id),
            wealth=wealth,
            goal=goal,
            years=years,
            ret=ret,
            vol=vol,
            contribution=contribution,
            growth=growth,
            withdrawal=withdrawal,
            inflation=inflation,
            seed=seed,
            label=label,
        ),
    )


@router.get("/models/{model_id}/strategies", response_class=HTMLResponse)
def ws_strategies(
    model_id: UUID,
    request: Request,
    objective: str = "min_variance",
    max_weight: str = "35",
    min_weight: str = "0",
    cash_floor: str = "0",
    long_only: str = "1",
    locked: str = "",
    rf: str = "",
    min_return: str = "",
    max_volatility: str = "",
    # **EVERY method parameter must be declared HERE as well as on
    # `optimizer.strategies_screen`, and this list going stale is silent.**
    #
    # The Strategies form posts to this route, not to the legacy one. Starlette
    # drops a query parameter the signature does not declare, and the delegate
    # then applies its OWN default -- so a field declared there and not here
    # does not fail, it quietly substitutes. `cvar_confidence` shipped in Part
    # 3 and was never added to this signature: the reader typed 99, the screen
    # solved at 95, the field re-rendered as 95, and the result was labelled
    # "CVaR at 0.95". Nothing looked wrong. The Part 3 tests missed it because
    # they exercise the legacy `/strategies` path, which declares it.
    cvar_confidence: str = "95",
    max_cvar: str = "",
    max_tracking_error: str = "",
    omega_threshold: str = "",
    # RC16 Part 5. Declared HERE as well, or Starlette drops it and the
    # delegate's own default silently wins -- which is exactly how
    # `cvar_confidence` came to pin every in-app CVaR run at 95%.
    scale: str = "normal",
    # RC16 Part 6. Declared HERE too, for the reason the comment above gives:
    # the Strategies form posts to THIS route, so a parameter missing from
    # this signature is dropped by Starlette and the delegate's own default
    # wins silently. Left off, every submission from the Frontier tab would
    # answer on the Proposal tab -- the selection honoured, the page quietly
    # somewhere else.
    view: str = "overview",
    # RC16 Part 7. Declared HERE too, for the reason the comment above gives:
    # the Strategies form posts to THIS route, so a parameter missing from
    # this signature is dropped by Starlette and the delegate's default wins
    # silently. Left off, every monthly page link would answer on page one.
    page: str = "1",
    # RC16 Part 8. Declared HERE too, same rule as every parameter above it:
    # the Strategies form posts to THIS route, so one missing from this
    # signature is dropped and the delegate's own default wins in silence.
    # Left off, every year chip on Annual Asset Returns would answer on
    # whatever year the delegate defaults to, with the chip showing the year
    # the reader picked.
    year: str = "",
    error: str = "",
    done: str = "",
) -> Response:
    from ramos.api import optimizer

    return _in_workspace(
        model_id,
        "strategies",
        lambda: optimizer.strategies_screen(
            request,
            portfolio=str(model_id),
            objective=objective,
            max_weight=max_weight,
            min_weight=min_weight,
            cash_floor=cash_floor,
            long_only=long_only,
            locked=locked,
            rf=rf,
            min_return=min_return,
            max_volatility=max_volatility,
            cvar_confidence=cvar_confidence,
            max_cvar=max_cvar,
            max_tracking_error=max_tracking_error,
            omega_threshold=omega_threshold,
            scale=scale,
            view=view,
            page=page,
            year=year,
            error=error,
            done=done,
        ),
    )


@router.get("/models/{model_id}/monitoring", response_class=HTMLResponse)
def ws_monitoring(model_id: UUID, error: str = "", ran: str = "") -> str:
    from ramos.api import monitoring

    return _in_workspace(
        model_id,
        "monitoring",
        lambda: monitoring.monitoring_screen(
            portfolio=str(model_id), error=error, ran=ran
        ),
    )


@router.get("/models/{model_id}/transition", response_class=HTMLResponse)
def ws_transition(
    model_id: UUID,
    target: str = "",
    sv: str = "",
    tv: str = "",
    nav: str = "",
    policy: str = "",
    tab: str = "blotter",
    error: str = "",
    saved: str = "",
) -> str:
    """The A -> B blotter, with A pinned to the open model.

    Transition is the one section that is inherently about two models. The
    workspace answers for the source, which is the side the reader came from; the
    target stays a choice, because there is no honest way to guess it. Its own
    picker therefore survives here while every other section's is suppressed.
    """
    from ramos.api import transition
    from ramos.deliverables.transition import SharePolicy

    chosen_policy = policy or SharePolicy.FRACTIONAL.value
    return _in_workspace(
        model_id,
        "transition",
        lambda: transition.transition_screen(
            source=str(model_id),
            target=target,
            sv=sv,
            tv=tv,
            nav=nav,
            policy=chosen_policy,
            tab=tab,
            error=error,
            saved=saved,
        ),
    )


@router.get("/models/{model_id}/reports", response_class=HTMLResponse)
def ws_reports(model_id: UUID, kind: str = "", error: str = "") -> str:
    from ramos.api import reports

    return _in_workspace(
        model_id,
        "reports",
        lambda: reports.reports_screen(
            portfolio=str(model_id), kind=kind, error=error
        ),
    )


@router.get("/models/{model_id}/activity", response_class=HTMLResponse)
def ws_activity(model_id: UUID, kind: str = "") -> str:
    from ramos.api import activity

    return _in_workspace(
        model_id,
        "activity",
        lambda: activity.activity_screen(portfolio=str(model_id), kind=kind),
    )

@router.get("/models/{model_id}/stats", response_class=HTMLResponse)
def ws_stats(
    model_id: UUID,
    request: Request,
    assumption: str = Query(default=""),
    benchmark: str = Query(default="sp500"),
    focus: str = Query(default=""),
    window: str = Query(default=""),
    compare: list[str] = Query(default_factory=list),
    cols: list[str] = Query(default_factory=list),
) -> str:
    """Every number this system holds about one model, on one screen.

    The six query parameters are selections, not access. `window` picks the
    modeled-performance timeframe, `compare` names extra comparison subjects and
    `cols` the metric columns; all three are repeated-value-friendly and every one
    falls back to a documented default, exactly as the first three do -- and none
    can widen what the caller may see. `assumption` picks the
    risk model's estimation window — the same catalogue the cockpit uses, so the
    two screens agree by construction; `benchmark` picks the comparison subject
    and an empty value skips Phase 3 entirely; `focus` highlights one holding in
    the correlation diagram. Each falls back to a documented default rather than
    raising, because they arrive from a hand-editable query string, and none can
    widen what the caller may see — the model was resolved through the ordinary
    tenant-scoped connection before any of them was read.
    """
    require_principal(request)
    try:
        ws = _open(model_id, "stats")
    except DatabaseNotConfigured as exc:
        return d.database_down(str(exc), title="Stats", section_key="models")
    token = workspace.enter(ws)
    try:
        from ramos.api import stats as stats_screen
        from ramos.config import settings
        from ramos.pipeline import stats as stats_pipeline

        with session() as conn:
            model = stats_pipeline.build(
                conn,
                str(model_id),
                assumption_key=assumption,
                benchmark=benchmark,
                focus=focus,
                window=window,
                compare=compare,
                columns=cols,
            )
        if not model.found:
            raise HTTPException(404, f"no such {NOUN}")
        return stats_screen.render(
            model, ws, trading_days=settings.conventions.trading_days_per_year
        )
    finally:
        workspace.leave(token)


@router.post("/models/{model_id}/refresh")
async def refresh_model(model_id: UUID, request: Request) -> RedirectResponse:
    """Fetch current vendor data for this model's securities, then come back.

    A POST because it writes, and a redirect because a reader who reloads the page
    afterwards must not re-run it. `back` names the section they were on, so a
    refresh from the Risk screen returns to the Risk screen rather than dumping
    them on the Overview — the same reasoning `workspace.after_post` carries, and
    it is validated against the nav model rather than trusted, because an
    unvalidated suffix from a form is an open redirect.

    Never raises for a vendor failure. `pipeline.refresh.run` reports rather than
    throwing, writes its run record either way, and the control on the page the
    reader lands on reads that record. A framework error page here would tell them
    nothing about which security failed and would leave no trace that anything was
    attempted.
    """
    principal = require_principal(request)
    form = await request.form()
    wanted = str(form.get("back") or "")

    from ramos.pipeline import refresh as refresh_pipeline

    with session() as conn:
        if _load(conn, str(model_id)) is None:
            raise HTTPException(404, f"no such {NOUN}")
        refresh_pipeline.run(
            conn,
            str(model_id),
            user_id=getattr(principal, "user_id", None),
        )

    # Only a suffix the nav model actually declares. Anything else falls back to
    # the workspace root.
    allowed = {
        it.suffix
        for group in workspace.WORKSPACE_NAV
        for it in group.items
        if it.suffix
    }
    suffix = wanted if wanted in allowed else ""
    return RedirectResponse(workspace.href(str(model_id), suffix), status_code=303)


@router.post("/models/{model_id}/market-refresh")
def market_refresh(model_id: UUID, request: Request) -> RedirectResponse:
    """The advisor sheet's Refresh, delegated whole to `api/advisor.py`.

    Registered here because this module owns the `/models/*` prefix and a
    second router on one prefix is how two routes come to disagree about which
    one FastAPI matched. It is the only line of the advisor surface that lives
    in this file, and it adds nothing to the PM path.

    Classified `WORKBOOK_EXPORT` in `platform.routes.ACCESS`, not
    `PORTFOLIO_WRITE` -- the same permission `export.xlsx` next door carries,
    and for the same recorded reason: the flow writes shared market-reference
    data and never a portfolio, a version or a position. See
    `api/advisor.py`'s module docstring.
    """
    from ramos.api import advisor as advisor_ui

    return advisor_ui.refresh(model_id, request)


@router.post("/models/{model_id}/export.xlsx")
def export_model(model_id: UUID, request: Request) -> Response:
    """Refresh this model's market data, then download the client workbook.

    A POST, and it used to be a GET. The old docstring's reason for the GET was
    sound while it held — "it changes nothing: the export reads what the last
    refresh left" — and fresh-on-export ended it. One click now spends on the
    order of a hundred and fifty outbound requests against the deployment's one
    shared vendor credential and writes prices, corporate actions, fund
    composition and volatility. A GET that does that is triggerable by any page
    anywhere through an `<img>` or a link prefetch, with no advisor involved and
    no token the middleware is willing to demand on a method it treats as safe.

    The permission moved with it, to `WORKBOOK_EXPORT`, not `PORTFOLIO_WRITE`, which is what it used to
    require. The refresh this performs writes shared market data and a run
    log and never a portfolio, a version or a position — so an advisor can
    download without being able to rewrite holdings. `platform/routes.py`
    carries the argument in full.
    caller who may not refresh a model may not spend the firm's vendor quota by
    downloading it either.

    The response is bytes, not a page, so this is the one route in the workspace
    that does not go through `d.page()`. It also does not go through `_open()`:
    that returns a `Workspace` for the shell to draw, and there is no shell. The
    404 is the same 404 as everywhere else and for the same reason — `_load`
    returns `None` both for a model that does not exist and for one that is not
    this tenant's, because row-level security removed the row before the handler
    saw it.

    `ExportUnavailable` becomes a 409 rather than a 500. "This model has more
    holdings than the workbook reserves rows for" is a true statement about a
    request that cannot be satisfied and the advisor can act on it; a framework
    error page would tell them the server broke.
    """
    principal = require_principal(request)

    from ramos.pipeline import advisor as advisor_pipeline
    from ramos.pipeline import export as export_pipeline

    try:
        with session() as conn:
            # An advisor may download exactly the models their own landing page
            # offers. `_load` resolves any model in the workspace, drafts and
            # archived ones included, so without this the export was the one
            # advisor-reachable route that could read a book the UI never showed.
            if not advisor_pipeline.advisor_may_open(conn, str(model_id)):
                raise HTTPException(404, f"no such {NOUN}")
            if _load(conn, str(model_id)) is None:
                raise HTTPException(404, f"no such {NOUN}")
            result = export_pipeline.export(
                conn,
                str(model_id),
                user_id=getattr(principal, "user_id", None),
            )
    except DatabaseNotConfigured:
        return _export_refused(
            workspace.href(str(model_id), ""),
            "The database is not reachable, so no workbook could be built.",
        )
    except export_pipeline.ExportUnavailable as exc:
        # Not an `HTTPException`. This route answers a form submission, so a
        # raised status replaces the whole application with FastAPI's default
        # JSON body — no shell, no heading, no way back but the Back button, and
        # nothing an assistive technology can announce as an error. The refusal
        # goes back to the screen the advisor was on and is rendered there.
        return _export_refused(workspace.href(str(model_id), ""), str(exc))

    told = result.provenance
    log.info(
        "exported %s: %d cells, %d holdings, %d unavailable, refresh %s, "
        "%.0f ms refresh + %.0f ms build + %.0f ms render",
        result.filename,
        result.cells_written,
        len(result.workbook.holdings),
        len(result.absences),
        (told.refresh_status or "not attempted") if told else "unknown",
        result.refresh_ms,
        result.build_ms,
        result.render_ms,
    )
    return _download(result.data, result.filename)


@router.post("/models/export-all.xlsx")
def export_all_models(request: Request) -> Response:
    """Refresh the union once, then download every active model in one workbook.

    Not `/models/{model_id}/...`: there is no model. The literal path sits beside
    the parameterised ones and cannot collide with them, because every sibling
    POST carries a suffix.

    Same permission and same reasoning as the single-model export — this refreshes
    market data, so it is a write on the data spine whatever the advisor calls it.

    `BatchUnavailable` is a 409 for the same reason `ExportUnavailable` is: "this
    workspace has no active models" and "it has more than one workbook covers"
    are both true statements about a request that cannot be satisfied.
    """
    principal = require_principal(request)

    from ramos.pipeline import batch as batch_pipeline

    try:
        with session() as conn:
            result = batch_pipeline.export_all(
                conn, user_id=getattr(principal, "user_id", None)
            )
    except DatabaseNotConfigured:
        return _export_refused(
            "/models", "The database is not reachable, so no workbook could be built."
        )
    except batch_pipeline.BatchUnavailable as exc:
        return _export_refused("/models", str(exc))

    log.info(
        "exported batch %s: %d of %d models, %d securities in one refresh "
        "(%d requests saved), %.0f ms refresh + %.0f ms build + %.0f ms render",
        result.batch_id,
        len(result.exported),
        len(result.models),
        len(result.universe),
        result.requests_saved,
        result.refresh_ms,
        result.build_ms,
        result.render_ms,
    )
    return _download(result.data, result.filename)


def _export_refused(back: str, why: str) -> RedirectResponse:
    """Send a refused export back where it came from, with the reason.

    303, so the browser follows with a GET and a reload does not repost. The
    reason travels in the query string and the destination renders it as a
    `role="alert"` callout — the convention `api/monitoring.py` already uses for
    a refused form.

    The alternative was an `HTTPException`, which is what this did first: a
    status code and FastAPI's `{"detail": ...}` body, which for a form
    submission means the browser leaves the application entirely. A sighted user
    gets an unstyled page of JSON; a screen-reader user gets the same with no
    heading, no landmark and no announcement. This route can take seconds to
    refuse, so that is also the moment the user is least prepared for it.
    """
    separator = "&" if "?" in back else "?"
    return RedirectResponse(
        f"{back}{separator}export_error={quote(why)}", status_code=303
    )


def _download(data: bytes, name: str) -> Response:
    """A file response with a filename both kinds of client can read.

    Two `filename` forms because the plain one is what every client understands
    and the RFC 5987 one is what carries a non-ASCII name. The first version of
    this shipped `filename*=UTF-8''{quoted}` as a literal — adjacent string
    concatenation where an f-string was meant — so every download was named
    `{quoted}` on any client that preferred the second form.
    """
    from ramos.pipeline import export as export_pipeline

    quoted = name.replace('"', "")
    disposition = (
        'attachment; filename="' + quoted + '"; '
        "filename*=UTF-8''" + quote(quoted)
    )
    return Response(
        content=data,
        media_type=export_pipeline.MEDIA_TYPE,
        headers={
            "Content-Disposition": disposition,
            "Cache-Control": "no-store",
        },
    )


# ============================================================ legacy routes
#
# There is deliberately no redirect helper here.
#
# An earlier draft of this module carried a `canonical_target()` that the twelve
# legacy screen routes were meant to call so that `/risk` would 303 to
# `/models/{id}/risk`. It was written, never wired up, and its docstring claimed a
# behaviour the product did not have — which is exactly the kind of disagreement
# between code and its own documentation that a reader cannot catch. It is gone.
#
# The shipped contract is simpler and safer: the twelve legacy paths keep
# rendering, unchanged, for a caller who arrives without a model. Redirecting them
# would have meant preserving each screen's full query string across the hop —
# `/risk` alone reads arbitrary `w_{ticker}` slider parameters, `/scenarios` reads
# `s_{ticker}`, `market`, `propagate`, `vol` and `corr` — and dropping one would
# have silently changed what those screens computed. Three routes where the query
# is trivial do redirect: `/`, `/portfolios` and `/portfolios/{id}`.
