"""The PM-assigned Risk Score Range against the database: who may set it, what
survives, and what a name no longer buys.

The pure half -- validation, labels, the payload shape, the absence of the name
resolver from the executable source -- is `test_risk_range.py`. This module is
the half that needs real rows: persistence across a reload and an activation,
the write path's authorization, tenant isolation, and the two screens.

**The single most important test here is
`test_a_model_named_model_one_receives_no_score_at_all`.** RC14 displayed
10 / 32 for any portfolio called "Model 1", on no evidence but the name. A new
model called that must now get nothing, and if it ever gets 10 again this is
the test that says so.
"""

from __future__ import annotations

import os

import pytest

from ramos.db import portfolios as portfolio_store
from ramos.db.engine import session, tenant_scope
from ramos.platform.types import Role
from ramos.portfolio.types import (
    ConstructionMode,
    Holding,
    PortfolioDraft,
    PortfolioStatus,
    Side,
)
from tests.authenticated import ensure_account, signed_in, unique_tenant

pytestmark = pytest.mark.skipif(
    not os.environ.get("DATABASE_URL"), reason="needs a database"
)


def _draft(name: str) -> PortfolioDraft:
    return PortfolioDraft(
        name=name,
        construction_mode=ConstructionMode.WEIGHT_MODEL,
        holdings=(
            Holding(ticker="SPY", target_weight=0.6, side=Side.LONG),
            Holding(ticker="QQQ", target_weight=0.4, side=Side.LONG),
        ),
    )


@pytest.fixture(scope="module")
def firm():
    """One workspace with all four roles, and a second workspace to be refused."""
    slug = unique_tenant("RiskRange")
    owner_email = f"owner-{slug}@ramos.test"
    owner_id, tenant_id = ensure_account(
        owner_email, role=Role.OWNER, tenant_slug=slug, tenant_name="RiskRange"
    )
    admin_email = f"admin-{slug}@ramos.test"
    ensure_account(admin_email, role=Role.ADMIN, tenant_slug=slug)
    member_email = f"pm-{slug}@ramos.test"
    ensure_account(member_email, role=Role.MEMBER, tenant_slug=slug)
    viewer_email = f"advisor-{slug}@ramos.test"
    ensure_account(viewer_email, role=Role.VIEWER, tenant_slug=slug)

    with tenant_scope(tenant_id), session() as conn:
        classified = str(
            portfolio_store.create_portfolio(
                conn, owner_id, _draft("ZZRRClassified"),
                risk_score_min=8, risk_score_max=10,
            )
        )
        blank = str(
            portfolio_store.create_portfolio(conn, owner_id, _draft("ZZRRBlank"))
        )
        # The name that used to be worth 10 / 32 all by itself.
        named = str(
            portfolio_store.create_portfolio(conn, owner_id, _draft("Model 1"))
        )
        drafted = str(
            portfolio_store.create_portfolio(
                conn, owner_id, _draft("ZZRRDraft"),
                risk_score_min=28, risk_score_max=32,
            )
        )
        portfolio_store.set_status(conn, drafted, PortfolioStatus.DRAFT.value)

    other_slug = unique_tenant("RiskOther")
    other_owner = f"owner-{other_slug}@ramos.test"
    other_id, other_tenant = ensure_account(
        other_owner, role=Role.OWNER, tenant_slug=other_slug, tenant_name="RiskOther"
    )
    with tenant_scope(other_tenant), session() as conn:
        foreign = str(
            portfolio_store.create_portfolio(
                conn, other_id, _draft("ZZRRForeign"),
                risk_score_min=15, risk_score_max=18,
            )
        )

    class Firm:
        slug_ = slug
        owner = owner_email
        admin = admin_email
        member = member_email
        viewer = viewer_email
        tenant = tenant_id
        classified_ = classified
        blank_ = blank
        named_ = named
        drafted_ = drafted
        foreign_ = foreign
        other_slug_ = other_slug
        other_owner_ = other_owner

    return Firm


def _range(model_id: str, tenant_id: str) -> tuple[int | None, int | None]:
    with tenant_scope(tenant_id), session() as conn:
        return portfolio_store.risk_ranges_for(conn, [model_id])[model_id]


# ============================================================ E: persistence


def test_a_range_set_at_creation_survives_a_reload(firm):
    assert _range(firm.classified_, firm.tenant) == (8, 10)


def test_an_unclassified_model_stores_two_nulls(firm):
    """The ordinary state of a new model, and it is not a zero."""
    assert _range(firm.blank_, firm.tenant) == (None, None)


def test_a_range_survives_activation(firm):
    """Activation writes one column on the portfolio row and touches nothing else.

    It creates no version and moves no `is_current` flag, so a sibling column
    on the same row survives by construction -- which is the clearest reason
    the range belongs on `portfolio` rather than on `portfolio_version`.
    """
    assert _range(firm.drafted_, firm.tenant) == (28, 32)
    with tenant_scope(firm.tenant), session() as conn:
        portfolio_store.set_status(conn, firm.drafted_, PortfolioStatus.ACTIVE.value)
    assert _range(firm.drafted_, firm.tenant) == (28, 32)


def test_a_range_survives_a_new_version(firm):
    """Holdings are versioned; the classification is not, and that is deliberate.

    `rebalance_policy`, `construction_mode` and `name` behave identically --
    every historical version is read with today's value. Where a figure must be
    pinned to a moment, Phase 7 copies it into `AnalysisSnapshot` at build
    time; that, and not a version column, is this codebase's mechanism for
    "what did this say in March".
    """
    with tenant_scope(firm.tenant), session() as conn:
        before = portfolio_store.get_portfolio(conn, firm.classified_)["version_no"]
        portfolio_store.save_version(
            conn, firm.classified_, _draft("ZZRRClassified")
        )
        after = portfolio_store.get_portfolio(conn, firm.classified_)["version_no"]
    assert after == before + 1
    assert _range(firm.classified_, firm.tenant) == (8, 10)


def test_clearing_a_range_is_possible_and_is_not_a_zero(firm):
    """"Nobody has decided" must be reachable again after a decision.

    Storing `0, 0` instead would be a classification -- the least risky model
    the firm runs -- attributed to somebody who was trying to undo one.
    """
    with tenant_scope(firm.tenant), session() as conn:
        pid = str(portfolio_store.create_portfolio(
            conn, portfolio_store.current_user_id(conn),
            _draft("ZZRRClearMe"), risk_score_min=12, risk_score_max=14,
        ))
    assert _range(pid, firm.tenant) == (12, 14)
    with tenant_scope(firm.tenant), session() as conn:
        portfolio_store.set_risk_range(conn, pid, None, None)
    assert _range(pid, firm.tenant) == (None, None)


def test_the_database_refuses_a_range_the_axis_does_not_contain(firm):
    """`pf_risk_range` is the backstop behind the form's own validation.

    The handler refuses these first and with a better message. This asserts the
    database would refuse them anyway, so a future path that forgets to
    validate writes nothing rather than storing a 40 / 32.
    """
    import psycopg

    with tenant_scope(firm.tenant), session() as conn:
        pid = str(portfolio_store.create_portfolio(
            conn, portfolio_store.current_user_id(conn), _draft("ZZRRConstraint")
        ))
    for low, high in ((-1, 5), (8, 33), (15, 8), (8, None), (None, 10)):
        with pytest.raises(psycopg.errors.CheckViolation):
            with tenant_scope(firm.tenant), session() as conn:
                portfolio_store.set_risk_range(conn, pid, low, high)


# ================================================== E: no name fallback remains


def test_a_model_named_model_one_receives_no_score_at_all(firm):
    """THE TEST THIS RELEASE EXISTS FOR.

    RC14 displayed 10 / 32 for any portfolio whose name normalised to
    "model 1". This model is called exactly that, was created after migration
    018 ran, and must carry nothing -- a name is not a risk assessment.
    """
    assert _range(firm.named_, firm.tenant) == (None, None)

    with signed_in(firm.owner, tenant_slug=firm.slug_) as client:
        payload = client.get(
            f"/api/portfolios/{firm.named_}/model-risk"
        ).json()
    assert payload["risk_score_min"] is None
    assert payload["risk_score_max"] is None
    assert payload["assignment_source"] is None


@pytest.mark.parametrize("name", ["Model 2", "MODEL 3", "  model   4 ", "Model 5"])
def test_no_canonical_name_confers_a_range_on_a_new_model(firm, name):
    """Every one of the five, in the casings the old resolver normalised."""
    with tenant_scope(firm.tenant), session() as conn:
        pid = str(portfolio_store.create_portfolio(
            conn, portfolio_store.current_user_id(conn), _draft(name)
        ))
    assert _range(pid, firm.tenant) == (None, None)


def test_renaming_a_classified_model_does_not_change_its_range(firm):
    """The range is the model's classification, not a function of its label."""
    with tenant_scope(firm.tenant), session() as conn:
        pid = str(portfolio_store.create_portfolio(
            conn, portfolio_store.current_user_id(conn), _draft("ZZRRRename"),
            risk_score_min=19, risk_score_max=19,
        ))
        portfolio_store.update_portfolio_meta(conn, pid, _draft("Model 5"))
    assert _range(pid, firm.tenant) == (19, 19)


# ========================================================== D: authorization


@pytest.mark.parametrize("who", ["owner", "admin", "member"])
def test_a_pm_role_can_set_a_range_through_the_builder(firm, who):
    """OWNER, ADMIN and MEMBER all hold `PORTFOLIO_WRITE`, which the builder
    carries. No new permission was created for this field."""
    email = {"owner": firm.owner, "admin": firm.admin, "member": firm.member}[who]
    with tenant_scope(firm.tenant), session() as conn:
        pid = str(portfolio_store.create_portfolio(
            conn, portfolio_store.current_user_id(conn), _draft(f"ZZRRSet{who}")
        ))
    with signed_in(email, tenant_slug=firm.slug_) as client:
        page = client.get(f"/models/{pid}/holdings")
        assert page.status_code == 200
        assert "risk_score_min" in page.text, "the form has no range input"
        resp = client.post(
            f"/portfolios/{pid}",
            data={
                "action": "save",
                "name": f"ZZRRSet{who}",
                "construction_mode": "weight_model",
                "rebalance_policy": "quarterly",
                "cash": "0",
                "risk_score_min": "13",
                "risk_score_max": "16",
                "ticker": ["SPY", "QQQ"],
                "weight": ["60", "40"],
                "side": ["long", "long"],
            },
            follow_redirects=False,
        )
    assert resp.status_code in (200, 303), resp.status_code
    assert _range(pid, firm.tenant) == (13, 16), f"{who} could not set a range"


def test_a_viewer_is_refused_the_write_server_side(firm):
    """NOT by hiding the input. `_VIEWER` does not carry `PORTFOLIO_WRITE`, so
    the middleware refuses the POST before any handler runs -- which holds
    whether or not a form was rendered, and whether or not one was hand-built.
    """
    with signed_in(firm.viewer, tenant_slug=firm.slug_) as client:
        resp = client.post(
            f"/portfolios/{firm.blank_}",
            data={
                "action": "save",
                "name": "ZZRRBlank",
                "construction_mode": "weight_model",
                "rebalance_policy": "quarterly",
                "cash": "0",
                "risk_score_min": "0",
                "risk_score_max": "1",
                "ticker": ["SPY", "QQQ"],
                "weight": ["60", "40"],
                "side": ["long", "long"],
            },
            follow_redirects=False,
        )
    assert resp.status_code in (302, 303, 401, 403, 404), resp.status_code
    # And the refusal was real: nothing was written.
    assert _range(firm.blank_, firm.tenant) == (None, None)


def test_the_builder_is_not_offered_to_a_viewer_at_all(firm):
    """RC13's boundary, re-asserted with a new field on the form behind it."""
    with signed_in(firm.viewer, tenant_slug=firm.slug_) as client:
        resp = client.get(f"/models/{firm.blank_}/holdings", follow_redirects=False)
    assert resp.status_code in (302, 303, 401, 403, 404)


def test_the_range_field_added_no_route_and_no_permission():
    """It rides the builder's existing POST. A dedicated endpoint would have
    been a second write surface to authorize."""
    from ramos.platform.routes import ACCESS
    from ramos.platform.types import Permission

    assert ACCESS[("POST", "/portfolios/{portfolio_id}")].permission is (
        Permission.PORTFOLIO_WRITE
    )
    assert not any(
        "risk-range" in path or "risk_score" in path for _m, path in ACCESS
    )
    assert not any(p.value == "risk.range" for p in Permission)


def test_another_workspace_cannot_read_or_write_a_range(firm):
    """Tenant isolation, on the new columns as on every other.

    `portfolio` carries `FORCE` row-level security, so the foreign model does
    not exist to this caller -- the write finds no row and the read answers
    404.
    """
    with signed_in(firm.owner, tenant_slug=firm.slug_) as client:
        assert client.get(
            f"/api/portfolios/{firm.foreign_}/model-risk"
        ).status_code == 404
        resp = client.post(
            f"/portfolios/{firm.foreign_}",
            data={
                "action": "save",
                "name": "ZZRRForeign",
                "construction_mode": "weight_model",
                "rebalance_policy": "quarterly",
                "cash": "0",
                "risk_score_min": "0",
                "risk_score_max": "0",
                "ticker": ["SPY"],
                "weight": ["100"],
                "side": ["long"],
            },
            follow_redirects=False,
        )
    assert resp.status_code in (303, 404, 403)
    with tenant_scope(firm.tenant), session() as conn:
        assert portfolio_store.risk_ranges_for(conn, [firm.foreign_]) == {}
    # Untouched in its own workspace.
    _, other_tenant = ensure_account(
        firm.other_owner_, tenant_slug=firm.other_slug_
    )
    assert _range(firm.foreign_, other_tenant) == (15, 18)


# =============================================================== C: validation


@pytest.mark.parametrize(
    "low, high",
    [("-1", "5"), ("8", "33"), ("15", "8"), ("abc", "10"), ("8", ""), ("8.5", "9")],
)
def test_an_invalid_range_is_refused_with_a_message_and_writes_nothing(
    firm, low, high
):
    """The form re-renders with a reason and the model keeps its old value.

    A refusal that cleared the field would be how somebody saves a model with
    no classification while believing they set one.
    """
    with tenant_scope(firm.tenant), session() as conn:
        pid = str(portfolio_store.create_portfolio(
            conn, portfolio_store.current_user_id(conn), _draft("ZZRRBad"),
            risk_score_min=20, risk_score_max=21,
        ))
    with signed_in(firm.owner, tenant_slug=firm.slug_) as client:
        resp = client.post(
            f"/portfolios/{pid}",
            data={
                "action": "save",
                "name": "ZZRRBad",
                "construction_mode": "weight_model",
                "rebalance_policy": "quarterly",
                "cash": "0",
                "risk_score_min": low,
                "risk_score_max": high,
                "ticker": ["SPY", "QQQ"],
                "weight": ["60", "40"],
                "side": ["long", "long"],
            },
            follow_redirects=False,
        )
    assert resp.status_code == 200, "a refusal must re-render, not redirect"
    assert "Risk Score Range" in resp.text
    # The typed values survive the refusal so they can be corrected.
    assert low in resp.text
    assert _range(pid, firm.tenant) == (20, 21), "a refused save changed the row"


def test_leaving_both_boxes_blank_is_a_valid_unclassified_model(firm):
    with tenant_scope(firm.tenant), session() as conn:
        pid = str(portfolio_store.create_portfolio(
            conn, portfolio_store.current_user_id(conn), _draft("ZZRRBlankSave")
        ))
    with signed_in(firm.owner, tenant_slug=firm.slug_) as client:
        resp = client.post(
            f"/portfolios/{pid}",
            data={
                "action": "save",
                "name": "ZZRRBlankSave",
                "construction_mode": "weight_model",
                "rebalance_policy": "quarterly",
                "cash": "0",
                "risk_score_min": "",
                "risk_score_max": "",
                "ticker": ["SPY", "QQQ"],
                "weight": ["60", "40"],
                "side": ["long", "long"],
            },
            follow_redirects=False,
        )
    assert resp.status_code in (200, 303)
    assert _range(pid, firm.tenant) == (None, None)


def test_the_edit_form_prefills_the_stored_range(firm):
    """A form that opens blank on a classified model invites somebody to save
    the classification away by not retyping it."""
    with signed_in(firm.owner, tenant_slug=firm.slug_) as client:
        page = client.get(f"/models/{firm.classified_}/holdings").text
    assert 'name="risk_score_min"' in page
    assert 'value="8"' in page
    assert 'value="10"' in page


# ================================================================ the screens


def test_the_models_table_shows_the_range(firm):
    with signed_in(firm.owner, tenant_slug=firm.slug_) as client:
        page = client.get("/models").text
    assert "8–10" in page
    assert "/ 32" in page


def test_the_advisor_sees_the_range_and_no_way_to_change_it(firm):
    """Display only, on every advisor surface.

    Asserted on the rendered page as well as on the refusal above: an advisor
    must not be shown a control that will refuse them, and must not be shown a
    figure they could mistake for one they set.
    """
    with signed_in(firm.viewer, tenant_slug=firm.slug_) as client:
        listing = client.get("/models").text
        sheet = client.get(f"/models/{firm.classified_}").text
    assert "8–10" in listing
    assert "/ 32" in listing
    for page in (listing, sheet):
        assert 'name="risk_score_min"' not in page
        assert 'name="risk_score_max"' not in page


def test_an_unclassified_model_reads_as_unclassified_on_both_screens(firm):
    with signed_in(firm.owner, tenant_slug=firm.slug_) as pm:
        pm_page = pm.get("/models").text
    with signed_in(firm.viewer, tenant_slug=firm.slug_) as advisor:
        advisor_page = advisor.get("/models").text
    for page in (pm_page, advisor_page):
        assert "Not classified" in page
