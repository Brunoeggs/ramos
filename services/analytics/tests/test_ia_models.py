"""The Phase 9 information architecture.

Tests about *where things are*, not about what they compute. Nothing here asserts a
number: the Phase 2-8 suites own the arithmetic and this phase did not touch it.
What can regress here is navigation — a section that loses its model, a workspace
that draws somebody else's name, an old URL that goes nowhere, a screen that asks
again which portfolio it is about — and none of that shows up as a failing
calculation.

Database-backed, because every screen requires a signed-in caller and a workspace
requires a model to open.
"""

from __future__ import annotations

import pytest

from ramos.config import settings

pytestmark = pytest.mark.database

pytest.importorskip("fastapi", reason="fastapi not installed")
pytest.importorskip("psycopg", reason="psycopg not installed")


def _db_available() -> bool:
    if not settings.database_url:
        return False
    try:
        from ramos.db.engine import connect

        with connect() as conn:
            conn.execute("SELECT 1")
        return True
    except Exception:
        return False


if not _db_available():
    pytest.skip("no reachable DATABASE_URL", allow_module_level=True)

from datetime import date, timedelta  # noqa: E402

from ramos.api import design as d  # noqa: E402
from ramos.api import workspace  # noqa: E402
from ramos.db import portfolios as store  # noqa: E402
from ramos.db.engine import session  # noqa: E402
from ramos.db.repository import (  # noqa: E402
    record_classification,
    upsert_price_bars,
    upsert_security,
)
from ramos.marketdata.types import (  # noqa: E402
    AdjustmentBasis,
    AdjustmentClassification,
    Confidence,
    PriceBar,
)
from tests.authenticated import post, signed_in  # noqa: E402

TICKERS = ["ZZIAAA", "ZZIABB"]


@pytest.fixture(scope="module")
def client():
    with signed_in() as c:
        yield c


#: Long enough for the analytics engine to have something to say.
#:
#: The first version of this fixture wrote thirty bars, which is honestly
#: insufficient history — so every Overview figure was legitimately a dash and the
#: test that was supposed to prove the populated path proved the empty one instead.
#: That is the same blind spot that let three payload-shape bugs ship, so the
#: fixture is now long enough that "unavailable" means something is wrong.
BARS = 520


@pytest.fixture(scope="module")
def securities():
    import math

    with session() as conn:
        for i, ticker in enumerate(TICKERS):
            sid = upsert_security(
                conn, ticker, name=f"IA {ticker}", sector_canonical="Financials"
            )
            upsert_price_bars(
                conn,
                sid,
                [
                    # A deterministic wobble around a rising trend. Flat prices give
                    # a zero volatility, which the engine reports as unavailable
                    # rather than as zero, and the figure would be a dash again.
                    PriceBar(
                        day=date(2021, 1, 4) + timedelta(days=day),
                        open=40.0,
                        high=41.0,
                        low=39.0,
                        close=(40.0 + i)
                        * (1.0 + day * 0.0006 + 0.02 * math.sin(day * 0.7 + i)),
                        volume=1e6,
                    )
                    for day in range(BARS)
                ],
            )
            # Without a recorded basis, Phase 2 does not know whether these closes
            # already include dividends and declines to build a series -- so every
            # figure on the screen was legitimately absent and the agreement test
            # below only ever proved the empty path.
            record_classification(
                conn,
                sid,
                AdjustmentClassification(
                    basis=AdjustmentBasis.PRICE_RETURN,
                    confidence=Confidence.HIGH,
                    events_used=4,
                    mean_dividend_yield=0.0,
                    observed_shift=0.0,
                    z_if_price_return=0.0,
                    z_if_total_return=4.0,
                    annualized_yield_impact=0.0,
                    notes=("fixture",),
                ),
            )
    yield
    with session() as conn:
        conn.execute("DELETE FROM security WHERE ticker = ANY(%s)", (TICKERS,))


@pytest.fixture(scope="module")
def active_model(client, securities):
    """An active model, created through the JSON API.

    The API path is used deliberately: it is the one that keeps the pre-Phase-9
    default, so this fixture proves that default as a side effect of existing.
    """
    resp = client.post(
        "/api/portfolios",
        json={
            "name": "__ia_active__",
            "description": "Core sleeve, for the IA tests.",
            "holdings": [
                {"ticker": TICKERS[0], "target_weight": 0.6},
                {"ticker": TICKERS[1], "target_weight": 0.4},
            ],
        },
    )
    assert resp.status_code == 201, resp.text
    pid = resp.json()["id"]
    yield pid
    client.delete(f"/api/portfolios/{pid}")


# ==================================================== the global navigation


def test_the_root_navigation_is_four_destinations_and_a_platform_row():
    """The whole point of the phase, asserted as a list.

    Twenty-two root destinations became five, and five became four when Clients
    was removed. Still an equality rather than a subset: if a later change adds
    one without a decision, this fails rather than the navigation quietly
    growing back into what it was -- and that is exactly how a Clients row would
    return.

    **RC16 Part 2.6 adds `risk-profile`, and this test is why that was a
    decision rather than an accident.** It fired, by name, on exactly the
    scenario the paragraph above describes, and the row was examined before the
    list was edited.

    It is not the Clients row returning. `/risk-profile` is a stateless
    questionnaire: eight scored questions, a model suggestion, and a link to an
    existing model. It holds no client record, collects no identifier and writes
    nothing -- `test_no_clients_feature.py` still refuses every client-management
    route, permission and screen, and `test_risk_profile_boundary.py` counts
    database rows either side of a completed questionnaire to prove the second
    half.
    """
    keys = [item.key for group in d.SECTIONS for item in group.items]
    assert keys == ["models", "risk-profile", "discovery", "reports", "platform"], keys

    # And the row that was added is the questionnaire, not a client list.
    hrefs = {item.key: item.href for group in d.SECTIONS for item in group.items}
    assert hrefs["risk-profile"] == "/risk-profile"


def test_no_analytical_screen_is_reachable_from_the_root_navigation():
    """The engines are not gone; they are one level down.

    Each of these had a root row before Phase 9 and now lives inside a model. A
    root row for any of them means the flattening was undone.
    """
    hrefs = {item.href for group in d.SECTIONS for item in group.items}
    for gone in (
        "/analytics", "/benchmarks", "/risk", "/alignment", "/scenarios",
        "/options", "/monitoring", "/transition", "/projection", "/strategies",
        "/portfolios", "/import", "/data-spine", "/admin/users", "/admin/keys",
        "/admin/audit", "/settings", "/activity", "/accounts", "/clients",
    ):
        assert gone not in hrefs, f"{gone} is back in the root navigation"


def test_every_old_navigation_destination_still_answers(client):
    """Zero dead links. Every pre-Phase-9 rail href resolves, redirect or not.

    This is the backward-compatibility contract in one assertion. A 3xx is a pass
    because several of these are now redirects to their canonical model route; a
    4xx or 5xx is not.
    """
    # `/clients` and `/accounts` are deliberately NOT here. They are the one
    # pre-Phase-9 pair that no longer answers, because the Clients feature was
    # removed for compliance rather than relocated -- so a 404 is the correct
    # result and this test, which reads 4xx as a dead link, would call it a
    # regression. Their removal is asserted positively in
    # test_no_clients_feature.py instead of being a hole in this list.
    old = [
        "/", "/activity", "/portfolios", "/import", "/transition", "/strategies",
        "/alignment", "/projection", "/analytics",
        "/benchmarks", "/risk", "/options", "/scenarios", "/monitoring",
        "/reports", "/data-spine", "/settings",
    ]
    broken = []
    for path in old:
        code = client.get(path, follow_redirects=False).status_code
        if code >= 400:
            broken.append((path, code))
    assert not broken, f"old destinations that stopped working: {broken}"


# ============================================================ the models list


def test_the_models_page_offers_active_and_drafts_only(client):
    html = client.get("/models").text
    assert 'aria-label="Model state"' in html
    assert ">Active " in html or ">Active<" in html
    assert ">Drafts " in html or ">Drafts<" in html
    # Two states, because two is what the domain has. A third tab would mean a
    # third status nobody defined.
    assert html.count('class="seg-item"') == 2


def test_an_active_model_is_on_active_and_not_on_drafts(client, active_model):
    active = client.get("/models?status=active").text
    drafts = client.get("/models?status=draft").text
    assert "__ia_active__" in active
    assert "__ia_active__" not in drafts


def test_the_json_api_still_creates_active_models(client, active_model):
    """The published default did not move under existing callers."""
    with session() as conn:
        record = store.get_portfolio(conn, active_model)
    assert record is not None
    assert record["status"] == "active"


def test_the_builder_creates_a_draft(client, securities):
    """A model somebody is still typing into is not in use yet."""
    resp = post(
        client,
        "/models/new",
        {
            "name": "__ia_draft__",
            "construction_mode": "weight_model",
            "rebalance_policy": "quarterly",
            "ticker": TICKERS,
            "weight": ["70", "30"],
            "quantity": ["", ""],
            "side": ["long", "long"],
            "action": "save",
        },
        token_from="/models/new",
    )
    assert resp.status_code == 303, resp.text
    # It lands on the Overview, where the draft says so and can be activated.
    location = resp.headers["location"]
    pid = location.rstrip("/").rsplit("/", 1)[-1]
    assert location == f"/models/{pid}"
    try:
        with session() as conn:
            record = store.get_portfolio(conn, pid)
        assert record is not None
        assert record["status"] == "draft"
        assert "__ia_draft__" in client.get("/models?status=draft").text
        assert "__ia_draft__" not in client.get("/models?status=active").text
    finally:
        client.delete(f"/api/portfolios/{pid}")


def test_activating_a_draft_moves_it_and_changes_nothing_else(client, securities):
    resp = post(
        client,
        "/models/new",
        {
            "name": "__ia_promote__",
            "construction_mode": "weight_model",
            "rebalance_policy": "quarterly",
            "ticker": TICKERS,
            "weight": ["50", "50"],
            "quantity": ["", ""],
            "side": ["long", "long"],
            "action": "save",
        },
        token_from="/models/new",
    )
    pid = resp.headers["location"].rstrip("/").rsplit("/", 1)[-1]
    try:
        with session() as conn:
            before = store.get_portfolio(conn, pid)
            versions_before = store.list_versions(conn, pid)

        moved = post(
            client,
            f"/models/{pid}/status",
            {"status": "active"},
            token_from=f"/models/{pid}",
        )
        assert moved.status_code == 303
        assert moved.headers["location"] == f"/models/{pid}"

        with session() as conn:
            after = store.get_portfolio(conn, pid)
            versions_after = store.list_versions(conn, pid)

        assert after["status"] == "active"
        # The lifecycle axis and nothing else. A status change that writes a
        # version would make every stored analytical result stale for a click
        # that changed no holding.
        assert len(versions_after) == len(versions_before)
        assert after["version_no"] == before["version_no"]
        assert after["holdings"] == before["holdings"]
    finally:
        client.delete(f"/api/portfolios/{pid}")


def test_an_unknown_status_is_refused(client, active_model):
    resp = post(
        client,
        f"/models/{active_model}/status",
        {"status": "published"},
        token_from=f"/models/{active_model}",
    )
    assert resp.status_code == 400


# ========================================================= the workspace


def test_opening_a_model_reveals_its_own_navigation(client, active_model):
    html = client.get(f"/models/{active_model}").text
    assert 'class="ws-nav"' in html, "the model workspace did not appear"
    assert "__ia_active__" in html
    # Every section of the workspace is offered, grouped.
    for group in workspace.WORKSPACE_NAV:
        for item in group.items:
            assert workspace.href(active_model, item.suffix) in html, (
                f"{item.key} is missing from the workspace navigation"
            )
    for heading in ("Analysis", "Planning", "Operations"):
        assert heading in html, f"the {heading} group is missing"


def test_the_overview_agrees_with_the_payload_it_quotes(client, active_model):
    """The test that was missing, and the reason three shape bugs shipped.

    The first version of the Overview read `payload["metrics"]["cagr"]` and checked
    `status == "ok"`. All three names were wrong -- the families are
    `returns`/`risk`/`drawdown`, the metric is `annualized_return`, and the status
    value is `available` -- so every figure rendered as a dash under a caption
    saying performance was "not available yet", on a book with nineteen years of
    history. It was indistinguishable from the honest empty case.

    The screen is now the Phase 10 cockpit, and the contract is unchanged and is
    what is asserted: **it quotes the payload the Analytics screen renders and
    never forms a second opinion.** The JSON route is asked what the truth is and
    the screen is held to it either way.
    """
    truth = client.get(f"/api/portfolios/{active_model}/analytics?series=false").json()
    html = client.get(f"/models/{active_model}").text

    for label in ("Annualized return", "Realized volatility", "Deepest fall so far"):
        assert label in html, f"the cockpit lost its {label!r} figure"

    entry = (truth.get("returns") or {}).get("annualized_return") or {}
    available = truth.get("status") == "ok" and entry.get("status") == "available"

    band = html[html.index('class="figures"') :]
    band = band[: band.index("</section>")]

    if available:
        assert "%" in band, (
            "the payload reports an available annualized return and the cockpit "
            "showed an absence -- the two disagree, which is the whole bug this "
            "test exists for"
        )
        assert "figure-absent" not in band or "%" in band
    else:
        assert "figure-absent" in band, (
            "the payload has nothing to report and the cockpit did not say so"
        )

    # Either way, a working screen never reports a crash.
    assert "Could not be computed" not in html


def test_a_failure_and_an_absence_read_differently(monkeypatch, client, active_model):
    """A crash must not render as "there is no data".

    The two are different statuses and this codebase says so throughout. The
    Overview used to wrap both engines in a bare `except Exception`, so a genuine
    `TypeError` produced the same reassuring sentence as an empty history.
    """
    import ramos.pipeline.cockpit as cockpit_pipeline

    def explode(*_a, **_k):
        raise RuntimeError("synthetic")

    # Patched on `pipeline.cockpit`, not on `pipeline.analytics`. The cockpit binds
    # the name at import, so patching the source module leaves the already-bound
    # reference in place and the guard is never entered -- which is exactly how
    # this test passed against a screen that had stopped distinguishing the two
    # cases at all.
    monkeypatch.setattr(cockpit_pipeline, "analyze_version", explode)
    html = client.get(f"/models/{active_model}").text

    # The banner names the failure, and the figures it fed say so individually
    # rather than reading as an ordinary absence.
    assert "could not be computed" in html, (
        "a crash was reported to the reader as an absence"
    )
    assert "Could not be computed" in html, (
        "the figures a failed engine fed still read as a plain absence"
    )


@pytest.mark.parametrize(
    "key",
    [item.key for group in workspace.WORKSPACE_NAV for item in group.items],
)
def test_every_workspace_section_answers_and_keeps_its_model(
    client, active_model, key
):
    """The relocation test.

    Each section is the pre-Phase-9 screen rendered at a model route. It must
    answer, carry the shell, draw the workspace, and name *this* model — a section
    that silently fell back to `portfolios[0]` would still answer 200 and would be
    showing the wrong book.
    """
    item = workspace.item(key)
    assert item is not None
    resp = client.get(workspace.href(active_model, item.suffix))
    assert resp.status_code == 200, resp.text[:400]
    html = resp.text
    assert 'class="rail"' in html
    assert 'class="ws-nav"' in html, f"{key} lost the workspace"
    assert "__ia_active__" in html, f"{key} is not about the open model"


def test_no_section_asks_again_which_model_it_is_about(client, active_model):
    """The duplicate-selector regression.

    Nine link-button pickers and six `<select>` elements each defaulted to
    `portfolios[0]` independently before Phase 9. Inside a workspace the model is
    named by the rail and the breadcrumb, and a second control that could disagree
    with them must not be rendered.

    Transition is the documented exception and only by half: its source is fixed
    and its target stays a choice, because a transition is inherently about two
    models.
    """
    for group in workspace.WORKSPACE_NAV:
        for item in group.items:
            html = client.get(workspace.href(active_model, item.suffix)).text
            if item.key == "transition":
                assert 'name="target"' in html, "the target choice went missing"
                assert 'id="ts"' not in html, "the source is still a select"
                continue
            assert 'name="portfolio"' not in html or (
                'type="hidden"' in html
            ), f"{item.key} still renders a portfolio chooser"
            assert 'id="opt-pf"' not in html, f"{item.key} still has a select"
            assert 'id="gp"' not in html, f"{item.key} still has a select"
            assert 'id="rp"' not in html, f"{item.key} still has a select"
            assert 'id="mp"' not in html, f"{item.key} still has a select"
            assert 'id="opt-portfolio"' not in html, f"{item.key} still has a select"


def test_both_navigations_say_where_the_reader_is(client, active_model):
    """One current marker per navigation landmark, with the right token each.

    The workspace row is the document, so it is `aria-current="page"`. The global
    Models row is the section the document sits inside, so it is
    `aria-current="true"` — saying "page" about both told assistive technology the
    reader was on two pages at once, and on the Activity and Reports screens the
    two rows did not even agree on which section that was.
    """
    for group in workspace.WORKSPACE_NAV:
        for item in group.items:
            html = client.get(workspace.href(active_model, item.suffix)).text

            rail = html[html.index('class="rail-body"') : html.index("</nav>")]
            assert rail.count('aria-current="true"') == 1, (
                f"{item.key}: the global rail marks {rail.count('aria-current')} rows"
            )
            assert 'aria-current="page"' not in rail, (
                f"{item.key}: the global rail claims to be the current page"
            )
            assert 'href="/models"' in rail

            start = html.index('class="ws-body"')
            body = html[start : html.index("</nav>", start)]
            assert body.count('aria-current="page"') == 1, (
                f"{item.key}: the workspace does not mark exactly one section"
            )


def test_every_navigation_row_names_itself_even_when_the_rail_is_collapsed(
    client, active_model
):
    """The collapsed rail hides `.label` with `visibility: hidden`, which takes it
    out of the accessibility tree too. Without a name on the anchor itself every
    row announces as "link, blank"."""
    html = client.get(f"/models/{active_model}/risk").text
    import re

    rows = re.findall(r'<a class="nav-item"[^>]*>', html)
    assert rows, "no navigation rows rendered"
    for row in rows:
        assert "aria-label=" in row, f"a nav row carries no accessible name: {row}"
    assert 'aria-label="All models"' in html


def test_the_breadcrumb_leads_back_and_does_not_point_at_an_old_route(
    client, active_model
):
    for group in workspace.WORKSPACE_NAV:
        for item in group.items:
            html = client.get(workspace.href(active_model, item.suffix)).text
            assert 'aria-label="Breadcrumb"' in html, f"{item.key} has no trail"
            assert 'href="/models"' in html, f"{item.key} offers no way back"


def test_the_workspace_does_not_leak_between_requests(client, active_model):
    """The ambient model is per-request.

    A `ContextVar` set and never reset would draw one reader's model name in the
    next reader's rail. The reset is in a `finally`, and this is the assertion that
    it fires: a non-workspace screen requested straight after a workspace one must
    carry no workspace at all.
    """
    assert 'class="ws-nav"' in client.get(f"/models/{active_model}/risk").text
    for after in ("/models", "/discovery", "/platform", "/reports"):
        assert 'class="ws-nav"' not in client.get(after).text, (
            f"{after} inherited a workspace from the previous request"
        )


def test_a_model_that_does_not_exist_is_not_a_workspace(client):
    missing = "00000000-0000-0000-0000-000000000000"
    assert client.get(f"/models/{missing}").status_code == 404
    assert client.get(f"/models/{missing}/risk").status_code == 404


# ============================================================ deep links


def test_the_legacy_portfolio_urls_redirect_to_their_canonical_route(
    client, active_model
):
    listing = client.get("/portfolios", follow_redirects=False)
    assert listing.status_code == 303
    assert listing.headers["location"].startswith("/models")

    builder = client.get(f"/portfolios/{active_model}", follow_redirects=False)
    assert builder.status_code == 303
    assert builder.headers["location"] == f"/models/{active_model}/holdings"

    root = client.get("/", follow_redirects=False)
    assert root.status_code == 303
    assert root.headers["location"] == "/models"


def test_the_dashboard_moved_rather_than_disappeared(client):
    """Five of its six sections are stored-coverage and engine material. It was
    the wrong home page and it is still the best view of what is stored."""
    html = client.get("/platform/overview").text
    for heading in ("Stored coverage", "Engine conventions"):
        assert heading in html, f"the dashboard lost its {heading!r} section"


def test_the_platform_hub_leads_to_every_operational_surface(client):
    html = client.get("/platform").text
    for href in (
        "/platform/overview", "/data-spine", "/import", "/admin/users",
        "/admin/keys", "/admin/audit", "/settings",
    ):
        assert f'href="{href}"' in html, f"{href} is not reachable from Platform"


def test_discovery_searches_the_stored_universe(client, securities):
    empty = client.get("/discovery").text
    assert "Search the stored universe" in empty

    found = client.get("/discovery", params={"q": TICKERS[0]}).text
    assert TICKERS[0] in found
    assert f'href="/securities/{TICKERS[0]}"' in found

    nothing = client.get("/discovery", params={"q": "ZZZNOSUCHTICKER"}).text
    assert "Nothing matches" in nothing


# ============================================================ roles


def test_a_viewer_sees_the_product_and_not_the_administration(securities):
    from ramos.platform.types import Role

    with signed_in("ia-viewer@ramos.test", role=Role.VIEWER) as viewer:
        html = viewer.get("/models").text
        assert 'href="/models"' in html
        assert 'href="/platform"' in html
        # The hub is reachable; the rows on it are not offered.
        hub = viewer.get("/platform").text
        assert 'href="/settings"' in hub
        assert 'href="/admin/keys"' not in hub
        # And the route refuses regardless of what was drawn.
        assert viewer.get("/admin/keys", follow_redirects=False).status_code == 403
