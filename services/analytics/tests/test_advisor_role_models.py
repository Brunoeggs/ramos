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

#: The eighteen, written out again on purpose. `test_advisor_model_sheet.py`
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


def test_no_role_s_permission_set_changed():
    """The whole feature must add no permission and widen no grant."""
    assert permissions_for(Role.VIEWER) == {
        Permission.PORTFOLIO_READ,
        Permission.ANALYTICS_READ,
        Permission.REPORT_READ,
        Permission.MONITORING_READ,
        Permission.WORKBOOK_EXPORT,
    }
    assert Permission.PORTFOLIO_WRITE not in permissions_for(Role.VIEWER)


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
    """THE MAIN CHANGE. Eighteen columns, in order, and none of the cockpit."""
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
def test_the_sheet_uses_the_model_name_risk_score_and_no_other(firm):
    """RC10's contract. Nothing on this page may depend on risk analytics
    being available, and the old beta/volatility mathematics must not come
    back."""
    from ramos.alignment import modelrisk

    for name, expected in (
        ("MODEL 1", 10),
        ("MODEL 2", 15),
        ("MODEL 3", 19),
        ("MODEL 4", 23),
        ("MODEL 5", 29),
    ):
        assert modelrisk.score_for_model_name(name).score == expected

    # This model is not one of the five, so it reports an explicit absence
    # rather than a number -- and the page still renders.
    with signed_in(firm.advisor, tenant_slug=firm.slug_) as client:
        page = client.get(f"/models/{firm.active_model}").text
    assert "Ramos Portfolio Risk Score" in page
