"""The two documentation destinations in the rail: User Manual, Important Disclosures.

**Neither is a static file served from the public asset tree, and that is the
point.** `/static` is mounted without authentication because it carries CSS,
JavaScript and the logo; an internal PDF placed there would be readable by
anybody who guessed the URL. These live outside it, behind the ordinary route
inventory, and are classified in `platform.routes.ACCESS` like every other path.

Two rules this module exists to keep:

**The link is not the access control.** Hiding a rail row from a role that may
not read a document leaves the route open to anybody who types it. The route is
what refuses; the rail only decides what is worth offering.

**There is no file-path parameter anywhere here.** The two documents are named
by two constants and reached by two fixed routes. A `/<name>.pdf` route with a
filename in it is a traversal bug waiting for somebody to normalise a path
wrongly, and it buys nothing when the catalogue has two entries.
"""

from __future__ import annotations

import logging
from pathlib import Path

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse, Response

from ramos.advisor import disclosure
from ramos.api import design as d
from ramos.api.design import esc, icon

log = logging.getLogger(__name__)

router = APIRouter(tags=["screens"])

#: Where approved documents live: inside the package, so `git archive` ships
#: them with the application and the EC2 host needs no document tooling of any
#: kind -- no Word, no LibreOffice, no converter. The bytes are already a PDF.
#: Deliberately NOT under `api/static/`, which is mounted anonymously.
DOCS_DIR = Path(__file__).resolve().parent / "assets" / "docs"

#: The user manual's filename, if and when one is cleared for publication.
USER_MANUAL_FILE = "ramos-dashboard-user-manual.pdf"

#: The Compliance Review Memorandum. Named for what it IS. It arrived as
#: `ramos-important-disclosures.pdf`, which reads like an approved disclosure
#: document and is not one -- its own embedded title is "Ramos Platform
#: Compliance Review Memorandum". Renaming it here is not tidiness: the filename
#: travels in `Content-Disposition` and is what a reviewer sees when they save
#: it, so the misleading name would have outlived this application.
COMPLIANCE_MEMO_FILE = "ramos-compliance-review-memorandum.pdf"

#: The permission the memorandum is gated on. **Not a new role**, and not an
#: exact fit -- see `rail_html` and the module README for what this cannot
#: express. `AUDIT_READ` is the nearest existing permission whose meaning is
#: "may read the platform's oversight material rather than operate it", and it
#: is held by ADMIN and OWNER only.
COMPLIANCE_MEMO_PERMISSION = "audit.read"


def user_manual_path() -> Path:
    return DOCS_DIR / USER_MANUAL_FILE


def compliance_memo_path() -> Path:
    return DOCS_DIR / COMPLIANCE_MEMO_FILE


def compliance_memo_published() -> bool:
    return compliance_memo_path().is_file()


def user_manual_published() -> bool:
    """Whether a cleared manual is actually shipped in this build.

    A fact about the artifact, not a setting. The file is either in the package
    or it is not, so a build that was cut before the document was approved
    cannot claim otherwise.
    """
    return user_manual_path().is_file()


def _pdf(path: Path, filename: str) -> Response:
    """One PDF, inline, uncacheable.

    `inline` rather than `attachment`: the reader asked to look at a document,
    not to collect a file. `no-store` because these are internal documents and
    a shared or proxied cache holding one is a copy outside the access control
    that served it.
    """
    try:
        body = path.read_bytes()
    except OSError:
        log.exception("documentation: %s could not be read", path.name)
        raise HTTPException(404, "Not found.") from None
    return Response(
        content=body,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{filename}"',
            "Cache-Control": "no-store, private",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/docs/user-manual", response_class=Response)
def user_manual() -> Response:
    """The Ramos Dashboard User Manual, for signed-in staff.

    404 when no cleared manual is in this build. Deliberately the same answer a
    caller gets for any path that is not there: "this document is not published"
    and "there is no such document" are one answer, which is the convention
    §19 already sets for a model somebody may not read.
    """
    if not user_manual_published():
        return _pending()
    return _pdf(user_manual_path(), USER_MANUAL_FILE)


@router.get("/docs/compliance-memorandum", response_class=Response)
def compliance_memorandum() -> Response:
    """The Compliance Review Memorandum. **Confidential draft, restricted.**

    Classified `AUDIT_READ` in the route inventory, so ADMIN and OWNER reach it
    and MEMBER and VIEWER are refused by the middleware before this function
    runs. The rail row is hidden from roles that cannot read it, but that is a
    courtesy -- the route is the control, and typing the path gains nothing.

    It is NOT the Important Disclosures text and must never be presented as it.
    One is the firm's own client-facing disclosure; this is an internal review
    document that has not been approved for any audience beyond the people
    conducting that review.
    """
    if not compliance_memo_published():
        raise HTTPException(404, "Not found.")
    return _pdf(compliance_memo_path(), COMPLIANCE_MEMO_FILE)


@router.get("/docs/disclosures", response_class=HTMLResponse)
def disclosures() -> str:
    """Important Disclosures, as a page rather than a file.

    **The text is the one `advisor/disclosure.py` already holds**, verbatim from
    the firm's own workbook cell C33, which is the same string the advisor model
    sheet renders and the Excel export carries. Not a second copy: a disclosure
    that exists twice is one that will be updated once.

    A page and not a PDF because no compliance-approved standalone PDF has been
    supplied. Generating one here would mean this application deciding what an
    approved disclosure document looks like, which is not its decision to make.
    """
    body = (
        d.page_head(
            disclosure.ADVISER_DISCLOSURE_HEADING,
            sub="The disclosure that accompanies every Ramos model presentation.",
        )
        + '<section class="section doc-page">'
        + f'<p class="doc-body">{esc(disclosure.ADVISER_PRESENTATION_DISCLOSURE)}</p>'
        + '<p class="doc-meta">This is the same text shown at the foot of every '
        "advisor model sheet and written into the client Excel workbook. "
        f"Disclosure version {esc(disclosure.ADVISER_DISCLOSURE_VERSION)}"
        f" &middot; presentation {esc(disclosure.ADVISER_PRESENTATION_VERSION)}.</p>"
        + "</section>"
    )
    return d.page(
        body,
        title=f"{disclosure.ADVISER_DISCLOSURE_HEADING} / {d.APP_NAME}",
        section="",
        crumb=d.crumbs([], disclosure.ADVISER_DISCLOSURE_HEADING),
    )


def _pending() -> Response:
    """What a reader sees when the manual is not in this build.

    A screen with the application around it rather than a bare 404 body, and it
    says which of the two situations this is -- the convention
    `api/monitoring.py` established for a refusal.
    """
    body = (
        d.page_head("User Manual", sub="Not published in this build.")
        + d.callout(
            "The Ramos Dashboard User Manual has not been cleared for "
            "publication, so it is not included in this release. It will "
            "appear here once an approved version ships.",
            icon_name="info",
        )
    )
    return HTMLResponse(
        d.page(
            body,
            title=f"User Manual / {d.APP_NAME}",
            section="",
            crumb=d.crumbs([], "User Manual"),
        ),
        status_code=404,
    )


def rail_html() -> str:
    """The Documentation block at the foot of the rail.

    Both rows always render. The manual's row points at a route that answers
    honestly whether or not the document is in the build, because a link that
    appears and disappears between releases reads as a feature that broke.

    `target="_blank"` with `rel="noopener"`: the reader keeps the dashboard they
    were on, which is the whole request, and `noopener` stops the opened tab
    holding a handle on this one.
    """
    rows = [
        ("/docs/user-manual", "User Manual", "book", ""),
        ("/docs/disclosures", "Important Disclosures", "doc", ""),
    ]
    # The memorandum's row appears only for a caller who may open it. Hiding it
    # is NOT the access control -- `platform.routes` refuses the path for every
    # other role -- it just keeps an unusable row out of most people's rail.
    from ramos.api.design import _held_permissions

    if COMPLIANCE_MEMO_PERMISSION in _held_permissions():
        rows.append(
            (
                "/docs/compliance-memorandum",
                "Compliance Review Memorandum",
                "shield",
                "Confidential draft",
            )
        )
    # `<span class="label">` and an `aria-label`, matching `design._nav_row`
    # exactly. The collapsed rail hides `.nav-item .label` and nothing else, so
    # a bare `<span>` would leave both captions visible and overflowing a rail
    # that has collapsed to its icon width. The accessible name carries the
    # new-tab warning, which is where a screen reader expects it.
    items = "".join(
        f'<a class="nav-item doc-link" href="{href}" target="_blank" '
        f'rel="noopener" aria-label="{esc(label)}'
        f'{f" ({esc(tag)})" if tag else ""} (opens in a new tab)">'
        f'{icon(glyph)}<span class="label">{esc(label)}'
        + (f'<span class="doc-tag">{esc(tag)}</span>' if tag else "")
        + "</span></a>"
        for href, label, glyph, tag in rows
    )
    return (
        '<nav class="rail-docs nav-group" aria-labelledby="rail-docs-h">'
        '<p class="u-label" id="rail-docs-h">Documentation</p>'
        f"{items}</nav>"
    )
