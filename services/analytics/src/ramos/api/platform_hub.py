"""The Platform hub: one rail row in front of the operational surfaces.

Phase 9. Nothing here is new and nothing here was removed. Before this, Data
spine, People, API keys, Audit log and Settings sat in the rail as siblings of the
analytical screens, and the same four admin destinations appeared a *second* time
inside the account menu — an advisor's most-used surface and the tenant's key
rotation one keystroke apart, listed twice.

Two properties this had to keep:

**Server-rendered, so it survives with scripting off.** That is the reason the rail
carried the admin links at all: the account menu opens with JavaScript, so with
scripting off it is unreachable. The hub is a page, so it is not.

**Role-aware without deciding anything.** Rows a caller cannot use are not drawn,
using the same permission strings the route inventory declares. That is a courtesy
and never a control — `platform.routes.ACCESS` refuses `/admin/keys` to a member
whether or not this page mentioned it. A hidden row is not a closed door.

The dashboard that used to be `/` now lives at `/platform/overview` under the name
Coverage, unchanged: same renderer, same six sections, same queries. It was never
an advisor's home page — five of its six blocks are data-spine and engine
internals — but it is the best view of stored coverage in the product and deleting
it to fix its placement would have been a poor trade.
"""

from __future__ import annotations

from typing import NamedTuple

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from ramos.api import design as d
from ramos.api.design import esc
from ramos.api.security import require_principal

router = APIRouter(tags=["screens"])


class Row(NamedTuple):
    """One operational destination.

    A `NamedTuple`, like `design.NavItem` and `workspace.WorkspaceItem`. The three
    navigation data types in this product should read the same way.

    `needs` is the permission the route requires, repeated here so a caller is not
    shown a row that will refuse them. A courtesy, never a control.
    """

    href: str
    label: str
    why: str
    glyph: str
    needs: str = ""


#: Grouped by what a reader is trying to do, not by which module serves it.
GROUPS: tuple[tuple[str, tuple[Row, ...]], ...] = (
    (
        "Data",
        (
            Row(
                "/platform/overview",
                "Coverage",
                "What is stored, what needs attention, and the conventions every "
                "figure is computed under.",
                "gauge",
            ),
            Row(
                "/data-spine",
                "Data spine",
                "The security inventory, price coverage and data-quality flags.",
                "database",
            ),
            Row(
                "/import",
                "Import",
                "Bring holdings in from a file, and onboard symbols the universe "
                "does not have yet.",
                "inbox",
                "portfolio.write",
            ),
        ),
    ),
    (
        "Administration",
        (
            Row(
                "/admin/users",
                "People",
                "Accounts in this workspace, their roles, and whether they are "
                "enabled.",
                "users",
                "user.manage",
            ),
            Row(
                "/admin/keys",
                "API keys",
                "Programmatic access, its scopes, and revocation.",
                "key",
                "apikey.manage",
            ),
            Row(
                "/admin/audit",
                "Audit log",
                "What was done, by whom, and when. Append-only.",
                "shield",
                "audit.read",
            ),
            Row(
                "/admin/enrichment",
                "Master enrichment",
                "The Bloomberg workbook that fills the client columns market "
                "data cannot: what is covered, and what is waiting for a "
                "refresh.",
                "table",
                "tenant.manage",
            ),
        ),
    ),
    (
        "Configuration",
        (
            Row(
                "/settings",
                "Settings",
                "Analytic conventions, connections, currency and your own account.",
                "sliders",
            ),
            Row(
                "/architecture",
                "Architecture",
                "How the engines fit together, and what each phase owns.",
                "book",
            ),
        ),
    ),
)


def visible(held: set[str]) -> list[tuple[str, list[Row]]]:
    """The rows a caller holding `held` may use, grouped.

    A pure function of a permission set, separated from the handler so the gating
    can be asserted directly rather than inferred from rendered HTML. It is still
    only presentation: `platform.routes.ACCESS` refuses every one of these paths
    independently, and a row this function returns is not thereby permitted.
    """
    out: list[tuple[str, list[Row]]] = []
    for heading, rows in GROUPS:
        allowed = [r for r in rows if not (r.needs and r.needs not in held)]
        if allowed:
            out.append((heading, allowed))
    return out


def _held(request: Request) -> set[str]:
    who = require_principal(request)
    return {p.value for p in who.permissions}


@router.get("/platform", response_class=HTMLResponse)
def platform_screen(request: Request) -> str:
    blocks = []
    for heading, visible_rows in visible(_held(request)):
        items = "".join(
            f'<a class="link-row" href="{r.href}">{d.icon(r.glyph)}'
            f'<span class="link-main"><b>{esc(r.label)}</b>'
            f"<span>{esc(r.why)}</span></span>"
            f'{d.icon("chevron-right", cls="go")}</a>'
            for r in visible_rows
        )
        blocks.append(
            d.section(f'<div class="link-rows">{items}</div>', heading=heading)
        )

    head = d.page_head(
        "Platform",
        sub="Operational surfaces. Not part of the advisor workflow, and not "
        "removed from the product either.",
    )
    return d.page(
        head + "".join(blocks),
        title="Platform",
        section="platform",
        crumb=d.crumbs([], "Platform"),
    )
