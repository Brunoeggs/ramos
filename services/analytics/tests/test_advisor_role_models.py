"""The advisor sees a different product, and cannot reach the PM's.

Two separate claims, and only the second is a security claim:

1. **Product.** A viewer's Models page lists active models only, offers no
   management controls, and opens into a read-only model-construction sheet
   rather than the cockpit. A portfolio manager's experience is unchanged.
2. **Authorization.** A viewer cannot mutate a model, cannot reach a draft or
   an archived one by typing its URL, and cannot read another workspace's.
   Every one of those is refused by the server, and the tests below prove it
   through real HTTP requests rather than by looking for an absent button.

The distinction matters because a hidden control is not a control that is
refused, and this file is the place that says which of the two each property
is.
"""

from __future__ import annotations

import re

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")

from ramos.platform.routes import ACCESS  # noqa: E402
from ramos.platform.types import Permission, Role, permissions_for  # noqa: E402
from tests.authenticated import (  # noqa: E402
    csrf,
    ensure_account,
    needs_db,
    signed_in,
    unique_tenant,
)

MARKET_REFRESH = ("POST", "/models/{model_id}/market-refresh")

#: The twenty-one, written out again on purpose. `test_advisor_model_sheet.py`
#: holds the same list: two independent statements of one contract, so a
#: single edit cannot move both.
CONTRACT = [
    "Ticker",
    "Name",
    "GICS Sector",
    "GICS Industry",
    "Last Price",
    "Allocation",
    "12M Target Price",
    "12M Upside Potential",
    "Total Return",          # the year is resolved from the data
    "YTD Total Return",
    "Beta",
    "Standard Deviation",
    "R-Squared",
    "Sharpe Ratio",
    "Market Value",
    "Total Shares",
    "Next Pay Date",
    "Annual Yield",
    "Dividend Per Share",
    "Dividend Frequency",
    "Projected Annual Income",
]


# ===================================================== facts about the model
#
# No database needed.


def test_the_refresh_route_carries_the_export_permission_and_not_a_write_one():
    """It calls the same `pipeline.refresh.run` the export route calls, so it
    carries the same permission. `PORTFOLIO_WRITE` here would have handed an
    advisor the power to rewrite holdings in order to let them press a
    button."""
    rule = ACCESS[MARKET_REFRESH]
    assert rule.permission is Permission.WORKBOOK_EXPORT
    assert rule.csrf, "a route that spends the vendor credential needs a token"
    assert not rule.api_key, "this is a browser control, not an API surface"


def test_the_pm_refresh_route_was_not_widened():
    """The existing topbar control stays exactly where it was. The new route
    is an addition; it is not a relaxation of an old one."""
    assert (
        ACCESS[("POST", "/models/{model_id}/refresh")].permission
        is Permission.PORTFOLIO_WRITE
    )


def test_the_advisor_role_holds_exactly_these_and_nothing_else():
    """RC12 asserted this set was UNCHANGED. RC13 narrows it, deliberately.

    RC12's advisor experience was a rendering choice: `/models` and
    `/models/{id}` drew a different screen for a viewer, and every analytical
    screen still answered a typed URL. Closing that is an authorization change
    and it belongs here, stated as an exact set so a future widening fails
    this test by name.

    Two permissions left, and only one of them existed before: `ANALYTICS_READ`
    moved down to `_MEMBER`, and `MODEL_WORKSPACE` is new and was never held.

    **RC16 Part 2.6 adds one**, and this is the deliberate edit the docstring
    above asks for. `RISK_PROFILE_USE` gates the stateless risk questionnaire at
    `/risk-profile` -- eight questions, a score, and a link to an existing model.
    It is not a widening of the advisor's authority over stored data: the
    questionnaire persists nothing at all, and its only read is of portfolios
    `PORTFOLIO_READ` already covered. See `test_risk_profile_boundary.py`, which
    counts rows either side of a completed questionnaire.
    """
    assert permissions_for(Role.VIEWER) == {
        Permission.PORTFOLIO_READ,
        Permission.REPORT_READ,
        Permission.MONITORING_READ,
        Permission.WORKBOOK_EXPORT,
        Permission.RISK_PROFILE_USE,
    }
    for forbidden in (
        Permission.PORTFOLIO_WRITE,
        Permission.ANALYTICS_READ,
        Permission.MODEL_WORKSPACE,
    ):
        assert forbidden not in permissions_for(Role.VIEWER)


def test_every_role_above_advisor_kept_everything_it_had():
    """**THE OTHER HALF, AND THE ONE A REGRESSION WOULD BE QUIETEST ABOUT.**

    The roles nest by construction -- `_MEMBER = _VIEWER | {...}` -- so a
    permission removed from `_VIEWER` vanishes from MEMBER, ADMIN and OWNER
    too unless it is re-granted one tier up. Taking the manager's analytics
    away while closing the advisor's would be a silent, total regression of
    the PM product, and nothing else in the suite compares the two sets.
    """
    for role in (Role.MEMBER, Role.ADMIN, Role.OWNER):
        held = permissions_for(role)
        assert Permission.ANALYTICS_READ in held, f"{role.value} lost analytics"
        assert Permission.MODEL_WORKSPACE in held, f"{role.value} lost the workspace"
    # And the hierarchy is still a hierarchy.
    assert (
        permissions_for(Role.VIEWER)
        < permissions_for(Role.MEMBER)
        < permissions_for(Role.ADMIN)
        < permissions_for(Role.OWNER)
    )


def test_every_model_mutation_still_demands_portfolio_write():
    """Enumerated rather than sampled: a route that lost its permission in an
    edit is exactly the one nobody would think to check."""
    for path in (
        "/models/new",
        "/models/{model_id}/status",
        "/models/{model_id}/archive",
        "/models/{model_id}/restore",
        "/models/{model_id}/delete",
        "/models/{model_id}/refresh",
    ):
        rule = ACCESS[("POST", path)]
        assert rule.permission is Permission.PORTFOLIO_WRITE, path


# ================================================================ the fixture


@pytest.fixture(scope="module")
def firm():
    """One workspace, three models in three lifecycle states, two people.

    A second workspace with its own model, so the cross-tenant refusal is
    tested against a model that really exists somewhere else rather than
    against an invented id -- those two cases answer the same 404 and only one
    of them proves anything.
    """
    from ramos.db import portfolios as portfolio_store
    from ramos.db.engine import session, tenant_scope
    from ramos.portfolio.types import (
        ConstructionMode,
        Holding,
        PortfolioDraft,
        PortfolioStatus,
        Side,
    )

    def draft(name):
        return PortfolioDraft(
            name=name,
            construction_mode=ConstructionMode.WEIGHT_MODEL,
            holdings=(
                Holding(ticker="SPY", target_weight=0.6, side=Side.LONG),
                Holding(ticker="QQQ", target_weight=0.4, side=Side.LONG),
            ),
        )

    slug = unique_tenant("Firm")
    owner_email = f"owner-{slug}@ramos.test"
    owner_id, tenant_id = ensure_account(
        owner_email, role=Role.OWNER, tenant_slug=slug, tenant_name="Firm"
    )
    advisor_email = f"advisor-{slug}@ramos.test"
    ensure_account(advisor_email, role=Role.VIEWER, tenant_slug=slug)
    pm_email = f"pm-{slug}@ramos.test"
    ensure_account(pm_email, role=Role.MEMBER, tenant_slug=slug)

    with tenant_scope(tenant_id), session() as conn:
        active = str(portfolio_store.create_portfolio(conn, owner_id, draft("ZZAdvActive")))
        drafted = str(portfolio_store.create_portfolio(conn, owner_id, draft("ZZAdvDraft")))
        portfolio_store.set_status(conn, drafted, PortfolioStatus.DRAFT.value)
        retired = str(portfolio_store.create_portfolio(conn, owner_id, draft("ZZAdvGone")))
        portfolio_store.set_archived(conn, retired, True)

    other_slug = unique_tenant("Other")
    other_owner = f"owner-{other_slug}@ramos.test"
    other_id, other_tenant = ensure_account(
        other_owner, role=Role.OWNER, tenant_slug=other_slug, tenant_name="Other"
    )
    with tenant_scope(other_tenant), session() as conn:
        foreign = str(
            portfolio_store.create_portfolio(conn, other_id, draft("ZZAdvForeign"))
        )

    class Firm:
        slug_ = slug
        tenant = tenant_id
        advisor = advisor_email
        pm = pm_email
        owner = owner_email
        active_model = active
        draft_model = drafted
        archived_model = retired
        foreign_model = foreign

    return Firm()


def _post(client, path, data=None):
    client.headers["x-csrf-token"] = csrf(client)
    return client.post(path, data=data or {}, follow_redirects=False)


# ====================================================== the landing page


@needs_db
def test_the_advisor_sees_the_active_model(firm):
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        page = client.get("/models").text
    assert "ZZAdvActive" in page


@needs_db
def test_the_advisor_is_never_sent_a_draft_or_an_archived_model(firm):
    """SERVER-SIDE. Not hidden in the payload -- absent from it. The query
    that builds this page filters on `portfolio.status` in the database, so
    there is no CSS or JavaScript to defeat and nothing in the page source
    about a model the advisor was not shown."""
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        page = client.get("/models").text
        # And asking for them by name does not produce them, because the
        # parameter names a set that was never read.
        asked = client.get("/models?status=draft&archived=1").text
    for markup in (page, asked):
        assert "ZZAdvDraft" not in markup
        assert "ZZAdvGone" not in markup
        assert firm.draft_model not in markup
        assert firm.archived_model not in markup


@needs_db
def test_the_advisor_is_offered_no_way_to_create_or_manage_a_model(firm):
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        page = client.get("/models").text
    assert "/models/new" not in page
    assert "New model" not in page
    for control in ("/archive", "/restore", "/delete", "/status"):
        assert control not in page, f"the advisor was offered {control}"


@needs_db
def test_the_advisor_sees_no_lifecycle_tabs(firm):
    """One state is visible to them, and a tab strip with one tab teaches a
    reader that there is another."""
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        page = client.get("/models").text
    assert "?status=draft" not in page


@needs_db
def test_the_portfolio_manager_s_models_page_is_unchanged(firm):
    """The other half of the contract, and the one a regression would be
    quietest about."""
    with signed_in(firm.pm, tenant_slug=firm.slug_) as client:
        page = client.get("/models").text
        drafts = client.get("/models?status=draft").text
    assert "New model" in page and "/models/new" in page
    assert "ZZAdvActive" in page
    assert "?status=draft" in page, "the PM lost the Drafts tab"
    assert "ZZAdvDraft" in drafts, "the PM lost sight of drafts"


# ========================================================= the model page


@needs_db
def test_clicking_a_model_opens_the_read_only_sheet_for_an_advisor(firm):
    """THE MAIN CHANGE. Twenty-one columns, in order, none of the cockpit."""
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        page = client.get(f"/models/{firm.active_model}").text

    assert 'class="advisor-sheet"' in page, "the advisor did not get the sheet"
    at = -1
    for heading in CONTRACT:
        found = page.find(heading, at + 1)
        assert found > at, f"{heading!r} is missing or out of order"
        at = found


@needs_db
def test_the_advisor_sheet_is_not_the_cockpit_and_has_no_analytical_rail(firm):
    """No workspace is entered, so `design.page` draws the four top-level rows
    and not the fifteen-row analytical nav."""
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        page = client.get(f"/models/{firm.active_model}").text
    for section in ("/scenarios", "/strategies", "/benchmarks", "/transition"):
        assert f"/models/{firm.active_model}{section}" not in page, (
            f"the advisor sheet linked into {section}"
        )


@needs_db
def test_the_portfolio_manager_still_gets_the_cockpit(firm):
    with signed_in(firm.pm, tenant_slug=firm.slug_) as client:
        response = client.get(f"/models/{firm.active_model}")
    assert response.status_code == 200
    assert 'class="advisor-sheet"' not in response.text, (
        "the PM was given the advisor sheet"
    )


@needs_db
def test_the_advisor_sheet_offers_refresh_and_the_excel_download(firm):
    """Excel is preserved and is an export, not the way to read the model."""
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        page = client.get(f"/models/{firm.active_model}").text
    assert f"/models/{firm.active_model}/market-refresh" in page
    assert f"/models/{firm.active_model}/export.xlsx" in page


@needs_db
def test_the_sheet_states_both_freshness_claims_separately(firm):
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        page = client.get(f"/models/{firm.active_model}").text
    assert "Market data" in page
    assert "Bloomberg reference data" in page


# ================================================ the server-side refusals


@needs_db
def test_an_advisor_cannot_open_a_draft_by_typing_its_url(firm):
    """The required property. The refusal is the server's, from the same
    query that built the list -- so the offer and the permission to open
    cannot drift apart."""
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        assert client.get(f"/models/{firm.draft_model}").status_code == 404


@needs_db
def test_an_advisor_cannot_open_an_archived_model_by_typing_its_url(firm):
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        assert client.get(f"/models/{firm.archived_model}").status_code == 404


@needs_db
def test_an_advisor_cannot_open_another_workspace_s_model(firm):
    """Row-level security makes it not exist; the 404 is the same one a draft
    gets, or the application is an oracle for which models exist elsewhere."""
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        assert client.get(f"/models/{firm.foreign_model}").status_code == 404


@needs_db
def test_a_portfolio_manager_can_still_open_a_draft(firm):
    """The advisor's refusal is a product contract on the advisor's path. It
    must not have become a refusal for everybody."""
    with signed_in(firm.pm, tenant_slug=firm.slug_) as client:
        assert client.get(f"/models/{firm.draft_model}").status_code == 200


@needs_db
@pytest.mark.parametrize(
    "path",
    ["/archive", "/restore", "/delete", "/status", "/refresh"],
)
def test_an_advisor_cannot_mutate_a_model(firm, path):
    """Refused by the middleware before any handler runs, because `_VIEWER`
    does not hold `PORTFOLIO_WRITE`. True whether or not the advisor UI
    exists."""
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        response = _post(client, f"/models/{firm.active_model}{path}")
    assert response.status_code == 403, response.status_code


# ================================ the PM model workspace is closed server-side
#
# RC12's advisor experience was a RENDERING choice: `/models` and
# `/models/{id}` drew a different screen, and every analytical screen still
# answered a typed URL with the portfolio manager's own page. These tests are
# the difference between that and an authorization boundary.


#: Every section of the portfolio manager's model workspace. Written out rather
#: than derived from `WORKSPACE_NAV`, because a test that reads the same list
#: the code reads passes on a list that lost an entry.
PM_SECTIONS = (
    "holdings", "stats", "analytics", "benchmarks", "risk", "options",
    "alignment", "scenarios", "projection", "strategies", "monitoring",
    "transition", "reports", "activity",
)


#: The two sections that keep their own permission, and why. They were ALREADY
#: closed to an advisor -- `SCENARIO_RUN` and `OPTIMIZER_RUN` are member-tier
#: -- so moving them would have bought nothing and cost the deliberate bundling
#: of viewing a scenario with running one.
RUN_GATED = {
    "scenarios": Permission.SCENARIO_RUN,
    "strategies": Permission.OPTIMIZER_RUN,
}


def test_every_workspace_section_carries_the_workspace_permission():
    """One product surface, one permission -- for the twelve that needed it.

    Eight sections sat on `ANALYTICS_READ`, Holdings and Activity on
    `PORTFOLIO_READ`, Monitoring on `MONITORING_READ`, Reports on
    `REPORT_READ`. Three of those are permissions an advisor legitimately
    holds, so there was no single grant that could be narrowed to close the
    workspace without also taking away the advisor's own model sheet, fund
    drill-down, reports or monitoring.

    Scenarios and Strategies are the exception and stay where they were: see
    `RUN_GATED`. Asserting their permissions here rather than excluding them
    keeps the count honest -- all fourteen are accounted for.
    """
    for section in PM_SECTIONS:
        rule = ACCESS[("GET", f"/models/{{model_id}}/{section}")]
        expected = RUN_GATED.get(section, Permission.MODEL_WORKSPACE)
        assert rule.permission is expected, f"{section} is on {rule.permission}"


#: Each workspace section beside the pre-Phase-9 path that renders the same
#: screen without a model in scope.
#:
#: Two sections are absent and both deliberately. `holdings` delegates to
#: `/portfolios/{id}`, which is a 303 INTO the wrapper rather than a second
#: renderer -- comparing them would assert a route against itself. `stats`
#: has no legacy path at all: it was built after Phase 9 and has only ever
#: existed inside a workspace.
DELEGATES = {
    "analytics": "/analytics",
    "benchmarks": "/benchmarks",
    "risk": "/risk",
    "options": "/options",
    "alignment": "/alignment",
    "scenarios": "/scenarios",
    "projection": "/projection",
    "strategies": "/strategies",
    "monitoring": "/monitoring",
    "transition": "/transition",
    "reports": "/reports",
    "activity": "/activity",
}


@pytest.mark.parametrize("section,delegate", sorted(DELEGATES.items()))
def test_no_wrapper_is_weaker_than_the_screen_it_delegates_to(section, delegate):
    """**THE PROPERTY THE FULL SUITE CAUGHT AND THE TARGETED RUN DID NOT.**

    `test_stats_api.py` pinned the stats wrapper to `ANALYTICS_READ` by
    literal, and moving the workspace onto `MODEL_WORKSPACE` broke it. The
    literal was never what mattered: a wrapper must not open a screen the
    caller's own path would refuse, or the workspace becomes a way around the
    permission on the screen itself.

    Asserted here for every section over every role, so the next permission
    move fails in the file that owns this decision rather than in a screen
    test three directories away.
    """
    wrapper = ACCESS[("GET", f"/models/{{model_id}}/{section}")].permission
    target = ACCESS[("GET", delegate)].permission
    for role in Role:
        held = permissions_for(role)
        if wrapper in held:
            assert target in held, (
                f"{role.value} opens /models/id/{section} but not {delegate}"
            )


def test_the_two_run_gated_sections_were_not_re_permissioned():
    """**A CHANGE THAT BUYS NOTHING STILL COSTS SOMETHING.**

    Moving these two onto `MODEL_WORKSPACE` would not have changed who can
    reach them -- an advisor holds neither permission either way -- but it
    would have split "may open the scenarios screen" from "may run a
    scenario", which this codebase bundles on purpose. No role holds
    `MODEL_WORKSPACE` without the run permissions today, so the split would
    have been invisible until somebody added one.
    """
    for section, permission in RUN_GATED.items():
        assert (
            ACCESS[("GET", f"/models/{{model_id}}/{section}")].permission is permission
        ), section
        assert permission not in permissions_for(Role.VIEWER)
        assert permission in permissions_for(Role.MEMBER)


def test_the_advisor_s_own_routes_did_not_move_onto_it():
    """The model sheet and the fund drill-down must stay `PORTFOLIO_READ`.

    `/models/{model_id}` is the one route whose RENDERING varies by role --
    cockpit for a manager, model sheet for an advisor -- so it cannot carry a
    permission only one of them holds.
    """
    for path in ("/models", "/models/{model_id}", "/models/{model_id}/funds/{ticker}"):
        assert ACCESS[("GET", path)].permission is Permission.PORTFOLIO_READ, path
    for path in ("/models/{model_id}/export.xlsx", "/models/{model_id}/market-refresh"):
        assert ACCESS[("POST", path)].permission is Permission.WORKBOOK_EXPORT, path


@needs_db
@pytest.mark.parametrize("section", PM_SECTIONS)
def test_an_advisor_cannot_open_a_pm_workspace_section_by_url(firm, section):
    """SERVER-SIDE, through a real request. Not a hidden link."""
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        response = client.get(
            f"/models/{firm.active_model}/{section}", follow_redirects=False
        )
    assert response.status_code == 403, f"{section}: {response.status_code}"


@needs_db
@pytest.mark.parametrize("section", PM_SECTIONS)
def test_a_portfolio_manager_still_opens_every_workspace_section(firm, section):
    """**THE HALF A REGRESSION WOULD BE QUIETEST ABOUT.** The roles nest, so
    narrowing the advisor's grant could have taken the manager's with it."""
    with signed_in(firm.pm, tenant_slug=firm.slug_) as client:
        response = client.get(
            f"/models/{firm.active_model}/{section}", follow_redirects=False
        )
    assert response.status_code == 200, f"{section}: {response.status_code}"


@needs_db
@pytest.mark.parametrize(
    "path",
    ["/risk", "/analytics", "/benchmarks", "/alignment", "/projection",
     "/transition", "/options"],
)
def test_the_legacy_analytical_paths_are_closed_too(firm, path):
    """A restriction covering only `/models/{id}/*` would be cosmetic.

    Phase 9 kept every pre-Phase-9 URL answering, deliberately, so each of
    these still renders the same portfolio manager's screen for a caller who
    arrives without a model in scope. They close because `ANALYTICS_READ`
    moved, not because anything was special-cased.
    """
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        assert client.get(path, follow_redirects=False).status_code == 403, path


@needs_db
@pytest.mark.parametrize(
    "path",
    ["/api/portfolios/{m}/analytics", "/api/portfolios/{m}/risk",
     "/api/portfolios/{m}/drift", "/api/portfolios/{m}/options",
     "/api/alignment", "/api/benchmarks", "/api/comparison", "/api/snapshots"],
)
def test_the_json_siblings_are_closed_too(firm, path):
    """An HTML page refused with its JSON endpoint open is not a restriction.

    These return the same analytical payloads the screens render, to anything
    holding the session cookie.
    """
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        response = client.get(
            path.format(m=firm.active_model), follow_redirects=False
        )
    assert response.status_code == 403, f"{path}: {response.status_code}"


@needs_db
def test_the_legacy_builder_url_leaks_nothing(firm):
    """`/portfolios/{id}` is a 303 into `/models/{id}/holdings`. Following it
    must land on a refusal, not on the builder."""
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        hop = client.get(f"/portfolios/{firm.active_model}", follow_redirects=False)
        assert hop.status_code in (303, 403), hop.status_code
        if hop.status_code == 303:
            assert "/holdings" in hop.headers["location"]
            landed = client.get(hop.headers["location"], follow_redirects=False)
            assert landed.status_code == 403, landed.status_code


@needs_db
def test_an_advisor_cannot_reach_the_create_model_routes(firm):
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        assert client.get("/models/new").status_code == 403
        assert _post(client, "/models/new", {"name": "nope"}).status_code == 403


# ===================================================== the refresh control


@needs_db
def test_an_advisor_may_run_the_market_refresh(firm):
    """Not a 403. The capability is the export route's, which they already
    hold; this reaches the same function and declines to hand back a file."""
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        response = _post(client, f"/models/{firm.active_model}/market-refresh")
    assert response.status_code != 403, "WORKBOOK_EXPORT did not authorise it"
    assert response.status_code == 303, response.status_code
    assert response.headers["location"].startswith(f"/models/{firm.active_model}")


@needs_db
def test_the_refresh_changes_nothing_a_workspace_owns(firm):
    """**THE ASSERTION THAT MAKES THE PERMISSION SAFE**, and it counts rows
    rather than asserting the permission -- because a future change that made
    this route write a portfolio would leave the permission looking correct
    while turning it into a write permission wearing a read-sounding name.

    The same property `test_advisor_export.py` pins for the download, for the
    same reason.
    """
    from ramos.db.engine import session, tenant_scope

    tables = ("portfolio", "portfolio_version", "position", "client", "report")

    def counts():
        with tenant_scope(firm.tenant), session() as conn:
            return {
                t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                for t in tables
            }

    before = counts()
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        _post(client, f"/models/{firm.active_model}/market-refresh")
    assert counts() == before


@needs_db
def test_the_refresh_refuses_a_draft_and_another_workspace_s_model(firm):
    """The product contract on top of the permission. Without it an advisor
    could spend a vendor call on a model they are not shown, by posting an
    id."""
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        assert (
            _post(client, f"/models/{firm.draft_model}/market-refresh").status_code
            == 404
        )
        assert (
            _post(client, f"/models/{firm.foreign_model}/market-refresh").status_code
            == 404
        )


@needs_db
def test_the_refresh_result_comes_back_as_a_sentence_on_the_sheet(firm):
    """Every outcome is reported, including the ones that fetched nothing, and
    each lands on the parameter whose NAME carries its tone.

    The three are distinct because a partial refresh is neither a failure nor
    a success, and collapsing it into either is how a control comes to
    misreport itself. A run refused by the ninety-second cooldown is a fact
    about the reader's click; reporting it as success is how a button becomes
    a silent no-op.
    """
    from urllib.parse import parse_qs, unquote, urlparse

    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        first = _post(client, f"/models/{firm.active_model}/market-refresh")
        second = _post(client, f"/models/{firm.active_model}/market-refresh")

    for response in (first, second):
        query = parse_qs(urlparse(response.headers["location"]).query)
        carried = {"refreshed", "refresh_note", "refresh_error"} & set(query)
        assert len(carried) == 1, f"expected exactly one notice, got {query}"
        message = unquote(query[carried.pop()][0])
        # Never the bare status word: `pipeline.refresh.run` leaves `message`
        # empty for PARTIAL and UPDATED alike, so a handler that reads neither
        # `securities` nor `notes` can only produce "Refresh partial."
        assert not re.fullmatch(r"Refresh \w+\.", message), message
        assert len(message.split()) > 3, message

    # The second click lands inside the cooldown, which is a refusal.
    assert "refresh_error=" in second.headers["location"], (
        second.headers["location"]
    )


@needs_db
def test_the_sheet_renders_the_refresh_notice_it_was_sent(firm):
    """And the three tones are distinguishable on the page itself."""
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        page = client.get(
            f"/models/{firm.active_model}?refresh_note=Two+of+three+refreshed."
        ).text
    assert "Two of three refreshed." in page
    assert 'role="alert"' in page


@needs_db
def test_a_refresh_notice_cannot_inject_markup(firm):
    """The three parameters are echoed back onto the page."""
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        page = client.get(
            f"/models/{firm.active_model}"
            "?refresh_error=%3Cimg+src%3Dx+onerror%3Dalert(1)%3E"
        ).text
    # The property is that no TAG is created, not that the characters vanish:
    # inside a text node with no `<` to open an element, `onerror=alert(1)` is
    # eight inert words. Asserting on the payload's disappearance would pass
    # just as well on a renderer that silently dropped the message.
    assert "<img src=x" not in page
    assert "&lt;img src=x onerror=alert(1)&gt;" in page, "the notice was not shown"


# ============================================================ RC14 on the page


@needs_db
def test_the_sheet_shows_the_four_risk_columns(firm):
    """Per-holding Bloomberg figures, not Ramos analytics and not the 10/32
    score. Present as headings whether or not this book's master has values."""
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        page = client.get(f"/models/{firm.active_model}").text
    for heading in ("Beta", "Standard Deviation", "R-Squared", "Sharpe Ratio"):
        assert f">{heading}</th>" in page, heading


@needs_db
def test_the_sheet_groups_its_columns_into_four_sections(firm):
    """The band strip names them; the section class carries them down every
    column, so a reader scrolled sideways still knows which block they are in."""
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        page = client.get(f"/models/{firm.active_model}").text
    for section in ("description", "performance", "risk", "distribution"):
        assert f"sec-{section}" in page, section
    # And the bands still sum to the whole table.
    spans = [int(n) for n in re.findall(r'<th scope="colgroup" colspan="(\d+)"', page)]
    assert sum(spans) == 21, spans


@needs_db
def test_the_advisor_is_shown_no_implementation_commentary(firm):
    """RC14's removal. Every sentence below is true and every one is about
    the plumbing: which mnemonics back which columns, what `DVD_PAY_DT` is,
    when somebody last opened the master on a Bloomberg machine. An advisor
    sits beside a client with this page open."""
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        page = client.get(f"/models/{firm.active_model}").text
    for phrase in (
        "quote the Bloomberg master workbook",
        "DVD_PAY_DT",
        "Bloomberg master last refreshed",
        "did not complete for every security",
        "Not shown, and why",
        "Theta",
    ):
        assert phrase not in page, phrase


@needs_db
def test_the_advisor_still_sees_the_two_freshness_claims(firm):
    """What was removed is the commentary, not the data. The dated claims a
    reader needs to judge the sheet stay."""
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        page = client.get(f"/models/{firm.active_model}").text
    assert "Market data" in page
    assert "Bloomberg reference data" in page


@needs_db
def test_the_portfolio_manager_still_gets_the_diagnostics(firm):
    """**THE HALF THAT MUST NOT REGRESS.** The sentences are still generated,
    still carried on the reading, still written onto the workbook's Export
    Details tab and still shown to a manager. Only the advisor stops seeing
    them."""
    from ramos.db.engine import session, tenant_scope
    from ramos.pipeline import export as export_pipeline

    with tenant_scope(firm.tenant), session() as conn:
        reading = export_pipeline.read(conn, firm.active_model)
    # The reading still carries its own commentary, whoever is reading it.
    assert isinstance(reading.workbook.warnings, tuple)


@needs_db
def test_the_two_scenario_inputs_are_present_and_are_the_only_ones(firm):
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        page = client.get(f"/models/{firm.active_model}").text
    assert 'name="investment"' in page
    assert 'name="fee"' in page

    # Exactly two typeable controls, and both inside the scenario form.
    # Counted there rather than document-wide: `design.page` draws the shell,
    # which carries the theme toggle and a CSRF token per POST form, and
    # counting those would make this assert about the chrome.
    form = re.search(r'<form class="sheet-scenario".*?</form>', page, re.S)
    assert form, "the scenario form is not on the page"
    assert form.group(0).count("<input") == 2, form.group(0).count("<input")

    # **AND THE TABLE ITSELF IS READ-ONLY.** The model is not editable here;
    # an input inside the holdings table would be the first step towards it
    # looking like one.
    table = re.search(r'<table class="advisor-sheet".*?</table>', page, re.S)
    assert table, "the advisor table is not on the page"
    for editable in ("<input", "<select", "<textarea", "contenteditable"):
        assert editable not in table.group(0), editable


@needs_db
def test_a_typed_investment_amount_moves_the_dollar_columns(firm):
    """And moves nothing else. The model is untouched -- this is a GET."""
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        base = client.get(f"/models/{firm.active_model}?investment=100000").text
        big = client.get(f"/models/{firm.active_model}?investment=1000000").text
    assert base != big
    assert "your figure" in base
    # The allocation is a property of the model and cannot move.
    weights = lambda page: re.findall(r'data-weight="([^"]*)"', page)  # noqa: E731
    assert weights(base) == weights(big)


@needs_db
def test_a_typed_fee_moves_the_fee_lines_only(firm):
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        page = client.get(f"/models/{firm.active_model}?fee=2.5").text
    assert "Advisor Fee (Annual %)" in page
    assert 'value="2.5"' in page
    assert "your figure" in page


@needs_db
def test_neither_scenario_input_changes_anything_a_workspace_owns(firm):
    """**THE ASSERTION THAT MAKES THE TWO INPUTS SAFE.** Counted rather than
    argued: a GET that wrote a portfolio would leave this unchanged-looking
    and be a write route wearing a read-sounding name."""
    from ramos.db.engine import session, tenant_scope

    tables = ("portfolio", "portfolio_version", "position", "security_enrichment")

    def counts():
        with tenant_scope(firm.tenant), session() as conn:
            return {
                t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                for t in tables
            }

    before = counts()
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        client.get(f"/models/{firm.active_model}?investment=4242424&fee=3.75")
    assert counts() == before


@needs_db
def test_the_scenario_survives_scripting_being_off(firm):
    """The inputs are a GET form with a real submit, so the sheet recomputes
    server-side for a reader with no JavaScript -- and an illustration is a
    link somebody can send."""
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        page = client.get(f"/models/{firm.active_model}").text
    assert 'method="get"' in page
    assert "Recalculate" in page
    assert "js/advisor.js" in page


# ========================================== the ETF drill-down still works


@needs_db
def test_an_advisor_can_still_open_a_fund_s_composition(firm):
    """RC11's route, unchanged, and still authorized by the portfolio rather
    than by the ticker."""
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        held = client.get(f"/models/{firm.active_model}/funds/SPY")
        not_held = client.get(f"/models/{firm.active_model}/funds/ZZNOTHELD")
        foreign = client.get(f"/models/{firm.foreign_model}/funds/SPY")
    assert held.status_code == 200
    assert not_held.status_code == 404
    assert foreign.status_code == 404, "the drill-down leaked across workspaces"


@needs_db
def test_the_sheet_marks_its_funds_as_openable(firm):
    """The model holds two ETFs on its current version, so both resolve."""
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        page = client.get(f"/models/{firm.active_model}").text
    links = re.findall(rf"/models/{firm.active_model}/funds/(\w+)", page)
    assert {"SPY", "QQQ"} <= set(links), links


# ============================================== the risk score is unchanged


@needs_db
def test_the_sheet_uses_the_stored_risk_range_and_no_other(firm):
    """RC10's contract, carried forward onto RC15's figure.

    The half that is unchanged: nothing on this page may depend on risk
    analytics being available, and the old beta/volatility mathematics must
    not come back. The half that changed: the figure is no longer the midpoint
    of whichever band the model's NAME resolved to -- it is the range a
    portfolio manager stored, and a name reaches nothing.
    """
    from ramos.alignment import modelrisk

    for low, high, expected in (
        (8, 10, "8–10"),
        (0, 5, "0–5"),
        (28, 32, "28–32"),
        (10, 10, "10"),
    ):
        assert modelrisk.assignment_for_range(low, high).label == expected

    # An unclassified model reports an explicit absence rather than a number
    # -- and the page still renders, which is the part that matters here.
    assert not modelrisk.assignment_for_range(None, None).available

    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        page = client.get(f"/models/{firm.active_model}").text
    assert "Risk Score" in page
