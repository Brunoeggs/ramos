"""Presentation layer: the application shell, the icon set and the formatters.

Every server-rendered screen builds its page through `page()` here, so the shell
has exactly one definition. The alternative — each view carrying its own copy —
is how two screens end up with different table padding and nobody can say which
is correct.

**The stylesheet is not in this file.** CSS and JavaScript live as real files
under `static/` and are served over HTTP by the same application server that
renders this HTML. That is deliberate and it is the difference between a web
application and a generated page: the browser fetches `app.css`, caches it,
shows it in devtools, and a designer can edit it without touching Python. An
earlier version of this module carried an 800-line CSS string that was inlined
into every response, which meant no caching, no source map, no separation, and
a stylesheet that could only be read as a Python literal.

What this module owns:

  * `page()` — the shell: rail, top bar, content region, asset links.
  * `SECTIONS` — the navigation model. Sections that do not exist yet are
    declared here as `planned`, so a destination cannot be reachable from one
    screen and invisible from another, and so nothing pretends to be finished.
  * `ICONS` / `icon()` — one drawn set at one stroke weight.
  * The formatters. Nothing internal reaches a screen unformatted: no
    snake_case, no `None`, no serialized dict, no bare enum value. Those are
    storage details, and the frontend is what stands between them and a reader.
"""

from __future__ import annotations

import html
import itertools
import math
import re
import os
from datetime import date, datetime
from pathlib import Path
from typing import Iterable, NamedTuple

from ramos.api import workspace
from ramos import provenance as prov
from ramos.deliverables import classification
from ramos.deliverables import format as fmt

#: Real files on disk, mounted by `app.py` at `/static`. Resolved from this
#: module rather than from the repo root so it keeps working wherever the
#: package is installed from.
STATIC_DIR = Path(__file__).resolve().parent / "static"

APP_NAME = "Ramos"
APP_TAGLINE = "Portfolio platform"

#: The brand as it is spoken, which is not the same string as `APP_NAME`.
#:
#: `APP_NAME` is the product's short internal name -- it is in every page title,
#: in `<title>Sign in / Ramos</title>`, and in a dozen tests. This is the legal
#: entity the logo depicts, and it exists so that the logo's `alt` text says
#: what a sighted reader sees rather than what the tab says. Changing one must
#: not silently change the other.
BRAND_NAME = "Ramos Wealth Management"


# ============================================================== assets


def asset(path: str) -> str:
    """A cache-busted URL for a static file.

    Versioned on the file's own mtime rather than on a build hash or the engine
    version. Two reasons: the browser must not keep serving last week's
    stylesheet after a deploy, and — the one that matters daily — editing a CSS
    file must show up on a refresh. Uvicorn's reloader watches Python, so a
    version tied to `ENGINE_VERSION` would leave the developer staring at a
    stale stylesheet and blaming the cascade.

    A missing file degrades to an unversioned URL so the page still renders and
    the 404 appears where it can be diagnosed — the network panel — rather than
    as a 500 from the template layer.
    """
    try:
        stamp = int(os.stat(STATIC_DIR / path).st_mtime)
    except OSError:
        return f"/static/{path}"
    return f"/static/{path}?v={stamp}"


#: The browser-tab icon, declared once and interpolated into both document
#: shells below.
#:
#: ONE `rel="icon"`, not several. The previous shell declared `favicon.svg` and
#: nothing else; competing declarations are how a browser picks the one you did
#: not mean and how an old icon survives a rebrand. `compact.png` is the supplied
#: artwork, unmodified, served from this origin -- which is what the CSP's
#: `img-src 'self' data:` requires, and why no CDN appears here.
#:
#: FAVICONS ARE CACHED HARDER THAN ANYTHING ELSE A BROWSER FETCHES, and some
#: browsers keep one keyed on the ORIGIN rather than on the URL. `asset()` stamps
#: `?v=<mtime>`, so the href changes the moment the file does and the edge and
#: the browser both see a new URL. That is the mechanism this application already
#: uses for CSS and JS; there is no second one, and none is invented here.
#:
#: `apple-touch-icon` uses the same file rather than a manufactured 180x180:
#: iOS scales it, and inventing an asset the brand did not supply is worse than
#: a scaled one.
#: A FUNCTION, not a module constant. `asset()` stamps the file's mtime, and
#: a constant would capture it once at import -- so a replaced logo would not
#: show up until the process restarted, which is exactly the stale-asset trap
#: `asset()`'s own docstring exists to avoid.
def _icon_links() -> str:
    href = asset("images/compact.png")
    return (
        f'<link rel="icon" type="image/png" href="{href}">'
        f'<link rel="apple-touch-icon" href="{href}">'
    )


# ================================================================ icons

#: One drawn set: 16x16 box, 1.5px stroke, round caps and joins, `currentColor`,
#: no fills. Unicode glyphs and emoji are not an icon system — they carry another
#: designer's stroke weight, they shift between platforms, and they land in the
#: text layer where a graphic belongs.
ICONS: dict[str, str] = {
    # sections
    "gauge": '<path d="M2.6 12.2a6.4 6.4 0 1 1 10.8 0"/><path d="M8 12.2 11.1 8"/>'
             '<circle cx="8" cy="12.2" r="1"/>',
    "layers": '<path d="M8 2l6 3-6 3-6-3 6-3M2 8.5l6 3 6-3M2 11.5l6 3 6-3"/>',
    "inbox": '<path d="M8 2v7M5.2 6.4 8 9.2l2.8-2.8"/>'
             '<path d="M2.2 10.5v2.2a1.2 1.2 0 0 0 1.2 1.2h9.2a1.2 1.2 0 0 0 1.2-1.2v-2.2"/>',
    "users": '<path d="M10.6 13.8v-1.1a2.6 2.6 0 0 0-2.6-2.6H4.6A2.6 2.6 0 0 0 2 12.7v1.1"/>'
             '<circle cx="6.3" cy="5.4" r="2.4"/>'
             '<path d="M14 13.8v-1.1a2.6 2.6 0 0 0-1.95-2.5M10.7 3.2a2.4 2.4 0 0 1 0 4.4"/>',
    "wallet": '<rect x="2" y="4" width="12" height="9" rx="1.4"/><path d="M2 7h12"/>'
              '<path d="M10.6 10.2h1.6"/>',
    "chart": '<path d="M2.2 2v11.8H14"/><path d="M4.6 10.6 7.4 7l2.4 1.9 3.4-4.4"/>',
    "shield": '<path d="M8 2 12.9 4v3.9c0 3.1-2 5.2-4.9 5.9-2.9-.7-4.9-2.8-4.9-5.9V4z"/>'
              '<path d="M6.1 7.9 7.5 9.4l2.6-2.8"/>',
    "scale": '<path d="M8 2.6v10.8M4.4 13.4h7.2M8 4.4 3.2 6.2M8 4.4l4.8 1.8"/>'
             '<path d="M3.2 6.2 1.9 9.1a2 2 0 0 0 2.6 0zM12.8 6.2l1.3 2.9a2 2 0 0 1-2.6 0z"/>',
    "target": '<circle cx="8" cy="8" r="5.9"/><circle cx="8" cy="8" r="2.9"/>'
              '<circle cx="8" cy="8" r="0.55"/>',
    "pulse": '<path d="M1.6 8h2.9l1.6-4.3 3 8.6 1.6-4.3h3.7"/>',
    # Phase 8: the platform surfaces. Drawn on the same 16-unit grid, same 1.4
    # stroke, no fill — the icon test walks the whole set and a typed glyph fails it.
    "log-out": '<path d="M6.2 13.6H3.6a1.3 1.3 0 0 1-1.3-1.3V3.7a1.3 1.3 0 0 1 1.3-1.3h2.6"/>'
               '<path d="M10.2 11.1 13.7 8l-3.5-3.1M13.7 8H6.1"/>',
    "key": '<circle cx="5.2" cy="10.8" r="2.6"/>'
           '<path d="M7.1 9 13.4 2.7M11.2 4.9l1.5 1.5M12.6 3.5l1.6 1.6"/>',
    "settings": '<circle cx="8" cy="8" r="2.1"/>'
                '<path d="M8 1.7v1.8M8 12.5v1.8M13.1 8h-1.8M4.7 8H2.9"/>'
                '<path d="m11.6 4.4-1.3 1.3M5.7 10.3l-1.3 1.3M11.6 11.6l-1.3-1.3M5.7 5.7 4.4 4.4"/>',
    # Two measurements against one axis, deliberately offset: the gap IS the
    # subject. Distinct from "scale", which weighs two things against each other.
    "align": '<path d="M8 1.8v12.4"/><path d="M2.4 5.4h4.2M9.4 10.6h4.2"/>'
             '<circle cx="2.4" cy="5.4" r="1.1"/><circle cx="13.6" cy="10.6" r="1.1"/>',
    # A trunk that branches: one portfolio, several futures.
    "branch": '<path d="M3.6 2.6v10.8"/>'
              '<path d="M3.6 6.4h4a2.4 2.4 0 0 1 2.4 2.4v1.4"/>'
              '<path d="M3.6 6.4h4a2.4 2.4 0 0 0 2.4-2.4V3.4"/>'
              '<circle cx="10" cy="3" r="1.3"/><circle cx="10" cy="11" r="1.3"/>',
    "doc": '<path d="M9.2 1.8H4.6a1.4 1.4 0 0 0-1.4 1.4v9.6a1.4 1.4 0 0 0 1.4 1.4h6.8a1.4 1.4 0 0 0 1.4-1.4V5.4z"/>'
           '<path d="M9.2 1.8v3.6h3.6M5.6 8.6h4.8M5.6 11h3.2"/>',
    "database": '<path d="M13 4c0 1.2-2.2 2.1-5 2.1S3 5.2 3 4s2.2-2.1 5-2.1S13 2.8 13 4z"/>'
                '<path d="M3 4v4c0 1.2 2.2 2.1 5 2.1s5-.9 5-2.1V4"/>'
                '<path d="M3 8v4c0 1.2 2.2 2.1 5 2.1s5-.9 5-2.1V8"/>',
    # Stats. A grid rather than another chart glyph: `chart` is already Analytics
    # and two line-graph icons two rows apart in the same group is how a reader
    # stops reading icons altogether.
    "table": '<path d="M2.4 3.4h11.2v9.2H2.4z"/><path d="M2.4 6.6h11.2M2.4 9.6h11.2"/>'
             '<path d="M6.6 3.4v9.2M10.2 3.4v9.2"/>',
    # The correlation ribbon diagram, and the Diversification section it heads.
    "orbit": '<circle cx="8" cy="8" r="5.6"/><circle cx="8" cy="2.4" r="1.2"/>'
             '<circle cx="12.85" cy="10.8" r="1.2"/><circle cx="3.15" cy="10.8" r="1.2"/>',
    "sliders": '<path d="M2 4.6h3M8.8 4.6H14M2 11.4h6.2M12 11.4h2"/>'
               '<circle cx="6.9" cy="4.6" r="1.8"/><circle cx="10.1" cy="11.4" r="1.8"/>',
    "book": '<path d="M2.6 3.3A1.3 1.3 0 0 1 3.9 2H8v12H3.9a1.3 1.3 0 0 1-1.3-1.3z"/>'
            '<path d="M13.4 3.3A1.3 1.3 0 0 0 12.1 2H8v12h4.1a1.3 1.3 0 0 0 1.3-1.3z"/>',
    "code": '<path d="M5.6 5 2.6 8l3 3M10.4 5l3 3-3 3"/>',
    # controls
    "search": '<circle cx="7" cy="7" r="4.3"/><path d="m10.3 10.3 3.5 3.5"/>',
    # Phase 9. Two more on the same grid. `compass` is Scenarios — a bearing taken
    # from where you are, which is what a scenario is; `search` was already spent
    # on the topbar lookup and Discovery needs it more. `folder` heads the model
    # workspace, so the rail's contextual block opens with a shape that reads as
    # "one thing, containing things" rather than repeating a section glyph.
    "compass": '<circle cx="8" cy="8" r="6"/>'
               '<path d="M10.4 5.6 9.1 9.1 5.6 10.4 6.9 6.9z"/>',
    "folder": '<path d="M2 5.1a1.2 1.2 0 0 1 1.2-1.2h2.4l1.3 1.6h4.9A1.2 1.2 0 0 1 13 6.7'
              'v5.1a1.2 1.2 0 0 1-1.2 1.2H3.2A1.2 1.2 0 0 1 2 11.8z"/>',
    "chevron-right": '<path d="M6 3.6 10.4 8 6 12.4"/>',
    "chevron-down": '<path d="M3.6 6 8 10.4 12.4 6"/>',
    "panel-left": '<rect x="2" y="2.6" width="12" height="10.8" rx="1.5"/><path d="M6.3 2.6v10.8"/>',
    "menu": '<path d="M2.4 4.4h11.2M2.4 8h11.2M2.4 11.6h11.2"/>',
    "sun": '<circle cx="8" cy="8" r="3.2"/>'
           '<path d="M8 1.2v1.5M8 13.3v1.5M1.2 8h1.5M13.3 8h1.5M3.2 3.2l1.1 1.1'
           'M11.7 11.7l1.1 1.1M12.8 3.2l-1.1 1.1M4.3 11.7l-1.1 1.1"/>',
    "moon": '<path d="M13.2 9.7A5.7 5.7 0 0 1 6.3 2.8a5.8 5.8 0 1 0 6.9 6.9z"/>',
    "monitor": '<rect x="1.8" y="2.8" width="12.4" height="8.4" rx="1.3"/><path d="M5.8 14h4.4M8 11.2V14"/>',
    "refresh": '<path d="M13.4 8a5.4 5.4 0 1 1-1.85-4.08"/><path d="M13.6 2.4v3.5h-3.5"/>',
    "download": '<path d="M8 2.4v7.1"/><path d="M5.2 6.8 8 9.6l2.8-2.8"/>'
                '<path d="M2.6 11.2v1.4a1.4 1.4 0 0 0 1.4 1.4h8a1.4 1.4 0 0 0 1.4-1.4v-1.4"/>',
    "plus": '<path d="M8 3.2v9.6M3.2 8h9.6"/>',
    "alert": '<path d="M8 2.4 14.3 13H1.7z"/><path d="M8 6.5v3.1"/><circle cx="8" cy="11.3" r="0.55"/>',
    "info": '<circle cx="8" cy="8" r="5.9"/><path d="M8 7.4v3.9"/><circle cx="8" cy="5.2" r="0.55"/>',
    "check": '<path d="m3.2 8.4 3.4 3.4 6.2-7"/>',
    "external": '<path d="M9.6 2.4h4v4M13.6 2.4 8.2 7.8"/>'
                '<path d="M12 9.4v3.1a1.1 1.1 0 0 1-1.1 1.1H3.5a1.1 1.1 0 0 1-1.1-1.1V5.1A1.1 1.1 0 0 1 3.5 4h3.1"/>',
    "clock": '<circle cx="8" cy="8" r="5.9"/><path d="M8 4.8V8l2.4 1.5"/>',
    "dot-empty": '<circle cx="8" cy="8" r="3.4"/>',
}


def icon(name: str, *, cls: str = "") -> str:
    """One icon as inline SVG.

    Inline rather than a sprite or an icon font: there are ~25 of them, they are
    tiny, and inlining means they inherit `currentColor` and need no second
    request. `aria-hidden` throughout — every icon here sits beside a real label
    or inside a control that has an accessible name, so announcing it would only
    duplicate what the label already says.
    """
    body = ICONS.get(name)
    if body is None:  # pragma: no cover - a typo'd name should be visible, not fatal
        return ""
    classes = f"icon {cls}".strip()
    # `data-glyph` lets the script swap one icon for another without knowing the
    # class names a caller happened to pass.
    return (
        f'<svg class="{classes}" data-glyph="{name}" viewBox="0 0 16 16" '
        f'aria-hidden="true" focusable="false">{body}</svg>'
    )


# =========================================================== navigation


class NavItem(NamedTuple):
    """One destination.

    `state` is `live` for a screen backed by working code, or `planned` for one
    that is not built. A planned item still routes — to a page that says which
    phase owns it and what exists today — because a nav link that does nothing
    is worse than one that explains itself. Nothing here fakes a finished
    screen.
    """

    key: str
    label: str
    href: str
    icon: str
    state: str = "live"
    phase: str = ""
    #: One line, shown on the planned screen. What the section will actually do.
    intent: str = ""
    #: The permission a person needs before this entry is rendered at all.
    #:
    #: Presentation only — the route inventory refuses the path regardless, and
    #: §31 is explicit that hiding is never the control. What it buys is that a
    #: viewer is not shown three links that will all refuse them.
    needs: str = ""


class NavGroup(NamedTuple):
    label: str
    items: tuple[NavItem, ...]


#: The navigation model, and the only place a section is declared.
#:
#: **Phase numbers come from the roadmap in `docs/architecture.html` §11, not from
#: a guess.** Four of them were wrong on first pass — Risk was labelled Phase 3
#: when Phase 3 is Benchmarks and Deep risk is Phase 4; Reports was Phase 6 when
#: Phase 6 is Scenarios and Deliverables is Phase 7; Activity and Strategies were
#: attributed to phases that describe something else entirely. A placeholder whose
#: whole purpose is to be honest about not existing cannot cite the wrong phase, so
#: `test_frontend.py` now checks every phase string against the document.
#:
#: Grouped rather than flat because the list is already past the length where a
#: flat column reads as a list of unrelated words, and grouping is how an
#: operator learns where a new screen will live before it exists. The groups
#: follow the product's own shape — what you look at, what you build, who you
#: build it for, what you measure, what runs underneath.
SECTIONS: tuple[NavGroup, ...] = (
    NavGroup(
        "",
        (
            NavItem("models", "Models", "/models", "layers"),
            # The product owner's own label, kept rather than softened into a
            # synonym. It is the advisor's entry point to the stateless RCG risk
            # questionnaire -- NOT a client list, a client record or any part of
            # the Clients feature that was removed for compliance. It creates
            # nothing and stores nothing; `test_no_clients_feature.py` was
            # narrowed to permit exactly this one label at exactly this one href
            # and still refuses every other client-management surface.
            NavItem(
                "risk-profile",
                "New Client",
                "/risk-profile",
                "compass",
                needs="riskprofile.use",
            ),
            NavItem("discovery", "Discovery", "/discovery", "search"),
            NavItem("reports", "Reports", "/reports", "doc"),
        ),
    ),
    NavGroup(
        "",
        (
            # One row, not five. Before Phase 9 the rail carried Data spine, People,
            # API keys, Audit log and Settings as siblings of the analytical screens,
            # and the same four admin destinations appeared a second time inside the
            # account menu. The hub is server-rendered, so it is reachable with
            # scripting off — which is the reason the rail carried them at all — and
            # it puts each of them in exactly one place.
            NavItem("platform", "Platform", "/platform", "sliders"),
        ),
    ),
)


def _held_permissions() -> set[str]:
    """The permission values this caller holds, or an empty set outside a request.

    Absent a principal — the sign-in page, a test rendering the shell directly —
    nothing permission-gated is shown, which is the safe direction for a nav that
    is only a convenience anyway.
    """
    try:
        from ramos.platform.context import current_principal

        who = current_principal()
        if who is not None:
            return {p.value for p in who.permissions}
    except Exception:  # pragma: no cover - during partial imports
        pass
    return set()


def _nav_row(
    *,
    href: str,
    label: str,
    glyph: str,
    current: bool,
    state: str = "live",
    phase: str = "",
    token: str = "page",
) -> str:
    """One `.nav-item`. The single emission site for a navigation row.

    Both the global rail and the model workspace go through here, so the
    `aria-current="page"` convention, the planned-state markers and the icon
    placement cannot drift apart between the two levels. Before Phase 9 there was
    one nav and this was inlined; with two there had to be one function.
    """
    # `page` when this row IS the document, `true` when it marks the section the
    # document sits inside. Inside a model workspace the global rail is the second
    # case: `/models` is not the page the reader is on, and saying "page" about two
    # different rows — which is what the first version did, and on the Activity and
    # Reports screens the two did not even agree on the section — misinforms
    # assistive technology about where the reader is.
    mark_current = f' aria-current="{token}"' if current else ""
    planned = ' data-state="planned"' if state == "planned" else ""
    # The title carries the phase for a planned item, so hovering answers
    # "why is this quiet?" without spending a word of row width on it.
    hint = f' title="{esc(phase)} — not built yet"' if state == "planned" else ""
    mark = '<span class="soon" aria-hidden="true"></span>' if state == "planned" else ""
    note = (
        f'<span class="u-sr"> ({esc(phase)}, not built yet)</span>'
        if state == "planned"
        else ""
    )
    # `aria-label` on the anchor, not only the visible label inside it. The
    # collapsed rail hides `.label` with `visibility: hidden`, which takes it out
    # of the accessibility tree as well as off the screen — so without this every
    # row in a collapsed rail announced itself as "link, blank".
    return (
        f'<a class="nav-item" href="{href}" aria-label="{esc(label)}"'
        f'{mark_current}{planned}{hint}>'
        f'{icon(glyph)}<span class="label">{esc(label)}{note}</span>{mark}</a>'
    )


def _nav_html(active: str) -> str:
    """The global navigation: four destinations and the platform hub.

    Group labels are empty in `SECTIONS` since Phase 9 — with five rows there is
    nothing to disambiguate, and a heading over a single row is noise. The empty
    label is honoured rather than rendered as an empty element, because an empty
    `.u-label` still occupies its margin.
    """
    held = _held_permissions()
    # Inside a model, the global row that is current is Models — whatever key the
    # delegated screen happened to pass. Activity and Reports pass "reports", so
    # without this the rail highlighted Reports while the workspace beneath it
    # highlighted Activity, and the two disagreed about where the reader was.
    ws = workspace.active()
    if ws is not None:
        active = "models"
    token = "true" if ws is not None else "page"
    groups = []
    for group in SECTIONS:
        items = [
            _nav_row(
                href=it.href,
                label=it.label,
                glyph=it.icon,
                current=it.key == active,
                state=it.state,
                phase=it.phase,
                token=token,
            )
            for it in group.items
            if not (it.needs and it.needs not in held)
        ]
        if not items:
            continue
        heading = (
            f'<span class="u-label">{esc(group.label)}</span>' if group.label else ""
        )
        groups.append(f'<div class="nav-group">{heading}{"".join(items)}</div>')
    return "".join(groups)


def _workspace_html() -> str:
    """The open model's own navigation, or nothing.

    Read from the ambient workspace rather than taken as an argument, because the
    twelve screens this has to appear above all call `page()` themselves, several
    layers below any route that knows which model is open. Threading a parameter
    through twelve render functions would have meant editing twelve modules to add
    a navigation element, and missing one would have shown a model workspace with
    no way out of it.

    Rows are gated on the same permission the corresponding route requires. That
    is a courtesy, not a control: `platform.routes.ACCESS` refuses the path
    whether or not the row was drawn.
    """
    ws = workspace.active()
    if ws is None:
        return ""

    held = _held_permissions()
    groups = []
    for group in workspace.WORKSPACE_NAV:
        items = [
            _nav_row(
                href=workspace.href(ws.model_id, it.suffix),
                label=it.label,
                glyph=it.icon,
                current=it.key == ws.section,
            )
            for it in group.items
            if not (it.needs and it.needs not in held)
        ]
        if not items:
            continue
        heading = (
            f'<span class="u-label">{esc(group.label)}</span>' if group.label else ""
        )
        groups.append(f'<div class="nav-group">{heading}{"".join(items)}</div>')

    draft = (
        '<span class="ws-state" title="A draft: not in use yet">Draft</span>'
        if ws.is_draft
        else ""
    )
    return f"""
<div class="ws-nav">
  <a class="ws-back" href="/models" aria-label="All models">
    {icon("chevron-right")}<span>All models</span></a>
  <div class="ws-head">
    {icon("folder", cls="ws-icon")}
    <h2 class="ws-name" title="{esc(ws.name)}">{esc(ws.name)}</h2>
    {draft}
  </div>
  <nav class="ws-body" aria-label="{esc(ws.name)} sections">{"".join(groups)}</nav>
</div>
"""


def section_of(key: str) -> NavItem | None:
    for group in SECTIONS:
        for item in group.items:
            if item.key == key:
                return item
    return None


# ============================================================ formatting


def esc(value: object) -> str:
    return html.escape("" if value is None else str(value))


def humanize(token: object) -> str:
    """A config token, read as language rather than as the enum it is stored as.

    `total_return` -> `total return`, `3month` -> `3-month`. Storage uses
    identifiers; a screen shows words.
    """
    text = str(token or "").replace("_", " ").strip()
    if text.endswith("month") and text[:-5].isdigit():
        return f"{text[:-5]}-month"
    return text


def title_case(token: object) -> str:
    """A token as a sentence-leading label: `weight_model` -> `Target weights`
    falls to `mode_label`; this is the generic fallback."""
    text = humanize(token)
    return text[:1].upper() + text[1:] if text else "—"


#: Re-exported, not declared. Phase 7 composes reports outside this module and
#: has to render the same absence marker; two declarations of one dash produced
#: an en dash there and an em dash here on the first attempt, in two renderings
#: of the same stored number.
DASH = fmt.DASH


def _number(value: object) -> float | None:
    """A real, finite float, or `None`.

    The guard the numeric formatters share. NaN and infinity are what a division
    by zero looks like once it has stopped being an error, and every one of the
    format specs below renders them as literal text: `nan%`, `inf`, `-inf`. The
    engine already refuses them at `Metric.of`, but the formatter is the last
    place a bad number can be stopped before a reader quotes it, so it stops them
    too rather than trusting the layer above.
    """
    return fmt.number(value)


def count(value: object) -> str:
    """An integer with thousands separators, or a dash. `48645` reads as a phone
    number; `48,645` reads as a quantity.

    Anything that is not a number becomes a dash, including a string. An earlier
    version passed non-numeric strings through, which meant a value that should
    have been a count but arrived as text — an error message threaded through a
    field, a bad row — printed as though it were legitimate content, in the one
    place whose job is to stop exactly that.
    """
    return fmt.count(value)


def pct(fraction: float | None, places: int = 2) -> str:
    """A fraction as percent. Weights are fractions on the wire and percent is a
    presentation unit, so the conversion happens here and only here."""
    return fmt.pct(fraction, places)


def decimal(value: float | None, places: int = 2) -> str:
    """A plain decimal. Delegates, like every formatter here."""
    return fmt.decimal(value, places)


def signed_decimal(value: float | None, places: int = 2) -> str:
    """A plain decimal that always shows its sign. Used for Greeks."""
    return fmt.signed_decimal(value, places)


def field_error(field: str, problem: str = "") -> tuple[str, str]:
    """Attributes and markup for a form field that was refused.

    Returns `(attributes, note)`. The attributes go on the `<input>`; the note goes
    after it. An empty problem yields two empty strings, so a call site can use this
    unconditionally.

    **A banner alone is not error identification.** WCAG 3.3.1 asks that the error
    be identified *at* the control, and somebody who tabs straight to a field gets
    nothing from a message at the top of the page. Phase 6 established this pattern
    on the Scenarios screen; it lives here now so the next screen inherits it rather
    than reimplementing it.
    """
    if not problem:
        return "", ""
    ident = f"e-{field}"
    attrs = f' aria-invalid="true" aria-describedby="{ident}"'
    note = f'<span class="field-error" id="{ident}">{esc(problem)}</span>'
    return attrs, note


def signed_pct(fraction: float | None, places: int = 2) -> str:
    """A fraction as percent, always carrying its sign.

    A change of +2.4% and one of -2.4% are different events, and a bare "2.4%"
    beside a colour is the colour-only cue §97 forbids. Delegates to
    `deliverables.format` like every other formatter here, so a figure on a screen
    and the same figure on a report cannot disagree in the last digit.
    """
    return fmt.signed_pct(fraction, places)


def ratio(value: float | None, places: int = 2) -> str:
    """A pure number: a Sharpe ratio, an index, a count of effective holdings.

    Separate from `pct` because these are not fractions of anything. A Sharpe of
    0.8 rendered as "80.00%" is not a rounding error, it is a different claim.
    """
    return fmt.ratio(value, places)


def money(value: float | None) -> str:
    return fmt.money(value)


def day(value: object) -> str:
    """A calendar day. ISO on purpose: these are data, they sit in sorted
    columns, and `29/12/2006` is ambiguous across the two locales most likely to
    read this."""
    if value is None or value == "":
        return DASH
    if isinstance(value, (date, datetime)):
        return value.date().isoformat() if isinstance(value, datetime) else value.isoformat()
    return esc(str(value)[:10])


_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def when(value: object) -> str:
    """A timestamp for a person: `18 Aug 2026, 08:17`.

    Not `2026-08-18T08:17:43.117482+00:00`. The microseconds and the offset are
    real and they are also not what "when was this last saved" means; the ISO
    form stays available from the JSON API.
    """
    if value is None or value == "":
        return DASH
    text = str(value)
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return esc(text[:16].replace("T", " "))
    return f"{stamp.day} {_MONTHS[stamp.month - 1]} {stamp.year}, {stamp:%H:%M}"


def years(start: object, end: object) -> str:
    """A span in years, to one decimal. `19.4y` is the fact; two dates are the
    evidence for it."""
    if not start or not end:
        return DASH
    try:
        a = start if isinstance(start, date) else date.fromisoformat(str(start)[:10])
        b = end if isinstance(end, date) else date.fromisoformat(str(end)[:10])
    except ValueError:
        return DASH
    return f"{(b - a).days / 365.25:.1f}y"


#: What the vendor writes when it did not classify a security. A literal in
#: two places is how two screens come to disagree about whether a security has
#: a sector, so `has_sector` is the only test and this is the only spelling --
#: and the spelling is now DERIVED from `marketdata.sectors.Sector` rather than
#: retyped here, through the one module that owns the question.
UNCLASSIFIED_SECTOR = classification.UNCLASSIFIED_SECTOR


def has_sector(sector: str | None) -> bool:
    """Whether the vendor actually classified this security."""
    return classification.has_vendor_sector(sector)


def sector_word(sector: str | None, ticker: str | None) -> str:
    """The word a sector cell SHOWS, escaped -- without the gap machinery.

    **`ticker` is REQUIRED, with no default, and that is the whole of the
    fix.** This is the second sector-rendering primitive in this module and it
    was the ticker-blind one: `sector_cell` consults the firm's own
    classification and this did not, so a future per-security caller reaching
    for it would have silently printed a vendor sector -- or the word
    `unclassified` -- for a fund the firm has its own name for, past every
    test in `test_pm_classifications.py`, because none of them would have been
    looking here. A parameter that cannot be omitted is how that stops being
    possible; a comment asking the next author to remember would not be.

    `sector_cell` wraps an absent sector in `absent()`, which emits a `title`,
    an `aria-describedby` and a visually-hidden sentence. That is right for a
    cell that is only text and wrong inside a link: the hidden sentence would
    be read as part of the link's own name, so the accessible name of a
    fund-detail link would be "unclassified: No canonical sector for this
    security. A fund carries no vendor sector; see sectors.py."
    """
    return esc(sector) if has_sector(sector) else "unclassified"


def sector_cell(sector: str | None, ticker: str | None = None) -> str:
    """A sector, or a marked gap where the vendor taxonomy has none.

    "Unclassified" is not a sector — it is the vendor failing to classify ETFs —
    and rendering it like a real one lets a data gap read as a finding.

    **`ticker` is how the firm's own classification reaches a cell**, and it is
    optional for one reason: a caller that has no ticker in scope is an
    AGGREGATE. The sector-breakdown bars and the Brinson attribution table pass
    none, because each of their rows is a sector summed over several holdings,
    and a product label has no business being one of those keys. A per-security
    row passes it and gets the firm's word where there is one.

    The label is rendered as the same `tag role` chip `classification_cell`
    uses, so the two surfaces are visibly one claim rather than two.
    """
    label = classification.classification_for(ticker)
    if label:
        return f'<span class="tag role">{esc(label)}</span>'
    if not has_sector(sector):
        return absent(
            "No canonical sector for this security. A fund carries no vendor "
            "sector; see sectors.py.",
            word="unclassified",
        )
    return esc(sector)


def basis_cell(basis: str | None) -> str:
    """Adjustment basis, expressed without borrowing health colour.

    `price-only` is the norm across this basket, so it stays plain text;
    `total-return` is the exception worth catching and `unknown` means
    quarantined. Neither is green or red: the vendor embedding dividends is not
    a quality judgement, and colouring it as one would be a claim the data does
    not support.
    """
    if basis == "total_return":
        return '<span class="tag exception">total-return</span>'
    if basis == "price_return":
        return '<span class="tag">price-only</span>'
    return '<span class="tag unknown">unknown</span>'


def conf_cell(confidence: str | None) -> str:
    """Classification confidence as an ordinal ramp, so it reads as a scale
    rather than as four unrelated words."""
    known = {"high", "moderate", "low", "none"}
    value = confidence if confidence in known else "none"
    return f'<span class="conf conf-{value}">{esc(confidence or DASH)}</span>'


def issue_label(code: object) -> str:
    """A data-quality issue code as a label, not as the identifier it is stored
    under.

    The store uses `family:subtype` — `bad_bar_removed:leading_outlier`. Printed
    raw that is two internal enums and three underscores in the middle of a data
    table. The exact code stays reachable: it is the cell's tooltip, and
    `/api/data-quality` returns it verbatim.
    """
    raw = str(code or "").strip()
    if not raw:
        return DASH
    family, _, subtype = raw.partition(":")
    label = family.replace("_", " ").strip()
    label = label[:1].upper() + label[1:]
    if subtype:
        label = f"{label} — {subtype.replace('_', ' ').strip()}"
    return f'<span title="{esc(raw)}">{esc(label)}</span>'


def detail_text(detail: object, limit: int = 150) -> str:
    """A flag's detail as a sentence, not as a serialized dict.

    The stored payload is a JSON object, and printing it raw put
    `{'close': 6.1683, 'detail': 'first close ...'}` on screen: Python repr
    syntax, truncated mid-word. The human-readable `detail` field is the whole
    point; the rest is machine context, available from the API.
    """
    if detail is None:
        return DASH
    if isinstance(detail, dict):
        text = str(detail.get("detail") or "").strip()
        if not text:
            text = ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in detail.items())
    else:
        text = str(detail)
    text = " ".join(text.split())
    text = _humanise_bases(text)
    if len(text) > limit:
        text = text[: limit - 1].rstrip(" ,.;:") + "…"
    return esc(text)


#: The two adjustment-basis storage values, and the words a reader uses for them.
#: Beside `MODE_LABELS` in spirit and for the same reason.
#:
#: These reach a screen through a flag's free-text payload rather than through a
#: column, which is how they slipped past the no-snake-case rule: the fallback
#: branch above humanises a dict's *keys* and its values are whatever the engine
#: wrote. A quarantined classification's notes read `ex-date: total_return (low)`,
#: and that string went to the Data spine verbatim. Caught by
#: `test_no_snake_case_in_visible_text`, which only fires when a security is
#: actually quarantined -- so it is invisible until it is not.
_BASIS_WORDS = {
    "total_return": "total-return",
    "price_return": "price-return",
}


def _humanise_bases(text: str) -> str:
    """Replace storage spellings of the adjustment basis with readable ones.

    A substitution rather than a lookup, because these arrive inside a sentence
    an engine composed. `total-return` is the spelling the Data spine's own
    legend and swatch already use, so this makes the prose agree with the key
    beside it rather than introducing a third form.
    """
    for stored, shown in _BASIS_WORDS.items():
        text = text.replace(stored, shown)
    return text


#: Storage values, and the words a person uses for them. A dict rather than a
#: `.replace("_", " ")` because "weight model" is not what an advisor calls it.
MODE_LABELS = {
    "weight_model": "Target weights",
    "position_actual": "Share quantities",
}

#: Keys are the stored `pf_rebalance` values verbatim. `none` reads as "Never" and
#: not as "None": in a dropdown, "None" is indistinguishable from an unset field,
#: and this one is a real policy — let the weights drift and never trade.
POLICY_LABELS = {
    "none": "Never rebalance",
    "monthly": "Monthly",
    "quarterly": "Quarterly",
    "semiannual": "Semi-annual",
    "annual": "Annual",
    "threshold": "On drift threshold",
}


def mode_label(value: object) -> str:
    key = getattr(value, "value", value)
    return MODE_LABELS.get(str(key), title_case(key))


def policy_label(value: object) -> str:
    key = getattr(value, "value", value)
    return POLICY_LABELS.get(str(key), title_case(key))


# ============================================================ components


def figure(
    label: str,
    value: str,
    *,
    note: str = "",
    sub: str = "",
    tone: str = "",
    lead: bool = False,
) -> str:
    """One cell of the figure band. `tone` is `zero`, `pos` or `neg`."""
    return (
        f'<div class="figure{" lead" if lead else ""}">'
        f'<span class="figure-k">{esc(label)}</span>'
        f'<div class="figure-v{f" {tone}" if tone else ""}"><span>{value}</span>'
        + (f'<span class="figure-note">{esc(note)}</span>' if note else "")
        + "</div>"
        + (f'<div class="figure-sub">{sub}</div>' if sub else "")
        + "</div>"
    )


def figures(cells: Iterable[str]) -> str:
    return f'<div class="figures">{"".join(cells)}</div>'


def panel(
    body: str,
    *,
    heading: str = "",
    meta: str = "",
    actions: str = "",
    foot: str = "",
    flush: bool = False,
) -> str:
    head = ""
    if heading or meta or actions:
        tail = f'<span class="meta">{meta}</span>' if meta else ""
        tail += f'<div class="actions">{actions}</div>' if actions else ""
        head = f'<div class="panel-head"><h2>{esc(heading)}</h2>{tail}</div>'
    inner = body if flush else f'<div class="panel-body">{body}</div>'
    tailer = f'<div class="panel-foot">{foot}</div>' if foot else ""
    return f'<section class="panel">{head}{inner}{tailer}</section>'


# ======================================================== time provenance
#
# One renderer, consuming `ramos.provenance.TimeBasis`. The markup is built here
# and the words are built by `deliverables.format`, which is the same division
# every number on these screens already follows.


def provenance(basis: object, *, chip: bool = True) -> str:
    """The caption that says when a figure was measured.

    Goes in `section(meta=...)`, in a `state_strip` pair, or beside a figure --
    the slots the screens already have, rather than a new band of chrome. The
    PM's requirement is that the time basis of every number be unambiguous, not
    that every cell repeat a date, so one caption governs the block beneath it.

    `None` renders nothing at all. A caption that cannot be built is an absence,
    and a placeholder like `window unknown` in a meta slot reads as a measured
    fact about an unknown window rather than as missing plumbing.
    """
    if basis is None:
        return ""
    kind = getattr(basis, "kind", None)
    if kind is prov.Basis.POINT_IN_TIME:
        text = fmt.window_phrase(as_of=basis.as_of)
    elif kind is prov.Basis.SCENARIO:
        text = fmt.window_phrase(
            label=basis.label,
            start=basis.start,
            end=basis.end,
            observations=basis.observations,
        )
    else:
        text = fmt.window_phrase(
            label=basis.requested_label,
            start=basis.start,
            end=basis.end,
            observations=basis.observations,
        )
    if not text:
        return ""
    out = f'<span class="prov">{esc(text)}</span>'
    # The chip carries a WORD, never only a colour -- a reader who cannot
    # distinguish the tone still reads "shortened".
    if chip and getattr(basis, "fell_back", False):
        out += ' <span class="chip warn">fell back to full history</span>'
    elif chip and getattr(basis, "shortened", False):
        out += ' <span class="chip warn">shorter than requested</span>'
    return out


def provenance_note(basis: object) -> str:
    """Why the measured window is not the requested one, when it is not.

    Returns plain sentences for `section(note=...)`. Empty whenever the window
    delivered what was asked for, because a note that appears every time teaches
    a reader to stop reading it.

    The cause is only ever stated from evidence. `TimeBasis.constraining` comes
    from `marketdata.calendar.align_series`, which knows exactly which
    securities' own histories set the floor; where that set is empty this says
    the window was short and does not guess why.
    """
    if basis is None or not getattr(basis, "is_span", False):
        return ""
    if basis.kind is prov.Basis.SCENARIO:
        return ""

    asked = basis.requested_label or "The selected window"
    if basis.fell_back:
        lead = (
            f"{asked} could not be measured over this book's shared history, so "
            "the whole shared history was measured instead and the figures below "
            "are for that longer window."
        )
    elif basis.shortened:
        wanted = fmt.long_day(basis.requested_start)
        lead = (
            f"Requested {asked} from {wanted}. Measured from "
            f"{fmt.long_day(basis.start)}, because that is where every holding's "
            "history overlaps."
        )
    else:
        return ""
    return " ".join(part for part in (lead, limiter_sentence(basis)) if part)


def limiter_sentence(basis: object) -> str:
    """Which securities set the window floor, when the engine can prove it.

    Separate from `provenance_note` so a screen can state it once at page level
    instead of under every section. Empty when nothing constrains the window or
    when the alignment did not record a constraint -- there is deliberately no
    fallback that infers a limiter from listing dates, because a plausible wrong
    name sends a reader to fix the wrong security.
    """
    names = tuple(getattr(basis, "constraining", ()) or ())
    if not names or getattr(basis, "start", None) is None:
        return ""
    shown = ", ".join(esc(str(n)) for n in names[:8])
    if len(names) > 8:
        shown += f" and {len(names) - 8} more"
    began = fmt.long_day(basis.start)
    if len(names) == 1:
        return (
            f"Shared history begins {began} because {shown} has no earlier "
            "stored observations."
        )
    return (
        f"Shared history begins {began} because {shown} have no earlier stored "
        "observations."
    )


def section(body: str, *, heading: str, meta: str = "", actions: str = "", note: str = "") -> str:
    tail = f'<span class="meta">{meta}</span>' if meta else ""
    tail += f'<div class="actions">{actions}</div>' if actions else ""
    tail_note = f'<p class="note">{note}</p>' if note else ""
    return (
        f'<section class="section"><div class="section-head"><h2>{esc(heading)}</h2>'
        f"{tail}</div>{body}{tail_note}</section>"
    )


def empty(title: str, body: str, *, actions: str = "") -> str:
    """An empty state that teaches the interface rather than reporting an absence.

    Left-aligned and carrying the action that resolves it. A centred "Nothing
    here" with an illustration spends the space on decoration where an
    instruction belongs.
    """
    act = f'<div class="actions">{actions}</div>' if actions else ""
    return f'<div class="empty"><b>{esc(title)}</b>{body}{act}</div>'


def callout(
    body: str, *, tone: str = "", icon_name: str = "", alert: bool = False
) -> str:
    """`tone` is "", `warn` or `crit`.

    `alert` adds `role="alert"`, which makes assistive technology announce the
    text rather than leave it to be found. Reserved for a message reporting
    something the reader tried and did not get — a refused submission, an
    unusable form — because a role that announces everything announces nothing.
    Ordinary explanatory callouts stay silent and are read in place.
    """
    glyph = icon(icon_name) if icon_name else ""
    cls = f"callout {tone}".strip()
    role = ' role="alert"' if alert else ""
    return f'<div class="{cls}"{role}>{glyph}<div class="body">{body}</div></div>'


# ------------------------------------------------------- shared, and overdue
#
# Five primitives that fifteen screen modules had each been hand-rolling. They
# are added here rather than a sixteenth time in `api/cockpit.py` because a
# vocabulary with no owner drifts: `docs/frontend-map.md` §7b already records
# `.chip`, `.tag` and `.segmented` markup written independently across the
# screens, and the class names are consumed by CSS and JS that nothing
# type-checks.
#
# The three existing single-line chart helpers in `api/app.py`, `api/analytics.py`
# and `api/comparison.py` are deliberately **not** refactored onto these. They
# render shipped screens, the markup is identical only by eye, and a consolidation
# that changed one of them by a pixel would be a visual regression on a screen
# nobody asked to change. The duplication is recorded in the frontend map instead.


#: `Evidence` value to the `.evidence` tone class Phase 6 established. The
#: mapping lives here, once, so a modelled figure cannot be tinted like a
#: measured one on a screen that built its own dictionary.
_EVIDENCE_TONE = {
    "observed": ("pos", "Observed"),
    "modeled": ("info", "Modeled"),
    "assumed": ("warn", "Assumed"),
    "absent": ("quiet", "Not available"),
}


def evidence_chip(kind: str, *, text: str = "") -> str:
    """What kind of claim a figure is, stated in a word rather than implied.

    Reuses Phase 6's `.evidence` block unchanged: an observed figure on the
    cockpit and an observed figure on the Scenarios screen must look identical,
    or the distinction stops being readable across the product.
    """
    tone, label = _EVIDENCE_TONE.get(kind, _EVIDENCE_TONE["absent"])
    return f'<span class="evidence {tone}">{esc(text or label)}</span>'


def bars(rows: Iterable[tuple[str, float, str]], *, scale: float = 0.0) -> str:
    """Proportion bars: label, value, formatted value. Two elements, no library.

    Scaled to the largest magnitude present rather than to 1.0, so a book whose
    largest sector is 12% still shows shape. Pass `scale` to fix the denominator
    when several bar groups must be comparable with each other.
    """
    items = list(rows)
    if not items:
        return ""
    top = scale or max((abs(value) for _, value, _ in items), default=0.0)
    if top <= 0.0:
        return ""
    out = []
    for label, value, shown in items:
        width = min(100.0, abs(value) / top * 100.0)
        negative = " negative" if value < 0 else ""
        out.append(
            f'<div class="bar-row"><span class="bar-k">{esc(label)}</span>'
            f'<span class="bar-track"><span class="bar-fill{negative}" '
            f'style="width:{width:.2f}%"></span></span>'
            f'<span class="bar-v u-num">{esc(shown)}</span></div>'
        )
    return f'<div class="bars">{"".join(out)}</div>'


def segmented(
    items: Iterable[tuple[str, str, bool]],
    *,
    label: str,
    count: str = "",
    wrap: bool = False,
) -> str:
    """A group of links that select one view. Real anchors, so it works with JS off.

    `items` is `(href, text, selected)`. The selected one carries
    `aria-current="true"` rather than `"page"`: these change what a panel shows,
    they do not navigate to a different destination, and `.segmented`'s styling
    already keys on `true`.

    `wrap` is not cosmetic. `inline-flex` with no wrapping is right for the two-
    and three-option cases the earlier phases used, and wrong past about five:
    eight options measured 607px inside a 390px viewport, which was the whole of
    the cockpit's horizontal overflow on a phone. Pass it for any set a reader
    could plausibly find longer than the content column.
    """
    parts = []
    for href, text, selected in items:
        mark = ' aria-current="true"' if selected else ""
        parts.append(f'<a href="{esc(href)}"{mark}>{esc(text)}</a>')
    if not parts:
        return ""
    tail = f'<span class="seg-count">{esc(count)}</span>' if count else ""
    cls = "segmented wrap" if wrap else "segmented"
    return (
        f'<div class="{cls}" role="group" aria-label="{esc(label)}">'
        f'{"".join(parts)}</div>{tail}'
    )


def disclosure(
    summary: str, body: str, *, open_: bool = False, cls: str = ""
) -> str:
    """Native `<details>`. The honest expand: no height animation, works with JS off.

    Animating a disclosure means animating `height`, which is a layout property
    and janks on a long body. The native element opens instantly and correctly,
    and the chevron rotation the CSS already carries is the whole affordance.

    `cls` adds classes beside `disclosure`, so a caller can make one compact or
    tone it without a second `<details>` idiom appearing in the tree. It is
    escaped like any other interpolated value -- `esc()` is manual here and a
    class name is no more trustworthy than a label.
    """
    state = " open" if open_ else ""
    extra = f" {esc(cls)}" if cls else ""
    return (
        f'<details class="disclosure{extra}"{state}>'
        f'<summary>{icon("chevron-right")}'
        f"{esc(summary)}</summary>"
        f'<div class="disclosure-body">{body}</div></details>'
    )


#: Ids for the described nodes `absent()` emits. Process-global and monotonic, so
#: two cells never collide inside one document or across two rendered
#: concurrently. `itertools.count.__next__` is a single C call under the GIL,
#: which is what makes that true without a lock -- and it is an implementation
#: detail rather than a guarantee, so it is written down here: a free-threaded
#: interpreter would need one. This application is a single process with no worker
#: queue, so a per-process counter is also never seen by two servers at once.
_ABSENT_SEQ = itertools.count(1)


def absent(reason: str = "", *, word: str = "") -> str:
    """One figure that is missing, inside a panel that is not.

    **The single localised-absence primitive, because there were three.** A whole
    section with nothing in it is `empty()`; a `Reading` with no value is
    `cockpit.reading_figure`'s own branch. Between them sat every table cell in the
    application, and each call site wrote its own: `<span class="quiet">{DASH}` in
    `stats.py`, `<span class="gap" title="...">{DASH}` in `cockpit.py`, and
    `<span class="st-leg-v gap">` in the stress card. Three names for one idea,
    chosen per call site, with the explanation attached in two different ways and
    sometimes not at all.

    **The reason is a described node, not a `title`.** That is the substantive
    change rather than the consolidation. A `title` on a non-interactive `<span>`
    is unreachable by keyboard, absent on touch, and spoken inconsistently -- so
    the one thing a reader needs when a number is missing was the one thing some
    readers could not get. `data_control` already solved this for the freshness
    chip; this applies the same answer everywhere a figure is absent: the text is
    a visually-hidden node and the cell points at it with `aria-describedby`.

    `word` overrides the dash for a cell that should say something instead of
    showing nothing -- "Not measured", "Not a fund". The dash stays the default
    because in a column of numbers it is the quietest true answer.
    """
    body = esc(word) if word else DASH
    if not reason:
        return f'<span class="gap">{body}</span>'
    ident = f"absent-{next(_ABSENT_SEQ)}"
    # **Both, and neither is redundant.** `.gap` carries `cursor: help`, so a
    # sighted mouse user is invited to hover -- and with only the hidden node they
    # got nothing back, which is a regression this primitive introduced for the
    # one group `title` did serve. The hidden node stays because `title` is
    # unreachable by keyboard, absent on touch, and spoken inconsistently.
    #
    # The colon is load-bearing too: `aria-describedby` on a non-focusable span is
    # not reliably announced as a *description*, so what actually reaches a screen
    # reader is the hidden text read in document order, straight after the dash.
    # Without a separator that runs together as one utterance.
    return (
        f'<span class="gap" title="{esc(reason)}" aria-describedby="{ident}">'
        f"{body}</span>"
        f'<span class="u-sr" id="{ident}">: {esc(reason)}</span>'
    )


def breakdown(
    rows: Sequence[tuple[str, float]],
    *,
    unit: str = "pct",
    residuals: int = 0,
) -> str:
    """A share-of-the-whole list: label, proportional bar, value.

    `bars()` draws the same shape and is kept for the callers that use it; this
    differs in one way that matters for an exposure table. `bars()` scales every
    row against the largest, which reads a book that is 40% in one place as though
    that place were the whole of it. Here the bar is the share itself, so a row at
    40% fills 40% of its track and the eye reads the residual as well as the rank.

    **`residuals` counts the trailing rows that describe what is *not* placed**, and
    it is a parameter rather than a CSS position rule. It began as
    `.bd-row:last-child`, which is only correct when a residual row is present and
    last -- and the size split appends none at all, so the faded "this is
    leftover" treatment landed on whichever real band happened to sort last. A
    measured band drawn as though it were unplaced weight is a colour asserting
    something false, which is worse than a colour that says nothing.

    The bars themselves are `aria-hidden`: the value is already in the adjacent
    text node, so the track duplicates it, and seventeen empty spans announced as
    blank stops is noise rather than information.
    """
    if not rows:
        return ""
    cells = []
    cut = len(rows) - max(0, residuals)
    for index, (label, share) in enumerate(rows):
        fraction = max(0.0, min(1.0, float(share)))
        shown = pct(fraction, 1) if unit == "pct" else decimal(fraction, 2)
        kind = " is-residual" if index >= cut else ""
        cells.append(
            f'<div class="bd-row{kind}"><span class="bd-k">{esc(label)}</span>'
            f'<span class="bd-track" aria-hidden="true"><span class="bd-fill" '
            f'style="--fill:{fraction:.4f}"></span></span>'
            f'<span class="bd-v u-num">{shown}</span></div>'
        )
    return f'<div class="breakdown">{"".join(cells)}</div>'


def coverage(share: float | None, *, label: str = "Data coverage") -> str:
    """How much of the book a figure speaks for, drawn as well as stated.

    `None` renders nothing at all. A coverage bar sitting at zero would read as
    "no data" for a figure whose coverage is simply not a meaningful question,
    which is the distinction `cockpit.Reading` exists to keep.

    Deliberately **not** the `.meter` block. That component's readout is
    `--t-figure`, 22px, because it was built for the builder's weight total where
    the number is the point. Here the number is a caption under a figure, and
    reusing a component sized for a different job would have been consistency in
    name only. It keeps `.meter`'s `--fill` scaleX convention so the two read as
    the same idiom at two sizes.
    """
    if share is None:
        return ""
    fraction = max(0.0, min(1.0, float(share)))
    cls = "coverage full" if fraction >= 0.999 else "coverage"
    return (
        f'<div class="{cls}">'
        f'<span class="u-label">{esc(label)}</span>'
        f'<span class="coverage-track"><span class="coverage-fill" '
        f'style="--fill:{fraction:.4f}"></span></span>'
        f'<span class="coverage-v u-num">{pct(fraction, 1)}</span></div>'
    )


#: Matches a `<th>` that has not already been given a scope. Applied to markup
#: this module generated, so the pattern only has to cover what `design.py` and
#: the screens emit — never arbitrary HTML.
_TH_WITHOUT_SCOPE = re.compile(r"<th(?![^>]*\bscope=)", re.IGNORECASE)


#: Matches an opening `<form>` tag that posts. Applied only to markup generated by
#: this application, so it does not have to cope with arbitrary HTML — the same
#: reasoning as `_TH_WITHOUT_SCOPE` above.
_POST_FORM = re.compile(
    r"""<form\b[^>]*\bmethod\s*=\s*["']post["'][^>]*>""", re.IGNORECASE
)


def with_csrf(markup: str) -> str:
    """Give every posting form in a page its CSRF token.

    **Done here, not at the call sites**, for exactly the reason `scope` is added
    inside `table()`. Twelve screens written across seven phases build their forms
    as f-strings, and Phase 8 made every one of those routes refuse a post that
    arrives without a token. Editing twelve files means the thirteenth form — the
    one somebody adds next month — silently 403s the first time it is submitted,
    and that bug reads to a user as "the button does nothing".

    Injecting in `page()` means a form cannot be written without a token, because
    the token is not something its author supplies.

    **Applied to the assembled document, not to the screen body.** It was the body
    for a long time and that was indistinguishable, because every posting form in
    the application was inside one. The first form in the chrome — the topbar's
    data-refresh control — went out with no token and was refused, since the shell
    is interpolated after the body has already been through here. A form in the
    shell is precisely the one whose author is least likely to have read this
    function, so the document is what gets scanned.

    A form that already carries one is left alone, so a screen that wants to place
    the field itself still can. When there is no session there is no token and
    nothing is injected: the sign-in form is the one posting form that runs
    without one, and it is classified `csrf=False` precisely because there is no
    session yet for a token to be bound to.
    """
    try:
        from ramos.api.security import current_csrf

        token = current_csrf()
    except Exception:  # pragma: no cover - during partial imports
        return markup
    if not token:
        return markup

    field = f'<input type="hidden" name="csrf_token" value="{esc(token)}">'

    def inject(match: "re.Match[str]") -> str:
        tag = match.group(0)
        # The pattern matches only the opening tag, so an existing token is found
        # by looking at what follows it rather than inside the match.
        start = match.end()
        closing = markup.find("</form>", start)
        inner = markup[start : closing if closing != -1 else len(markup)]
        return tag if 'name="csrf_token"' in inner else tag + field

    return _POST_FORM.sub(inject, markup)


def table(
    head: str,
    body: str,
    *,
    caption: str = "",
    sortable: bool = False,
    tall: bool = False,
    kv: bool = False,
    id: str = "",
) -> str:
    """A framed, scrollable table.

    `kv` marks a two-column key/value table, which has no `<thead>` and would
    otherwise fall back to the browser default for `<th>` — 13px bold sans, the
    heaviest text on the page, labelling values lighter than their own label. A
    row label is the same role as a column label and gets the same treatment.

    **`scope` is added here, not at the call sites.** Every `<th>` in this
    application is generated by an f-string somewhere, and forty-two of those
    call sites were emitting bare `<th>` tags. Without a scope a screen reader
    cannot associate a cell with its column heading, so a table reads as a flat
    run of numbers: "0.30 0.29 0.27" rather than "target 0.30, latest 0.29,
    contribution 0.27". Injecting it in the primitive fixes every table at once
    and leaves nothing for a new screen to forget — `<th>` in a `<thead>` gets
    `scope="col"`, and a `<th>` in the body of a key/value table gets
    `scope="row"`, which is what a row label is.

    `caption` names the table. Rendered visually hidden, because these tables sit
    under headings that already name them on screen; what was missing was an
    accessible name for a reader who reaches the table through a table-navigation
    shortcut and never sees the heading above it.
    """
    attrs = ' data-sortable=""' if sortable else ""
    ident = f' id="{id}"' if id else ""
    cls = ' class="kv"' if kv else ""
    # Built outside the f-string. Reusing the outer quote character inside an
    # f-string expression is Python 3.12 syntax, and this project targets 3.11 —
    # so on the documented minimum interpreter this line was a SyntaxError at
    # import, which takes down every screen in the product rather than one table.
    # It parsed here only because the development machine runs a newer one.
    columns = _TH_WITHOUT_SCOPE.sub('<th scope="col"', head)
    thead = f"<thead>{columns}</thead>" if head else ""
    # Unconditional, not gated on `kv`. A `<th>` in a body row is a row header
    # whatever shape the table is, and the gate meant that any table with both
    # column headers and a leading row label emitted `<th>` with no scope at all.
    # The substitution does nothing to a body built from `<td>`, which is every
    # table that has no row headers, so this is free where it does not apply.
    cells = _TH_WITHOUT_SCOPE.sub('<th scope="row"', body)
    cap = f'<caption class="u-sr">{esc(caption)}</caption>' if caption else ""
    return (
        f'<div class="table-wrap{" tall" if tall else ""}">'
        f"<table{cls}{ident}{attrs}>{cap}{thead}<tbody>{cells}</tbody></table></div>"
    )


def table_bar(left: str, *, filter_for: str = "", count_text: str = "") -> str:
    """The toolbar above a table, inside its frame so it reads as part of it."""
    search = ""
    if filter_for:
        search = (
            f'<div class="search">{icon("search")}'
            f'<input type="search" data-filter-for="{filter_for}" '
            f'aria-label="Filter rows" placeholder="Filter…"></div>'
        )
    counter = (
        f'<span class="count" data-filter-count="{filter_for}">{esc(count_text)}</span>'
        if count_text
        else ""
    )
    return f'<div class="table-bar">{search}{left}{counter}</div>'


def state_strip(pairs: Iterable[tuple[str, str]]) -> str:
    """The facts that are true of a whole screen, in the mono voice.

    Wide gaps between pairs and a word space inside one, so the pairs group.
    At a uniform gap they run together into one sentence — "basis total return
    rf 3-month" reads as five words rather than as two facts.
    """
    bits = "".join(
        f'<span><span class="k">{esc(k)}</span><b>{v}</b></span>' for k, v in pairs
    )
    return f'<div class="state-strip">{bits}</div>'


def page_head(
    title: str,
    *,
    qualifier: str = "",
    sub: str = "",
    strip: str = "",
    actions: str = "",
) -> str:
    qual = f' <span class="qualifier">{esc(qualifier)}</span>' if qualifier else ""
    subtitle = f'<div class="page-sub">{sub}</div>' if sub else ""
    right = ""
    if strip or actions:
        inner = strip + (f'<div class="actions">{actions}</div>' if actions else "")
        right = f'<div class="page-head-actions">{inner}</div>'
    return (
        f'<header class="page-head"><div><h1 class="page-title">{esc(title)}{qual}</h1>'
        f"{subtitle}</div>{right}</header>"
    )


def database_down(detail: str, *, title: str, section_key: str) -> str:
    """The screen every database-backed section falls back to when the store is gone.

    It names the two things that are actually wrong in practice — the URL and the
    service — rather than printing a driver exception and leaving the reader to
    work out which. The exception is still shown, because it is the only thing
    that distinguishes "wrong password" from "not running".

    Lives here rather than in one screen module because more than one screen needs
    it, and a second copy is how two screens end up telling a reader to check
    different things about the same outage.
    """
    body = page_head(title, sub="The application is running. Its database is not.")
    body += callout(
        "<b>Cannot reach PostgreSQL.</b> Every screen here reads from it, so nothing "
        "below can be shown until it answers."
        f'<p class="note" style="margin-top:var(--s-2)"><code>{esc(detail)}</code></p>',
        tone="crit",
        icon_name="alert",
    )
    body += section(
        empty(
            "Two things to check",
            "<code>DATABASE_URL</code> in <code>.env</code> points at the right database, "
            "and the PostgreSQL service is running "
            "(<code>Get-Service postgresql*</code> on this host). Then reload.",
            actions='<button type="button" class="btn primary" data-reload>'
            f'{icon("refresh")}<span class="btn-label">Reload</span></button>',
        ),
        heading="Recovery",
    )
    return page(
        body,
        title=f"{title} / {APP_NAME}",
        section=section_key,
        health=health_chip(False, detail),
    )


def workspace_crumb() -> str:
    """`Models / <name> / <section>` for the open model, or `""`.

    Built here rather than passed in. The thirteen delegated sections each call
    `page()` themselves, several layers below the route that knows which model is
    open, so a `crumb=` argument would have meant editing thirteen render functions
    to add a breadcrumb — and the one that got missed would have shown a workspace
    with no trail and no way to tell it was missing.

    A caller that passes its own `crumb` keeps it. The Overview does: it says
    `Models / <name>` rather than repeating the model's name as its own section.
    """
    ws = workspace.active()
    if ws is None:
        return ""
    item = workspace.item(ws.section)
    if item is not None and item.suffix:
        return crumbs(
            [("Models", "/models"), (ws.name, workspace.href(ws.model_id, ""))],
            item.label,
        )
    return crumbs([("Models", "/models")], ws.name)


def workspace_field(name: str = "portfolio", *, label: str = "Model") -> str:
    """The open model as a stated fact plus the hidden field that carries it.

    Returns `""` outside a workspace, so a call site reads:

        field = d.workspace_field() or <its own select>

    A `<select>` listing every model inside a workspace is worse than redundant:
    choosing a different one submits a form that renders another model's result
    while the rail, the breadcrumb and the heading all still name the first. The
    reader has no way to tell which of the two the figures belong to. Stating the
    model and carrying it in a hidden field keeps the form honest and keeps the one
    place a model is chosen — the Models list — the only one.
    """
    ws = workspace.active()
    if ws is None:
        return ""
    return (
        f'<div class="field field-fixed">'
        f'<span class="u-label">{esc(label)}</span>'
        f'<b>{esc(ws.name)}</b>'
        f'<input type="hidden" name="{esc(name)}" value="{esc(ws.model_id)}">'
        f"</div>"
    )


def workspace_action(default: str, suffix: str) -> str:
    """Where a form on a model screen should post or get.

    The workspace route when a model is open, the legacy path otherwise. A form
    inside a workspace that submits to `/risk` renders the right screen at the
    wrong URL: the rail loses the model, the breadcrumb loses its trail, and the
    reader's next click starts from the root of the product again.
    """
    ws = workspace.active()
    if ws is None:
        return default
    return workspace.href(ws.model_id, suffix)


def crumbs(trail: Iterable[tuple[str, str]], current: str) -> str:
    """Breadcrumbs in the top bar rather than on the page.

    They are wayfinding, not content: on the page they push the title down and
    compete with it for the first line, and in the bar they sit where the
    browser's own back button already is.
    """
    parts = []
    for label, href in trail:
        parts.append(f'<a href="{href}">{esc(label)}</a><span class="sep">/</span>')
    parts.append(f"<strong>{esc(current)}</strong>")
    return f'<nav class="crumbs" aria-label="Breadcrumb">{"".join(parts)}</nav>'


# ================================================================= shell

#: Runs before first paint, so the chosen theme and rail width are already
#: applied when the document renders. Deferring this to app.js would show one
#: frame of the light theme to a user who asked for dark, and would snap the
#: rail from expanded to collapsed on every load — both far more visible than
#: the cost of six lines of inline script.
_BOOT_SCRIPT = (
    "(function(){try{var p=JSON.parse(localStorage.getItem('ramos.ui')||'{}');"
    "var d=document.documentElement;"
    "if(p.theme&&p.theme!=='system')d.dataset.theme=p.theme;"
    "if(p.rail==='collapsed')d.dataset.rail='collapsed';"
    "}catch(e){}})();"
)

_BOOT = f"<script>{_BOOT_SCRIPT}</script>"


def boot_script_hash() -> str:
    """The CSP source expression permitting exactly the bootstrap above.

    Phase 8's Content-Security-Policy sets `script-src 'self'`, which blocks every
    inline script — including this one, and the browser check found it doing so:
    the theme flashed on every page load, which is the regression this script has
    existed since Phase 0 to prevent.

    A hash rather than `'unsafe-inline'`, which would permit *any* inline script
    and give up most of what the policy is for. Computed from the script's own text
    so the two cannot drift: change the bootstrap and the policy follows it, rather
    than silently blocking the new version.
    """
    import base64
    import hashlib

    digest = hashlib.sha256(_BOOT_SCRIPT.encode("utf-8")).digest()
    return f"'sha256-{base64.b64encode(digest).decode('ascii')}'"

_THEME_MENU = f"""
<div class="menu" id="theme-menu" role="menu" aria-label="Theme">
  <button type="button" class="menu-item" role="menuitemradio" aria-checked="false"
          data-theme-set="light">{icon("sun")}<span>Light</span></button>
  <button type="button" class="menu-item" role="menuitemradio" aria-checked="false"
          data-theme-set="dark">{icon("moon")}<span>Dark</span></button>
  <button type="button" class="menu-item" role="menuitemradio" aria-checked="false"
          data-theme-set="system">{icon("monitor")}<span>Match system</span></button>
</div>
"""

def _help_menu() -> str:
    """Reference links, built per request rather than once at import.

    The interactive API explorer is off unless a deployment turns it on, so its
    two entries are rendered only when the routes behind them exist. A menu that
    links to a 404 is the same defect as a nav item that goes nowhere, and this
    application already has a test asserting every link a screen renders is
    reachable — which is how the stale entries were caught.
    """
    from ramos.config import settings

    explorer = ""
    if settings.security.expose_docs:
        explorer = (
            f'<a class="menu-item" role="menuitem" href="/docs">{icon("code")}'
            "<span>API reference</span></a>"
        )
        openapi = (
            f'<a class="menu-item" role="menuitem" href="/openapi.json">{icon("doc")}'
            '<span>OpenAPI</span><span class="hint">JSON</span></a>'
        )
    else:
        openapi = ""

    return f"""
<div class="menu" id="help-menu" role="menu" aria-label="Reference">
  <a class="menu-item" role="menuitem" href="/architecture">{icon("book")}<span>Architecture</span></a>
  {explorer}
  <div class="menu-sep"></div>
  <a class="menu-item" role="menuitem" href="/api/health">{icon("pulse")}<span>Health</span>
     <span class="hint">JSON</span></a>
  {openapi}
</div>
"""


def _rail(active: str) -> str:
    return f"""
<aside class="rail" id="rail">
  <div class="rail-head">
    <img class="rail-logo" src="{asset("images/logo.png")}"
         width="259" height="135" alt="{esc(BRAND_NAME)}" decoding="async">
    <img class="rail-logo-compact" src="{asset("images/compact.png")}"
         width="133" height="133" alt="" aria-hidden="true" decoding="async">
  </div>
  <nav class="rail-body" aria-label="Sections">{_nav_html(active)}</nav>
  {_workspace_html()}
  {_docs_html()}
  <div class="rail-foot">
    <button type="button" class="btn ghost rail-toggle" aria-expanded="true"
            aria-controls="rail" title="Collapse the sidebar">
      {icon("panel-left")}<span class="btn-label">Collapse</span>
    </button>
  </div>
</aside>
"""


def _docs_html() -> str:
    """The Documentation block, imported late to keep the module graph acyclic.

    `api.documentation` renders its pages through `design.page`, so a top-level
    import here would close a cycle. Every other optional rail block in this
    file is reached the same way.
    """
    from ramos.api import documentation

    return documentation.rail_html()


def account_chip() -> str:
    """Who is signed in, which workspace, and the way out.

    Reads the principal from the request context rather than taking it as an
    argument: `page()` has about ninety call sites and none of them has a request
    to pass. A missed call site would render a signed-in page with no sign-out
    control, which is a worse failure than the coupling.

    The sign-out control is a form, not a link. A link would be a GET that changes
    state — which cannot carry a CSRF token, and which any image tag on any page
    could use to sign somebody out.
    """
    try:
        from ramos.platform.context import current_principal
    except Exception:  # pragma: no cover - during partial imports
        return ""

    who = current_principal()
    if who is None:
        return ""

    initials = "".join(
        part[0] for part in (who.user.display or "?").replace("@", " ").split()[:2]
    ).upper() or "?"

    return f"""
  <button type="button" class="btn ghost account-btn" data-menu="account-menu"
          aria-haspopup="menu" aria-expanded="false"
          aria-label="Account: {esc(who.user.display)} in {esc(who.tenant.name)}">
    <span class="avatar" aria-hidden="true">{esc(initials)}</span>
    <span class="account-who">
      <span class="account-name">{esc(who.user.display)}</span>
      <span class="account-tenant">{esc(who.tenant.name)}</span>
    </span>
  </button>
"""


def account_menu() -> str:
    """The account menu, rendered at body level like every other menu here.

    The script positions menus with `position: fixed` from the trigger's rectangle
    and opens them by setting `data-open`, so a menu must be a sibling of the
    others rather than nested in the bar — and must not carry `hidden`, which the
    script never removes.
    """
    try:
        from ramos.api.security import current_csrf
        from ramos.platform.context import current_principal
    except Exception:  # pragma: no cover - during partial imports
        return ""

    who = current_principal()
    if who is None:
        return ""

    role = f'<span class="chip bare role-{esc(who.role.value)}">{esc(who.role.label)}</span>'
    return f"""
<div class="menu" id="account-menu" role="menu" aria-label="Account">
  <div class="menu-head">
    <b>{esc(who.user.display)}</b>
    <span>{esc(who.user.email)}</span>
    <span>{esc(who.tenant.name)} &middot; {role}</span>
  </div>
  <a class="menu-item" role="menuitem" href="/settings">{icon("settings")}<span>Settings</span></a>
  {_platform_link(who)}
  <div class="menu-sep"></div>
  <form method="post" action="/logout" class="menu-form">
    <input type="hidden" name="csrf_token" value="{esc(current_csrf())}">
    <button type="submit" class="menu-item" role="menuitem">
      {icon("log-out")}<span>Sign out</span>
    </button>
  </form>
</div>
"""


def _platform_link(who: object) -> str:
    """One entry to the Platform hub, for a role that has something to do there.

    This used to be three entries — People, API keys, Audit log — repeating the
    three the rail already carried. The same destinations appeared twice in the
    chrome, and Phase 9 moved the rail's copy behind a single Platform row, so
    repeating them here would have restored the duplication a level down.

    Shown when a caller holds any one of the three, because the hub is worth
    opening then and the rows on it are filtered independently. A caller who holds
    none still reaches the hub from the rail — it carries Settings and the data
    spine for everybody — and does not need a second door to it from here.

    Presentation only. Every path behind the hub is enforced server-side by the
    route inventory; hiding a door is a courtesy to the person using the screen and
    is never what stops anybody reaching what is behind it (§31).
    """
    from ramos.platform.types import Permission

    admin = any(
        who.can(p)  # type: ignore[attr-defined]
        for p in (
            Permission.USER_MANAGE,
            Permission.APIKEY_MANAGE,
            Permission.AUDIT_READ,
        )
    )
    if not admin:
        return ""
    return (
        f'<a class="menu-item" role="menuitem" href="/platform">'
        f'{icon("sliders")}<span>Platform</span></a>'
    )


def _topbar(crumb_html: str, health: str) -> str:
    return f"""
<header class="topbar">
  <button type="button" class="btn ghost icon-only rail-toggle-mobile" aria-expanded="false"
          aria-controls="rail" aria-label="Open navigation">{icon("menu")}</button>
  {crumb_html}
  <span class="topbar-spacer"></span>
  <div class="search">
    {icon("search")}
    <input type="search" data-lookup aria-label="Find a security" placeholder="Find a security"
           autocomplete="off" spellcheck="false">
    <kbd>Ctrl K</kbd>
  </div>
  {data_control()}
  {health}
  <button type="button" class="btn ghost icon-only" data-menu="theme-menu" aria-haspopup="menu"
          aria-expanded="false" aria-label="Theme">{icon("sun", cls="glyph-sun")}{icon("moon", cls="glyph-moon u-hide")}</button>
  <button type="button" class="btn ghost icon-only" data-menu="help-menu" aria-haspopup="menu"
          aria-expanded="false" aria-label="Reference">{icon("book")}</button>
  {account_chip()}
</header>
"""


#: What each data state says, and how it is toned.
#:
#: `unknown` is deliberately not toned as a warning. A model with no securities
#: has no prices to be stale, and painting that amber would report an empty book
#: as a data problem.
_DATA_STATE: dict[str, tuple[str, str]] = {
    "current": ("", "Prices are current as far as this system has been told."),
    "stale": (
        "warn",
        "The latest stored price is more than four days old. Refresh to fetch "
        "what the provider has now.",
    ),
    "degraded": (
        "neg",
        "The last refresh did not reach every security in this model. The "
        "figures on screen are computed from what is stored, which is older "
        "than the provider has.",
    ),
    "unknown": ("quiet", "This model has no stored prices to be current about."),
}


def data_control() -> str:
    """Data currency, and the button that changes it. Inside a model only.

    Two facts and one action, and the two facts are kept apart on purpose.
    "Prices through 17 Aug" is a property of the stored data and is true whether
    or not anybody has ever pressed refresh. "Refreshed 14:42" is a property of
    the last act. A control that showed only the second would say "refreshed four
    minutes ago" over a price series that stopped last Tuesday, which is the
    specific thing §4 forbids.

    It is a real `<form method="post">`, so `with_csrf` injects the token and the
    whole thing works with scripting off: the browser posts, the handler runs the
    refresh, and the redirect brings the reader back to the page they were on with
    the control showing the new state. `app.js` adds a busy state on top of that
    and nothing else — the enhancement cannot be the mechanism.

    The Excel link is here, and not on a screen of its own, because it is the
    other half of this control. The refresh brings the model's data in; the export
    takes that same data out, and the workbook it produces is a reading of exactly
    what the readout to its left is describing. Two actions on one subject read as
    one group — which is also why it is grouped in markup rather than dropped into
    the topbar as a fifth icon button beside the theme and help menus, where it
    would have been a fourth unrelated thing rather than the end of a workflow.

    It is a posting form, not a link, and that changed with fresh-on-export. One
    click now spends around a hundred and fifty outbound requests on the
    deployment's one shared vendor credential and writes prices, corporate
    actions, fund composition and volatility, so a GET would be triggerable by
    any page anywhere through an `<img>` or a link prefetch — and the middleware
    will not ask for a CSRF token on a method it treats as safe. `page()`'s
    document-wide `with_csrf` gives the form its token. It still works with
    scripting off; what it can no longer be is bookmarked, which is the price of
    it being an action rather than a read.

    Outside a workspace this renders nothing. There is no model to be current
    about on a root screen, and a refresh button with no scope is a button that
    has to guess.
    """
    ws = workspace.active()
    if ws is None:
        return ""
    state = ws.data_state or "unknown"
    tone, why = _DATA_STATE.get(state, _DATA_STATE["unknown"])
    through = (
        f'<b>{esc(day(ws.price_through))}</b>'
        if ws.price_through
        else '<b class="quiet">no prices</b>'
    )
    last = ""
    if ws.refreshed_at:
        # All five statuses, and the default matters. With only three mapped, a
        # `refused` run — a click inside the cooldown, which fetched nothing —
        # fell through to "Refreshed" and reported a refresh that did not
        # happen. That is the same class of lie as showing a failure as current.
        word = {
            "updated": "Refreshed",
            "partial": "Partial",
            "failed": "Failed",
            "nothing": "Nothing to refresh",
            "refused": "Refresh declined",
        }.get(ws.refresh_status, "Last attempt")
        last = (
            f'<span class="fr-last" title="Last on-demand refresh of this model">'
            f"{esc(word)} {esc(when(ws.refreshed_at))}</span>"
        )
    action = workspace.item(ws.section)
    suffix = action.suffix if action is not None else ""
    dot = (
        " bad"
        if state == "degraded"
        else (" warn" if state == "stale" else "")
    )
    # The explanation was in a `title` on a non-interactive `<span>`, which is
    # unreachable by keyboard, absent on touch, and inconsistently spoken. It is
    # now a visually-hidden node the readout points at with `aria-describedby`,
    # so the sentence is available to everybody rather than to a mouse.
    described = f"fresh-why-{esc(ws.model_id)[:8]}"
    return f"""<div class="datagroup">
<form class="freshness" method="post" data-refresh
      action="{workspace.href(ws.model_id, "/refresh")}">
  <input type="hidden" name="back" value="{esc(suffix)}">
  <span class="fr-state{" " + tone if tone else ""}" aria-describedby="{described}">
    <span class="dot{dot}"></span>
    <span class="fr-k">Prices</span>{through}</span>
  <span class="u-sr" id="{described}">{esc(why)}</span>
  {last}
  <button type="submit" class="btn ghost icon-only fr-go"
          title="Refresh market data for this model">
    {icon("refresh")}<span class="u-sr">Refresh market data for this model</span></button>
  <!-- `aria-busy` on the button is a state assistive technology can query and
       mostly does not announce, so the spinning icon had no spoken equivalent
       across a round trip measured in seconds. This is what `app.js` writes
       into. Empty on load: a live region with content in it at parse time is
       either ignored or read twice. -->
  <span class="u-sr" role="status" data-refresh-status></span>
</form>
<form class="fr-xl" method="post" data-export
      action="{workspace.href(ws.model_id, "/export.xlsx")}">
  <!-- A form, not a link, and the reason is that this download is no longer a
       read. It refreshes this model's market data first, which spends vendor
       quota and writes to the data spine, so it needs a method the middleware
       will ask a CSRF token for. See `pipeline.export.export`. -->
  <button type="submit" class="btn ghost" data-pending-label="Refreshing…"
          title="Refresh this model's market data, then download the client Excel workbook">
    {icon("download")}<span class="btn-label fr-xl-k">Excel</span>
    <!-- The visible label is hidden below 980px, and a name a media query can
         remove is not a name. `title` is the browser's last resort: unreachable
         by keyboard, absent on touch, inconsistently spoken — the same reason
         the freshness readout above it stopped relying on one. This is never
         hidden. -->
    <span class="u-sr">Download the client Excel workbook for this model</span>
  </button>
  <!-- A success is a file download, so nothing navigates and there is no page
       change for assistive technology to announce; a refusal redirects and is
       announced by the callout it lands on. This is what `app.js` writes into
       while the request is in flight. Empty at parse time, because a live
       region that already has content is either ignored or read twice. -->
  <span class="u-sr" role="status" data-export-status></span>
</form>
</div>"""


def health_chip(ok: bool, detail: str = "") -> str:
    """Database reachability, in the top bar on every screen.

    It belongs in the chrome rather than on one page: every screen here reads
    from Postgres, so "the database is gone" explains whatever else looks wrong,
    and finding that out by navigating to a status page is finding out late.

    The positive word was `live`, and it was wrong in a way that mattered. This
    chip knows one thing — that a connection to Postgres was opened — and `live`
    sitting in the top right of a market-data application reads as a claim about
    the prices. It was read that way. `connected` is what it has always meant, and
    the claim about the prices is now made, with a date, by `data_control` next
    door, which is the only thing in the chrome that can support one.
    """
    if ok:
        return (
            '<span class="chip bare" title="Connected to the database">'
            '<span class="dot"></span>connected</span>'
        )
    return (
        f'<span class="chip neg" title="{esc(detail) or "Database unreachable"}">'
        '<span class="dot bad"></span>no database</span>'
    )


def page(
    body: str,
    *,
    title: str = APP_NAME,
    section: str = "",
    crumb: str = "",
    health: str = "",
    scripts: Iterable[str] = (),
    chrome: bool = True,
) -> str:
    """The shell. Every screen is this plus a body.

    `lang` and a real `<title>` are not decoration: the title is what a browser
    tab, a bookmark and a history entry show, and this is a tool with a dozen
    screens open at once.

    `chrome=False` drops the rail, the topbar, the skip link and the menus,
    leaving the document and its stylesheets. Phase 7's printable report uses it:
    a report is a document rather than a screen, and printing one with the
    navigation hidden by a print rule still leaves the navigation in the
    accessibility tree, in the tab order and in anything that reads the page
    without a stylesheet. Removing it is different from hiding it, and for a
    document meant to leave the building it is the right difference.
    """
    extra = "".join(
        f'<script src="{asset(src)}" defer></script>' for src in scripts
    )
    # Phase 9: a model screen gets its trail from the shell unless it built one.
    # See `workspace_crumb` for why this is not a parameter.
    if not crumb:
        crumb = workspace_crumb()
    if not chrome:
        return with_csrf(
            f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>{esc(title)}</title>
{_icon_links()}
<link rel="stylesheet" href="{asset("css/tokens.css")}">
<link rel="stylesheet" href="{asset("css/base.css")}">
<link rel="stylesheet" href="{asset("css/components.css")}">
<link rel="stylesheet" href="{asset("css/screens.css")}">
{_BOOT}
</head>
<body class="bare">
<main class="content document" id="main">
{body}
</main>
{extra}
</body>
</html>"""
        )
    # The whole document, not the body: the topbar and the rail are assembled
    # below this point, so a form in the chrome would otherwise never be reached.
    return with_csrf(
        f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark">
<title>{esc(title)}</title>
{_icon_links()}
<link rel="stylesheet" href="{asset("css/tokens.css")}">
<link rel="stylesheet" href="{asset("css/base.css")}">
<link rel="stylesheet" href="{asset("css/shell.css")}">
<link rel="stylesheet" href="{asset("css/components.css")}">
<link rel="stylesheet" href="{asset("css/screens.css")}">
{_BOOT}
</head>
<body>
<a class="skip" href="#main">Skip to content</a>
<div class="route-progress" aria-hidden="true"></div>
<div class="app">
{_rail(section)}
<div class="scrim" aria-hidden="true"></div>
<div class="main">
{_topbar(crumb, health)}
<main class="content" id="main">
{body}
</main>
</div>
</div>
<div class="menu" id="lookup-results" role="listbox" aria-label="Security lookup results"></div>
{_THEME_MENU}
{_help_menu()}
{account_menu()}
<script src="{asset("js/app.js")}" defer></script>
{extra}
</body>
</html>"""
    )


# ---------------------------------------------------------------------------
# Retained for the screens that still call it. `page()` renders the rail itself
# from SECTIONS, so a per-screen nav fragment no longer exists; this keeps the
# old call sites honest rather than silently emitting a second navigation.
def nav(active: str = "") -> str:  # pragma: no cover - compatibility shim
    return ""
