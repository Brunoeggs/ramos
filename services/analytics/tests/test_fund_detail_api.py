"""The fund drill-down: what it shows, and who is allowed to see it.

The second half is the point. §30 rules out a
`GET /api/securities/{ticker}/fund-detail` because `etf_holding` and
`security_fund_profile` are SHARED reference data with no tenant column -- so
such a route would have had no row-level backstop, and any signed-in caller
could have read the composition of any fund whose ticker they guessed,
including funds held only by models their role does not reach.

The route is therefore anchored on a portfolio, and these tests assert the three
refusals that anchoring buys: another workspace's model, a model this workspace
has but which does not hold the fund, and a ticker that names nothing. All three
answer 404, because distinguishing them would make the application an oracle
for which funds exist elsewhere.

Its own workspace and its own tickers, like every other database-backed module
here.
"""

from __future__ import annotations

import os
from datetime import date, timedelta

import pytest

from ramos.db import funds as funds_store
from ramos.db import portfolios as portfolio_store
from ramos.db import risk as risk_store
from ramos.db.engine import (
    reset_tenant_scope,
    session,
    set_tenant_scope,
    unscoped_session,
)
from ramos.db.repository import upsert_price_bars, upsert_security
from ramos.enrichment import etf
from ramos.marketdata.types import PriceBar
from ramos.platform.types import Role
from ramos.portfolio import ConstructionMode, Holding, PortfolioDraft, RebalancePolicy, Side
from tests.authenticated import ensure_account, signed_in

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"), reason="needs a database"
)

TENANT = "fund-detail-test"
OTHER_TENANT = "fund-detail-other"
PREFIX = "FundDetail "
FUND = "ZZFDA"
SHARE = "ZZFDS"
UNHELD = "ZZFDX"
TICKERS = (FUND, SHARE, UNHELD)
AS_OF = date(2026, 6, 30)


def _bars(n: int = 60) -> list[PriceBar]:
    out, day = [], date(2026, 1, 5)
    while len(out) < n:
        if day.weekday() < 5:
            out.append(
                PriceBar(day=day, open=100.0, high=101.0, low=99.0, close=100.0,
                         volume=1000)
            )
        day += timedelta(days=1)
    return out


def _clean() -> None:
    from ramos.db import platform as pstore
    from tests import cleanup

    with unscoped_session() as conn:
        ids = [
            str(r[0]) for r in conn.execute(
                "SELECT id FROM security WHERE ticker = ANY(%s)", (list(TICKERS),)
            ).fetchall()
        ]
        for table in ("etf_holding", "etf_holding_summary"):
            if ids:
                conn.execute(
                    f"DELETE FROM {table} WHERE etf_security_id = ANY(%s::uuid[])",
                    (ids,),
                )
        if ids:
            conn.execute(
                "DELETE FROM security_fund_profile WHERE security_id = ANY(%s::uuid[])",
                (ids,),
            )
        tenants = [pstore.tenant_by_slug(conn, s) for s in (TENANT, OTHER_TENANT)]

    for tenant in tenants:
        if tenant is None:
            continue
        token = set_tenant_scope(tenant.id)
        try:
            with session() as conn:
                conn.execute(
                    "DELETE FROM portfolio WHERE name LIKE %s", (PREFIX + "%",)
                )
                conn.execute("DELETE FROM security_portfolio_role")
        finally:
            reset_tenant_scope(token)
    cleanup.purge(list(TICKERS), name_prefix=PREFIX)


@pytest.fixture(scope="module")
def world():
    """One workspace holding a fund, one that does not, and a fund with data."""
    _clean()
    with unscoped_session() as conn:
        ids = {
            FUND: str(upsert_security(conn, ticker=FUND, name="A DRILLDOWN FUND",
                                      asset_type="etf", issue_type="ETF")),
            SHARE: str(upsert_security(conn, ticker=SHARE, name="A DRILLDOWN SHARE",
                                       asset_type="equity",
                                       issue_type="Common Stock")),
            UNHELD: str(upsert_security(conn, ticker=UNHELD, name="AN UNHELD FUND",
                                        asset_type="etf", issue_type="ETF")),
        }
        for ticker, sid in ids.items():
            upsert_price_bars(conn, sid, _bars())

        # A Treasury-shaped composition: real bills, a negative cash line, and
        # a constituent nothing classified.
        rows = [
            etf.HoldingRow(key="BBG1", name="B 0 07/02/26", weight=0.55,
                           asset_class="Governments", security_type="US GOVERNMENT",
                           maturity=date(2026, 7, 2)),
            etf.HoldingRow(key="BBG2", name="B 0 07/09/26", weight=0.50,
                           asset_class="Governments", security_type="US GOVERNMENT",
                           maturity=date(2026, 7, 9)),
            etf.HoldingRow(key="~CASH", name="CASH", weight=-0.05),
            etf.HoldingRow(key="BBG9", name="SOMETHING NEW", weight=0.02),
        ]
        risk_store.upsert_bloomberg_holdings(
            conn, ids[FUND], as_of=AS_OF, rows=rows, disclosed_weight=1.02,
            request_id="g1-test",
        )
        funds_store.upsert_fund_profile(
            conn, ids[FUND],
            {"fund_type": "ETF", "strategy": "Short Duration",
             "inception_date": date(2023, 6, 20), "currency": "USD"},
        )
        funds_store.record_expense_ratio(
            conn, ids[FUND], etf.expense_ratio_fraction(0.07)
        )

    _, tenant_id = ensure_account(
        "fund-detail@ramos.test", tenant_slug=TENANT, tenant_name="Fund Detail Test"
    )
    _, other_id = ensure_account(
        "fund-other@ramos.test", tenant_slug=OTHER_TENANT,
        tenant_name="Fund Detail Other",
    )

    def book(tenant, name, tickers):
        token = set_tenant_scope(tenant)
        try:
            with session() as conn:
                user_id = portfolio_store.current_user_id(conn)
                draft = PortfolioDraft(
                    name=name,
                    construction_mode=ConstructionMode.WEIGHT_MODEL,
                    rebalance_policy=RebalancePolicy.QUARTERLY,
                    holdings=tuple(
                        Holding(ticker=t, target_weight=1.0 / len(tickers),
                                side=Side.LONG)
                        for t in tickers
                    ),
                    cash=0.0,
                )
                pid = str(portfolio_store.create_portfolio(conn, user_id, draft))
                conn.commit()
                return pid
        finally:
            reset_tenant_scope(token)

    state = {
        "ids": ids,
        "tenant_id": tenant_id,
        "other_id": other_id,
        "holds_fund": book(tenant_id, PREFIX + "Holds The Fund", [FUND, SHARE]),
        "no_fund": book(tenant_id, PREFIX + "Shares Only", [SHARE]),
        "elsewhere": book(other_id, PREFIX + "Another Workspace", [FUND]),
    }
    yield state
    _clean()


@pytest.fixture
def client(world):
    with signed_in("fund-detail@ramos.test", tenant_slug=TENANT) as c:
        yield c


# ================================================================ §35: what it shows


def test_the_fund_detail_names_its_composition(client, world):
    r = client.get(f"/api/portfolios/{world['holds_fund']}/funds/{FUND}")
    assert r.status_code == 200
    body = r.json()
    assert body["ticker"] == FUND
    assert body["holdings_as_of"] == AS_OF.isoformat()
    assert body["holdings_count"] == 4


def test_top_holdings_are_ranked_over_the_complete_snapshot(client, world):
    """§16. Ranked in the database over every constituent, then limited for
    display -- not Bloomberg's own top-ten field, which would have made the
    limit the thing that was fetched."""
    body = client.get(
        f"/api/portfolios/{world['holds_fund']}/funds/{FUND}?limit=2"
    ).json()
    assert [h["key"] for h in body["top_holdings"]] == ["BBG1", "BBG2"]
    # The limit is presentation; the snapshot is whole.
    assert body["holdings_count"] == 4


def test_a_treasury_fund_reports_government_exposure(client, world):
    """§14. The drill-down is built around exposure, not around an assumption
    that every fund has equity sectors."""
    body = client.get(
        f"/api/portfolios/{world['holds_fund']}/funds/{FUND}"
    ).json()
    buckets = {e["bucket"]: e["weight"] for e in body["exposures"]}
    assert buckets["Government"] == pytest.approx(1.05)
    assert buckets["Cash"] == pytest.approx(-0.05)


def test_unclassified_weight_is_reported_and_not_dropped(client, world):
    """§17. A drill-down that omitted it would add up to whatever happened to
    be classifiable, under a heading that reads as the whole fund."""
    body = client.get(
        f"/api/portfolios/{world['holds_fund']}/funds/{FUND}"
    ).json()
    assert body["unclassified_weight"] == pytest.approx(0.02)
    assert any(e["bucket"] == "Unclassified" for e in body["exposures"])


def test_maturities_reach_the_payload_for_a_treasury_drilldown(client, world):
    body = client.get(
        f"/api/portfolios/{world['holds_fund']}/funds/{FUND}"
    ).json()
    maturities = [h["maturity"] for h in body["top_holdings"] if h["maturity"]]
    assert maturities == ["2026-07-02", "2026-07-09"]


def test_the_expense_ratio_carries_its_provenance(client, world):
    """§26. And it is not labelled gross or net, because the source does not
    publish a confirmed separate one through the tested fields."""
    body = client.get(
        f"/api/portfolios/{world['holds_fund']}/funds/{FUND}"
    ).json()
    assert body["expense_ratio"] == pytest.approx(0.0007)
    assert body["expense_ratio_field"] == "FUND_EXPENSE_RATIO"
    assert body["expense_ratio_source"] == "master_bloomberg_enrichment"
    assert "gross" not in str(body).lower()


def test_the_published_weights_are_reported_not_repaired(client, world):
    """1.02 is what the fund published. Scaling it to 1.00 would assert that
    the excess belongs somewhere in particular."""
    body = client.get(
        f"/api/portfolios/{world['holds_fund']}/funds/{FUND}"
    ).json()
    assert body["coverage"] == pytest.approx(1.02)


def test_a_fund_with_no_stored_composition_still_answers(client, world):
    """"Ramos has no holdings for this fund" is an answer a screen has to be
    able to give. Returning 404 for it would render identically to a refusal."""
    with unscoped_session() as conn:
        pass
    body = client.get(
        f"/api/portfolios/{world['holds_fund']}/funds/{SHARE}"
    ).json()
    assert body["ticker"] == SHARE
    assert body["holdings_count"] == 0
    assert body["note"]


def test_a_product_label_reaches_the_payload(client, world):
    token = set_tenant_scope(world["tenant_id"])
    try:
        with session() as conn:
            funds_store.set_portfolio_role(conn, world["tenant_id"], FUND, "T Bills")
            conn.commit()
    finally:
        reset_tenant_scope(token)

    body = client.get(
        f"/api/portfolios/{world['holds_fund']}/funds/{FUND}"
    ).json()
    assert body["portfolio_role"] == "T Bills"
    # And it is not masquerading as either of the classifications it is not.
    assert body["asset_type"] != "T Bills"
    assert body["sector_canonical"] != "T Bills"


# ========================================================== §0 and §30: access


def test_a_model_that_does_not_hold_the_fund_cannot_reach_it(client, world):
    """Knowing a ticker grants nothing. This is the refusal that makes the
    portfolio -- rather than the ticker -- the unit of authorization."""
    r = client.get(f"/api/portfolios/{world['no_fund']}/funds/{FUND}")
    assert r.status_code == 404


def test_another_workspaces_model_does_not_exist_to_this_caller(client, world):
    """Row-level security already guaranteed this for the portfolio; the point
    is that the fund route inherits it rather than going round it."""
    r = client.get(f"/api/portfolios/{world['elsewhere']}/funds/{FUND}")
    assert r.status_code == 404


def test_a_ticker_that_names_nothing_answers_the_same_way(client, world):
    r = client.get(f"/api/portfolios/{world['holds_fund']}/funds/NOSUCHTICKER")
    assert r.status_code == 404


def test_every_refusal_is_the_same_answer(client, world):
    """"Not yours", "does not exist" and "that model does not hold that fund"
    are one answer, or the application is an oracle for which funds exist in
    other workspaces."""
    bodies = {
        client.get(f"/api/portfolios/{world[key]}/funds/{ticker}").text
        for key, ticker in (
            ("no_fund", FUND),
            ("elsewhere", FUND),
            ("holds_fund", "NOSUCHTICKER"),
        )
    }
    assert len(bodies) == 1


def test_an_anonymous_caller_is_refused():
    from fastapi.testclient import TestClient

    from ramos.api.app import app

    with TestClient(app) as anon:
        r = anon.get(
            "/api/portfolios/00000000-0000-0000-0000-000000000000/funds/ZZFDA",
            follow_redirects=False,
        )
    assert r.status_code in (302, 303, 401, 403, 404)
    assert "BBG1" not in r.text


def test_an_advisor_may_read_a_fund_their_model_holds(world):
    """§0-B. An advisor consumes the result; they gain no administration.

    `VIEWER` is the advisor role and it carries `PORTFOLIO_READ`, which is what
    this route asks for. No permission was added and none was widened.
    """
    ensure_account(
        "fund-advisor@ramos.test", role=Role.VIEWER, tenant_slug=TENANT
    )
    with signed_in("fund-advisor@ramos.test", tenant_slug=TENANT) as advisor:
        r = advisor.get(f"/api/portfolios/{world['holds_fund']}/funds/{FUND}")
        assert r.status_code == 200
        assert r.json()["holdings_count"] == 4


def test_an_advisor_still_cannot_reach_the_bloomberg_administration(world):
    """§0's security requirement, enforced server-side rather than by hiding a
    nav row. The whole master workflow stays `TENANT_MANAGE`; adding the ETF
    layer widened nothing."""
    ensure_account(
        "fund-advisor@ramos.test", role=Role.VIEWER, tenant_slug=TENANT
    )
    with signed_in("fund-advisor@ramos.test", tenant_slug=TENANT) as advisor:
        for path in (
            "/admin/enrichment",
            "/admin/enrichment/master",
        ):
            r = advisor.get(path, follow_redirects=False)
            assert r.status_code in (302, 303, 401, 403, 404), path
        for path in (
            "/admin/enrichment/sync",
            "/admin/enrichment/import",
            "/admin/enrichment/master",
        ):
            r = advisor.post(path, follow_redirects=False)
            assert r.status_code in (302, 303, 401, 403, 404), path


def test_the_master_workflow_permission_did_not_change():
    """The four Bloomberg routes are still owner-tier, by inspection of the
    inventory rather than by behaviour -- so a future change that relaxed one
    fails here even if no test happened to exercise it."""
    from ramos.platform.routes import ACCESS
    from ramos.platform.types import Permission

    for key in (
        ("GET", "/admin/enrichment"),
        ("POST", "/admin/enrichment/sync"),
        ("POST", "/admin/enrichment/import"),
        ("GET", "/admin/enrichment/master"),
        ("POST", "/admin/enrichment/master"),
    ):
        assert ACCESS[key].permission is Permission.TENANT_MANAGE, key


def test_the_drilldown_screen_renders_inside_the_model(client, world):
    """§29. A destination rather than a modal, so it works with scripting off
    -- and the classification chip that leads to it is an ordinary link."""
    r = client.get(f"/models/{world['holds_fund']}/funds/{FUND}")
    assert r.status_code == 200
    assert "B 0 07/02/26" in r.text
    assert "Government" in r.text
    # The workspace shell is around it, so there is a way back out.
    assert "/models" in r.text


def test_the_screen_states_unclassified_weight_rather_than_omitting_it(
    client, world
):
    r = client.get(f"/models/{world['holds_fund']}/funds/{FUND}")
    assert "unclassified" in r.text.lower()


def test_the_screen_refuses_a_fund_the_model_does_not_hold(client, world):
    r = client.get(f"/models/{world['no_fund']}/funds/{FUND}")
    assert r.status_code == 404
    assert "B 0 07/02/26" not in r.text


# ============================================ RC15: the allocation ring

# The ring is drawn from the SAME payload this module has been asserting
# against all along. These tests exist to hold that identity -- the chart and
# the table must not become two readings of one fund -- and to pin the
# behaviour of this fixture's deliberately awkward composition: positive bills
# against a negative cash line, one constituent nothing classified, and
# published weights totalling 102%.


def test_the_chart_and_the_table_are_built_from_one_snapshot(client, world):
    """Not "both are correct" -- one list, ranked once.

    `pipeline.funds.fund_detail` builds `top_holdings` and `allocation` from
    the same `HoldingRow` list in the same call, so a chart describing a
    different composition from the table under it is unreachable rather than
    merely unlikely.
    """
    detail = client.get(
        f"/api/portfolios/{world['holds_fund']}/funds/{FUND}"
    ).json()
    drawn = {
        s["label"]: s["weight"]
        for s in detail["allocation"]["slices"]
        if not s["is_other"]
    }
    for holding in detail["top_holdings"]:
        label = holding["name"] or holding["ticker"] or holding["key"]
        if holding["weight"] is not None and holding["weight"] > 0:
            assert label in drawn, label
            assert drawn[label] == pytest.approx(holding["weight"])


def test_the_ring_reaches_the_rendered_screen_above_the_table(client, world):
    """Both, in that order. The table is not replaced by the picture."""
    page = client.get(f"/models/{world['holds_fund']}/funds/{FUND}").text
    assert 'class="ring"' in page
    assert "Allocation" in page
    assert "Top holdings" in page
    assert page.index("Allocation") < page.index("Top holdings")
    # Every row the table had before RC15 is still there.
    for name in ("B 0 07/02/26", "B 0 07/09/26", "SOMETHING NEW"):
        assert name in page, name


def test_a_treasury_constituent_with_no_gics_still_gets_an_arc(client, world):
    """CLIP's shape. The chart is allocation, never classification.

    These bills carry no GICS and no BICS, and `SOMETHING NEW` carries no asset
    class at all. Dropping an unclassified constituent from the ring would
    leave a Treasury fund looking empty beside a table listing every bill.
    """
    detail = client.get(
        f"/api/portfolios/{world['holds_fund']}/funds/{FUND}"
    ).json()
    labels = [s["label"] for s in detail["allocation"]["slices"]]
    assert "B 0 07/02/26" in labels
    assert "SOMETHING NEW" in labels


def test_the_negative_cash_line_gets_no_arc_and_is_named_on_the_screen(
    client, world
):
    """A negative is not a sector of a circle, and its absence is explained.

    Silently dropping it would leave a reader unable to reconcile the ring with
    the table beside it, which lists the cash line with its own negative weight.
    """
    detail = client.get(
        f"/api/portfolios/{world['holds_fund']}/funds/{FUND}"
    ).json()
    allocation = detail["allocation"]
    assert allocation["negative"] == 1
    assert all(s["weight"] > 0 for s in allocation["slices"])
    assert any("CASH" in label for label, _why in allocation["excluded"])

    page = client.get(f"/models/{world['holds_fund']}/funds/{FUND}").text
    assert "have no arc" in page


def test_the_published_weights_are_not_scaled_to_close_the_ring(client, world):
    """102% published stays 102% in the legend.

    The ring's denominator grows so it can close; not one arc is shrunk below
    the weight the fund published, and the screen says the total exceeds a
    whole rather than hiding it.
    """
    detail = client.get(
        f"/api/portfolios/{world['holds_fund']}/funds/{FUND}"
    ).json()
    allocation = detail["allocation"]
    published = {h["key"]: h["weight"] for h in detail["top_holdings"]}
    for piece in allocation["slices"]:
        if not piece["is_other"] and piece["key"] in published:
            assert piece["weight"] == pytest.approx(published[piece["key"]])
    assert allocation["denominator"] > 1.0

    page = client.get(f"/models/{world['holds_fund']}/funds/{FUND}").text
    assert "more than a" in page


def test_a_fund_with_four_constituents_has_no_other_slice(client, world):
    """Ten or fewer: each holding is itself."""
    detail = client.get(
        f"/api/portfolios/{world['holds_fund']}/funds/{FUND}"
    ).json()
    assert not any(s["is_other"] for s in detail["allocation"]["slices"])


def test_a_fund_with_no_composition_draws_no_ring_and_keeps_the_page(client, world):
    """A professional empty state, and the screen still works.

    `SHARE` is an ordinary equity with no stored composition. The page must
    answer 200, say why there is nothing, and not draw a grey circle that reads
    as "this fund is empty".
    """
    page = client.get(f"/models/{world['holds_fund']}/funds/{SHARE}")
    assert page.status_code == 200
    assert 'class="ring"' not in page.text
    assert "No composition stored" in page.text


def test_the_ring_did_not_widen_who_can_read_a_fund(client, world):
    """Every refusal this module already asserted, re-asserted with the chart
    in place. A new section on a screen must not become a new way in."""
    for path in (
        f"/api/portfolios/{world['no_fund']}/funds/{FUND}",
        f"/api/portfolios/{world['elsewhere']}/funds/{FUND}",
        f"/api/portfolios/{world['holds_fund']}/funds/{UNHELD}",
    ):
        assert client.get(path).status_code == 404, path


def test_the_chart_added_no_route_and_no_permission():
    """One screen, one route, unchanged. The ring is rendered into the page
    that already existed rather than fetched by it."""
    from ramos.platform.routes import ACCESS
    from ramos.platform.types import Permission

    assert ACCESS[
        ("GET", "/models/{model_id}/funds/{ticker}")
    ].permission is Permission.PORTFOLIO_READ

    # EXACTLY the two fund routes that existed before RC15, and no third.
    #
    # The first version of this test swept every path for the substrings
    # "ring", "donut" and "allocation" -- and "ring" is inside "monitoring",
    # so it failed on seven pre-existing routes that have nothing to do with
    # funds. A substring sweep over a route table is a bad assertion whatever
    # it is looking for; naming the set is the real property.
    fund_routes = {
        (method, path) for method, path in ACCESS if "/funds" in path
    }
    assert fund_routes == {
        ("GET", "/models/{model_id}/funds/{ticker}"),
        ("GET", "/api/portfolios/{portfolio_id}/funds/{ticker}"),
    }
