"""API smoke tests.

Written after `/architecture` silently 404'd in the browser: the module derived the repo
root with `parents[4]`, correct in `config.py` but off by one in `api/app.py`, which sits
a directory deeper. Nothing failed loudly — the route just returned 404. Path resolution
and route wiring need a test precisely because they fail quietly.
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")

from fastapi.testclient import TestClient  # noqa: E402

from ramos.api.app import _issue_cell, app  # noqa: E402
from tests.authenticated import signed_in  # noqa: E402
from ramos.api.design import DASH  # noqa: E402
from ramos.config import DOCS_DIR, ENGINE_VERSION, settings  # noqa: E402


@pytest.fixture(scope="module")
def client():
    # Phase 8: every screen and JSON route requires a signed-in caller. This signs
    # in through the real /login route — there is no test-only way past the
    # middleware, deliberately.
    with signed_in() as c:
        yield c


# ------------------------------------------------------- no database required


def test_repo_root_resolves_to_the_actual_docs_directory():
    """The regression itself: DOCS_DIR must point at a real docs folder."""
    assert DOCS_DIR.is_dir(), f"DOCS_DIR does not exist: {DOCS_DIR}"
    assert (DOCS_DIR / "architecture.html").is_file()


def test_health_reports_engine_version(client):
    """The engine version and the conventions moved behind a login.

    `/api/health` is the one route a tunnel or a service manager can probe, and
    neither can hold a credential — so it answers liveness and nothing else. The
    build it is running, whether a vendor key is configured and which analytic
    conventions are in force were all reconnaissance for an anonymous caller,
    and on a bad day the payload also carried the driver's own connection error,
    which names the host, the port and the rejected role.

    The detail is unchanged; it is at `/api/health/detail`, and the assertions
    below are the same ones, made where they belong.
    """
    public = client.get("/api/health")
    assert public.status_code == 200
    assert set(public.json()) == {"status"}, "the public probe grew a field again"

    resp = client.get("/api/health/detail")
    assert resp.status_code == 200
    body = resp.json()
    assert body["engine_version"] == ENGINE_VERSION
    assert "database" in body
    # Conventions must be exposed: every number depends on them.
    assert body["conventions"]["trading_days_per_year"] == 252


def test_architecture_document_is_served(client):
    resp = client.get("/architecture")
    assert resp.status_code == 200, "the architecture doc must resolve, not 404"
    assert "text/html" in resp.headers["content-type"]
    assert len(resp.content) > 10_000


def test_findings_document_is_served(client):
    """The architecture page links to it relatively, so it must resolve too."""
    resp = client.get("/uw-api-findings.md")
    assert resp.status_code == 200
    assert len(resp.content) > 1_000


def test_openapi_schema_builds(client):
    """The schema still assembles, whether or not it is published.

    Phase 8 turned the interactive explorer off by default: `/openapi.json`,
    `/docs` and `/redoc` are a complete map of the API and a deployment has no
    reason to serve one anonymously. The route is gone unless
    `RAMOS_EXPOSE_DOCS` asks for it, so this checks the thing worth checking —
    that every route and model can still be described without raising — by
    building the schema directly.
    """
    schema = app.openapi()
    assert "/api/securities" in schema["paths"]

    resp = client.get("/openapi.json")
    if settings.security.expose_docs:
        assert resp.status_code == 200
        assert "/api/securities" in resp.json()["paths"]
    else:
        assert resp.status_code == 404, "the explorer must not be reachable when off"


def test_the_root_is_the_models_list(client):
    """Phase 9: `/` was the dashboard and is now a redirect to Models.

    Five of that screen's six sections were stored-coverage and engine-convention
    material — valuable, and not what an advisor opens the product to do. It moved
    to `/platform/overview` intact; the root goes where the work is.
    """
    hop = client.get("/", follow_redirects=False)
    assert hop.status_code == 303
    assert hop.headers["location"] == "/models"

    resp = client.get("/")
    assert resp.status_code == 200
    text = resp.text
    assert "Models" in text
    # The shell, not a bare document: the rail is what makes this a platform.
    assert 'class="rail"' in text
    assert 'href="/models"' in text


def test_the_coverage_dashboard_renders_at_its_new_route(client):
    """It renders whether or not the database answers, exactly as it did at `/`."""
    resp = client.get("/platform/overview")
    assert resp.status_code == 200
    text = resp.text
    assert "Coverage" in text
    assert "Stored coverage" in text
    assert 'class="rail"' in text


def test_data_spine_moved_to_its_own_route(client):
    """The data spine used to BE the home page. It is now one section of a platform.

    Asserted explicitly because the move is the kind of change that silently
    leaves a stale bookmark answering 404.
    """
    resp = client.get("/data-spine")
    assert resp.status_code == 200
    assert "Data spine" in resp.text
    # And it is reachable, not only from itself. Phase 9 moved the link off the
    # rail and onto the Platform hub — one row in front of the operational
    # surfaces instead of five beside the analytical ones — so that is where the
    # reachability is now asserted.
    assert 'href="/data-spine"' in client.get("/platform").text


def test_frontend_is_served_as_real_files_not_inlined(client):
    """The architectural claim, asserted.

    An earlier version carried the entire stylesheet as a Python string inlined
    into every response. That is a large part of what makes an application look
    like a generated page: no caching, no devtools source, no separation, and a
    stylesheet that can only be read as a Python literal. These assertions fail
    the moment anyone inlines it again.
    """
    html = client.get("/").text
    assert "<style>" not in html, "CSS belongs in a served file, not in the document"
    assert "/static/css/tokens.css" in html
    assert "/static/js/app.js" in html

    for path, kind in [
        ("/static/css/tokens.css", "text/css"),
        ("/static/css/base.css", "text/css"),
        ("/static/css/shell.css", "text/css"),
        ("/static/css/components.css", "text/css"),
        ("/static/css/screens.css", "text/css"),
        ("/static/js/app.js", "javascript"),
        ("/static/js/builder.js", "javascript"),
        # The brand artwork. Served from this origin because the CSP is
        # `img-src 'self' data:` -- a CDN reference would be blocked, and
        # the failure would be an invisible logo rather than an error.
        ("/static/images/logo.png", "image/png"),
        ("/static/images/compact.png", "image/png"),
    ]:
        resp = client.get(path)
        assert resp.status_code == 200, f"{path} is linked but not served"
        assert kind in resp.headers["content-type"], (
            f"{path} served as {resp.headers['content-type']}"
        )


def test_assets_are_cache_busted(client):
    """A browser must not keep last week's stylesheet, and a developer must not
    stare at a stale one after editing it. Both are the same `?v=` stamp."""
    html = client.get("/").text
    assert "/static/css/tokens.css?v=" in html
    assert "/static/js/app.js?v=" in html


def test_theme_is_applied_before_first_paint(client):
    """A chosen theme must be on the element before the document renders.

    Deferring it to app.js shows one frame of the light theme to someone who asked
    for dark, on every navigation. That flash is the reason this bootstrap is
    inline and the reason it is asserted.
    """
    html = client.get("/").text
    head = html[: html.index("</head>")]
    assert "localStorage.getItem('ramos.ui')" in head
    assert "dataset.theme" in head


def test_stylesheet_themes_browser_surfaces(client):
    """The parts we did not draw still carry the design.

    Selection, caret, scrollbars and the focus ring ship with browser defaults
    belonging to no design system; leaving them unthemed is the most reliably
    skipped detail in a generated interface. Cheap to assert, easy to regress.
    """
    css = client.get("/static/css/base.css").text
    for token in ("::selection", "caret-color", "scrollbar-color", ":focus-visible"):
        assert token in css, f"{token} is not themed"


def test_reduced_motion_overrides_win_the_cascade(client):
    """Asserting the query exists is not enough - it has to win.

    These overrides tie on specificity with the component rules they override, so
    while the block sat above them in the sheet the later rule won and a press
    still travelled 1px. The preference was declared and silently ignored, and a
    test that only looked for the at-rule passed anyway. Position in the sheet is
    the actual guarantee, so that is what is checked.
    """
    css = client.get("/static/css/components.css").text
    guard = css.index("prefers-reduced-motion")
    for selector in (".btn:active:not(:disabled) {", ".menu {", ".skeleton {"):
        assert css.index(selector) < guard, (
            f"{selector} is declared after the reduced-motion block, so it overrides it"
        )
    # The override drops movement and keeps colour: a user who asked for less
    # motion did not ask for less information.
    block = css[guard:]
    assert "background-color" in block, "colour feedback must survive reduced motion"
    assert "transform: none !important" in block


def test_row_labels_carry_the_column_label_treatment(client):
    """A key/value table has no <thead>, so `thead th` never matches it.

    Left to inherit, those cells fall back to the browser default - 13px bold
    sans, the heaviest text on the page, labelling values lighter than their own
    label. This regressed once during the redesign and was caught here.
    """
    css = client.get("/static/css/components.css").text
    kv = css[css.index(".kv th {") :][:900]
    assert "var(--mono)" in kv, "row labels must use the same face as column labels"
    assert "var(--t-micro)" in kv, "row labels must use the label type step"
    assert "text-transform: uppercase" in kv


def test_issue_codes_render_as_labels_not_identifiers():
    """`bad_bar_removed:leading_outlier` is a storage key, not a thing to show a
    reader.

    The raw code stays recoverable in the tooltip and from /api/data-quality, so
    nothing is lost by translating it.
    """
    out = _issue_cell("bad_bar_removed:leading_outlier")
    assert "Bad bar removed \u2014 leading outlier" in out
    assert 'title="bad_bar_removed:leading_outlier"' in out
    # No underscore survives into the visible label.
    assert "_" not in out[out.index(">") + 1 : out.rindex("<")]
    # An absent code renders as the product's null marker, never as "None".
    assert _issue_cell(None) == DASH
    assert _issue_cell("stale_history") == '<span title="stale_history">Stale history</span>'


def test_elevation_is_declared_once_per_element(client):
    """Border or shadow, never both on the same element.

    A hairline border under a wide soft shadow is the "ghost card" tell. Shadows
    are not banned outright - a menu and a drawer genuinely float above the page -
    but an element carrying both is claiming two elevation systems at once. The
    earlier assertion was a blanket "box-shadow appears nowhere", which had to go:
    it forbade the one case where a shadow is correct. This checks the real
    invariant instead, mechanically, over every rule in the sheet.
    """
    css = client.get("/static/css/components.css").text
    offenders = []
    for selector, body in _rule_blocks(css):
        has_shadow = "box-shadow:" in body and "box-shadow: none" not in body
        if not has_shadow:
            continue
        # `border-radius` is a corner, not an edge: it draws nothing and cannot
        # be the second elevation system.
        borders = [
            line.strip()
            for line in body.splitlines()
            if line.strip().startswith("border")
            and not line.strip().startswith("border-radius")
        ]
        real = [b for b in borders if ": 0" not in b and ": none" not in b]
        if real:
            offenders.append(f"{selector} -> {real}")
    assert not offenders, f"both a border and a shadow on: {offenders}"


def _rule_blocks(css: str) -> list[tuple[str, str]]:
    """A very small CSS block splitter: enough to pair a selector with its body.

    Not a parser, and deliberately not one. At-rules are skipped because their
    bodies contain nested blocks and the invariant above concerns component rules.
    """
    blocks: list[tuple[str, str]] = []
    depth = 0
    buf: list[str] = []
    selector = ""
    for line in css.replace("\r", "").split("\n"):
        stripped = line.strip()
        if depth == 0 and stripped.startswith("@"):
            continue
        if depth == 0 and "{" in stripped:
            selector = stripped.split("{", 1)[0].strip()
            rest = stripped.split("{", 1)[1]
            if "}" in rest:
                blocks.append((selector, rest.split("}", 1)[0]))
            else:
                depth = 1
                buf = [rest]
            continue
        if depth:
            if "}" in stripped:
                buf.append(stripped.split("}", 1)[0])
                blocks.append((selector, "\n".join(buf)))
                depth = 0
            else:
                buf.append(line)
    return blocks


def test_unknown_route_404s(client):
    assert client.get("/nope").status_code == 404


# ------------------------------------------------------------ database-backed


@pytest.mark.database
def test_securities_endpoint_shape(client):
    resp = client.get("/api/securities")
    if resp.status_code != 200:
        pytest.skip("database not reachable")
    rows = resp.json()
    if not rows:
        pytest.skip("no securities ingested")
    row = rows[0]
    for key in ("ticker", "bars", "adjustment_basis", "first_day", "last_day"):
        assert key in row


@pytest.mark.database
def test_classification_endpoint_returns_evidence(client):
    resp = client.get("/api/securities/AAPL/classification")
    if resp.status_code == 404:
        pytest.skip("AAPL not ingested")
    if resp.status_code != 200:
        pytest.skip("database not reachable")
    rows = resp.json()
    assert rows
    latest = rows[0]
    # The evidence, not just the verdict — this is what makes it auditable.
    assert latest["basis"] in {"price_return", "total_return", "unknown"}
    assert "z_if_price_return" in latest
    assert "z_if_total_return" in latest
    assert latest["notes"]


@pytest.mark.database
def test_unknown_ticker_classification_404s(client):
    resp = client.get("/api/securities/__NOPE__/classification")
    assert resp.status_code in (404, 500)
