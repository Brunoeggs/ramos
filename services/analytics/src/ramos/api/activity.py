"""The Activity screen: durable events, in the order they happened.

Every row here was written by the code that did the thing, at the moment it did
it. §27 forbids the alternative — reading current state and inferring what must
have occurred — and the reason is that the inference is invisible once rendered: a
feed that says "portfolio saved" because a version exists cannot tell you it never
saw the save, and would say the same thing about a version restored from a backup.

So there is no reconstruction path anywhere in this phase. An empty feed on a
system with fifty portfolios means nothing has happened *since Phase 7 shipped*,
and the screen says so rather than inventing a history it did not witness.

Not a log. Ingest runs, classification passes and SQL are not here; those go to
the application log and the data-spine screen. This is the record of decisions and
deliverables — what was generated, what fired, what was planned.
"""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from ramos.api import design as d
from ramos.api import workspace
from ramos.api.design import esc, icon
from ramos.db import deliverables as store
from ramos.db import portfolios as portfolio_store
from ramos.pipeline import advisor as advisor_pipeline
from ramos.db.engine import DatabaseNotConfigured, session
from ramos.deliverables.types import ActivityEvent, ActivityKind

router = APIRouter()

#: The rail row this screen marks. Reports is the record area of the product:
#: the deliverables and the log of what produced them. Both screens in it mark
#: the one row.
SECTION = "reports"

#: The icon and tone for each event group. Kept beside the groups rather than in
#: the CSS, because the mapping is semantic — an alert is not red because red is
#: available, it is red because something crossed a line somebody drew.
_GROUP = {
    "SNAPSHOT": ("database", "quiet"),
    "REPORT": ("doc", "quiet"),
    "ALERT": ("alert", "warn"),
    "RULE": ("sliders", "quiet"),
    "TRANSITION": ("layers", "quiet"),
    "PROJECTION": ("chart", "quiet"),
}

#: Where each kind of reference can be opened. An event that names something the
#: reader cannot reach is a note; one that links is a way back into the work.
_HREF = {
    "report": "/reports/{id}",
    "alert": "/monitoring",
    "rule": "/monitoring",
    "transition": "/transition",
    "goal": "/projection",
}


@router.get("/activity", response_class=HTMLResponse)
def activity_screen(portfolio: str = "", kind: str = "") -> str:
    try:
        kinds = _kinds(kind)
    except UnknownFilter:
        return d.page(
            d.page_head("Activity")
            + d.callout(
                f"<b>{esc(kind)} is not a kind of event this system records.</b> "
                "The kinds are "
                + esc(", ".join(g.title() for g in GROUPS))
                + ".",
                tone="warn",
                icon_name="alert",
                alert=True,
            )
            + f'<p><a class="btn" '
              f'href="{d.workspace_action("/activity", "/activity")}">'
              'Show everything</a></p>',
            title="Activity · Ramos",
            section=SECTION,
        )

    try:
        with session() as conn:
            user_id = portfolio_store.current_user_id(conn)
            # Same rule as the monitoring board: an advisor sees the names
            # of active models only.
            portfolios = advisor_pipeline.visible_models(conn)
            if portfolio and not advisor_pipeline.advisor_may_open(conn, portfolio):
                portfolio = ""
            events = advisor_pipeline.restrict_rows(conn, store.list_activity(
                conn,
                portfolio_id=portfolio or None,
                kinds=kinds,
                limit=200,
                visible_ids=advisor_pipeline.visible_ids(conn),
            ))
    except DatabaseNotConfigured as exc:
        return d.database_down(str(exc), title="Activity", section_key=SECTION)

    groups = sorted({e.kind.group for e in events})
    body = d.page_head(
        "Activity",
        sub=(
            "What has happened, written down when it happened. Nothing here is "
            "inferred from the current state of anything."
        ),
        strip=d.state_strip(
            [("events", d.count(len(events))), ("kinds", d.count(len(groups)))]
        ),
        actions=_filters(portfolios, portfolio, kind),
    )

    if not events:
        body += d.empty(
            "Nothing recorded yet",
            "<p>Events are written when a snapshot is taken, a report is "
            "generated, a rule fires, or a transition is planned. None of those "
            "has happened yet — this feed is not a reconstruction, so it stays "
            "empty until something does.</p>",
            actions='<a class="btn primary" href="/reports">Generate a report</a>',
        )
        return d.page(body, title="Activity · Ramos", section=SECTION)

    body += _feed(events)
    return d.page(body, title="Activity · Ramos", section=SECTION)


#: The groups a filter may name, derived from the kinds rather than typed.
GROUPS = tuple(sorted({k.group for k in ActivityKind}))


def _kinds(group: str) -> list[str] | None:
    """The event kinds a filter selects, or None for no filter.

    Raises `UnknownFilter` for a group nothing defines. The earlier version
    returned a sentinel that matched no rows, so `/activity?kind=BOGUS` rendered
    the same "Nothing recorded yet — this feed is not a reconstruction" empty
    state as a genuinely empty history. That message is written for one of those
    situations and is misleading in the other.
    """
    if not group:
        return None
    wanted = group.upper()
    matched = [k.value for k in ActivityKind if k.group == wanted]
    if not matched:
        raise UnknownFilter(wanted)
    return matched


class UnknownFilter(ValueError):
    pass


def _filters(portfolios: list[dict], portfolio: str, kind: str) -> str:
    groups = ["", *GROUPS]
    chips = "".join(
        f'<a class="btn sm{" primary" if g == kind.upper() else ""}" '
        f'href="/activity?portfolio={esc(portfolio)}'
        + (f"&amp;kind={esc(g)}" if g else "")
        + '"'
        + (' aria-current="page"' if g == kind.upper() else "")
        + f'>{esc(g.title() if g else "All")}</a>'
        for g in groups
    )
    chips = f'<nav aria-label="Event kind">{chips}</nav>'
    # Phase 9: inside a workspace this feed is the model's own history, so the
    # "every portfolio" chip and the sibling chips are dropped — following one
    # would silently move the reader to another model without the rail moving.
    if len(portfolios) > 1 and workspace.active() is None:
        chips += (
            '<span class="u-sep" aria-hidden="true"></span>'
            f'<a class="btn sm{" primary" if not portfolio else ""}" '
            f'href="/activity">Every portfolio</a>'
            + "".join(
                f'<a class="btn sm{" primary" if str(p["id"]) == portfolio else ""}" '
                f'href="/activity?portfolio={esc(str(p["id"]))}">{esc(p["name"])}</a>'
                for p in portfolios
            )
        )
    return chips


def _feed(events: list[ActivityEvent]) -> str:
    """One ordered list, grouped by day.

    A list rather than a table: these are events with prose, not rows with
    columns, and forcing them into a grid would put the summary — the only part
    anybody reads — into a cell sized for a number.
    """
    out: list[str] = []
    current_day = ""
    for event in events:
        day = (event.occurred_at or "")[:10]
        if day != current_day:
            if current_day:
                out.append("</ol></section>")
            out.append(
                f'<section class="feed-day"><h2 class="u-label">{d.day(day)}</h2>'
                '<ol class="feed">'
            )
            current_day = day
        out.append(_event(event))
    if current_day:
        out.append("</ol></section>")
    return "".join(out)


def _event(event: ActivityEvent) -> str:
    glyph, tone = _GROUP.get(event.kind.group, ("dot-empty", "quiet"))
    where = ""
    if event.portfolio_name:
        where = f'<span class="feed-where">{esc(event.portfolio_name)}</span>'

    link = ""
    template = _HREF.get(event.ref_type)
    if template and event.ref_id:
        href = template.format(id=event.ref_id)
        link = f'<a class="feed-link" href="{esc(href)}">Open</a>'

    time_text = (event.occurred_at or "")[11:16]
    return (
        f'<li class="feed-item {tone}">'
        f'<span class="feed-icon" aria-hidden="true">{icon(glyph)}</span>'
        f'<span class="feed-kind">{esc(event.kind.group)}</span>'
        f'<span class="feed-body">{esc(event.summary)}{where}</span>'
        f'<time class="feed-time" datetime="{esc(event.occurred_at)}">'
        f"{esc(time_text)}</time>"
        f"{link}"
        "</li>"
    )
