"""The advisor role: may download the workbook, may not touch a portfolio.

This file exists because of one bundled permission. Both Excel download routes
required `PORTFOLIO_WRITE`, so the only way to let somebody hand a client a
spreadsheet was to also let them rewrite holdings and weights. `WORKBOOK_EXPORT`
splits those apart, and everything below is the proof that it split them cleanly
rather than merely renaming the grant.

Three properties, and the third is the one that makes the first two safe:

1. a viewer can download both workbooks;
2. a viewer still cannot change anything;
3. **the download itself changes nothing a workspace owns** — no portfolio, no
   version, no position. If that were false, the permission would be a
   `PORTFOLIO_WRITE` wearing a smaller name.
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")

from ramos.platform.routes import ACCESS  # noqa: E402
from ramos.platform.types import (  # noqa: E402
    Permission,
    Role,
    permissions_for,
)
from tests.authenticated import (  # noqa: E402
    csrf,
    ensure_account,
    needs_db,
    signed_in,
    unique_tenant,
)


# ===================================================== the permission itself
#
# No database needed: these are facts about the model.


def test_the_export_routes_no_longer_demand_portfolio_write():
    """The whole point, asserted at the inventory rather than through a request."""
    for path in ("/models/{model_id}/export.xlsx", "/models/export-all.xlsx"):
        rule = ACCESS[("POST", path)]
        assert rule.permission is Permission.WORKBOOK_EXPORT, (
            f"{path} requires {rule.permission}"
        )
        assert rule.csrf, f"{path} lost its CSRF requirement"


def test_a_viewer_holds_the_export_permission_and_no_write_permission():
    viewer = permissions_for(Role.VIEWER)
    assert Permission.WORKBOOK_EXPORT in viewer
    for forbidden in (
        Permission.PORTFOLIO_WRITE,
        Permission.INVESTOR_PROFILE_WRITE,
        Permission.MONITORING_WRITE,
        Permission.TRANSITION_WRITE,
        Permission.SNAPSHOT_CREATE,
        Permission.REPORT_GENERATE,
        Permission.SECURITY_ONBOARD,
        Permission.USER_MANAGE,
        Permission.APIKEY_MANAGE,
        Permission.TENANT_MANAGE,
        Permission.AUDIT_READ,
    ):
        assert forbidden not in viewer, f"a viewer gained {forbidden.value}"


def test_the_new_permission_did_not_widen_any_other_role():
    """Every role above viewer inherits from it, so the grant must be additive
    and nothing else. Asserted as exact sets so a stray edit is visible."""
    viewer = permissions_for(Role.VIEWER)
    member = permissions_for(Role.MEMBER)
    admin = permissions_for(Role.ADMIN)
    owner = permissions_for(Role.OWNER)

    assert viewer < member < admin < owner
    assert member - viewer == {
        # THE ADVISOR SPLIT. `ANALYTICS_READ` was held by both roles and is now
        # a manager's; `MODEL_WORKSPACE` is new and was never a viewer's. They
        # appear in this delta rather than in the viewer's own set, which is
        # the whole of what "an advisor is not a portfolio manager" means in
        # authorization terms.
        Permission.ANALYTICS_READ,
        Permission.MODEL_WORKSPACE,
        Permission.PORTFOLIO_WRITE,
        # Was CLIENT_WRITE. Renamed, not re-granted: the same role holds the same
        # authority over the same two Alignment routes. The exact-set assertion is
        # what proves the Clients removal did not widen anything.
        Permission.INVESTOR_PROFILE_WRITE,
        Permission.SNAPSHOT_CREATE,
        Permission.REPORT_GENERATE,
        Permission.MONITORING_WRITE,
        Permission.TRANSITION_WRITE,
        Permission.SCENARIO_RUN,
        Permission.OPTIMIZER_RUN,
        Permission.SECURITY_ONBOARD,
    }
    assert admin - member == {
        Permission.USER_MANAGE,
        Permission.APIKEY_MANAGE,
        Permission.AUDIT_READ,
    }
    # ENRICHMENT_SYNC is owner-only by design, and it is here rather than in
    # `_ADMIN` for a reason worth not losing: a key's authority is its scopes
    # INTERSECTED with its owner's role, so a permission no role carries makes
    # every key holding it inert -- it had to be reachable by somebody. Owner
    # and only owner, matching `/admin/enrichment/*`, because the Bloomberg
    # master is administered by whoever runs the workspace.
    #
    # It widens no *person's* practical authority the way a normal permission
    # would: it authorises two agent routes and nothing else, and the test below
    # pins that an agent key can reach nothing more.
    assert owner - admin == {Permission.TENANT_MANAGE, Permission.ENRICHMENT_SYNC}


def test_no_api_key_scope_can_reach_the_export():
    """The workbook is a browser download. It is not part of the public API
    surface, and a key must not become a second way to spend the vendor
    credential."""
    for path in ("/models/{model_id}/export.xlsx", "/models/export-all.xlsx"):
        assert not ACCESS[("POST", path)].api_key, f"{path} became key-reachable"

    from ramos.platform.types import SCOPE_PERMISSIONS

    for scope, granted in SCOPE_PERMISSIONS.items():
        assert Permission.WORKBOOK_EXPORT not in granted, (
            f"scope {scope} grants the workbook export"
        )


# ============================================================ the advisor
#
# A real account at Role.VIEWER, signing in through the real login route.


@pytest.fixture(scope="module")
def advisor():
    """A viewer-role account in its own workspace, with one model to export."""
    from ramos.db.engine import session, tenant_scope
    from ramos.db import portfolios as portfolio_store
    from ramos.portfolio.types import (
        ConstructionMode,
        Holding,
        PortfolioDraft,
        Side,
    )

    slug = unique_tenant("Advisory")
    owner_email = f"owner-{slug}@ramos.test"
    owner_id, tenant_id = ensure_account(
        owner_email, role=Role.OWNER, tenant_slug=slug, tenant_name="Advisory"
    )
    advisor_email = f"advisor-{slug}@ramos.test"
    ensure_account(advisor_email, role=Role.VIEWER, tenant_slug=slug)

    draft = PortfolioDraft(
        name="Advisory model",
        construction_mode=ConstructionMode.WEIGHT_MODEL,
        holdings=(
            Holding(ticker="SPY", target_weight=0.6, side=Side.LONG),
            Holding(ticker="QQQ", target_weight=0.4, side=Side.LONG),
        ),
    )
    with tenant_scope(tenant_id), session() as conn:
        model_id = str(portfolio_store.create_portfolio(conn, owner_id, draft))

    class Advisor:
        email = advisor_email
        slug_ = slug
        tenant = tenant_id
        model = model_id

    return Advisor()


def _post(client, path):
    client.headers["x-csrf-token"] = csrf(client)
    return client.post(path, follow_redirects=False)


@needs_db
def test_an_advisor_can_download_the_single_model_workbook(advisor):
    """The property this whole change exists for."""
    with signed_in(advisor.email, tenant_slug=advisor.slug_) as client:
        response = _post(client, f"/models/{advisor.model}/export.xlsx")
    assert response.status_code != 403, (
        "the advisor was refused the download that WORKBOOK_EXPORT authorises"
    )
    # 200 with a workbook, or a 303 back to the screen carrying a stated reason
    # (an empty model, a cooldown, an unpriced holding). Both are the route
    # working; only a 403 would mean the permission did not land.
    assert response.status_code in (200, 303), response.status_code
    if response.status_code == 200:
        assert response.content[:2] == b"PK", "an xlsx is a zip"


@needs_db
def test_an_advisor_can_download_the_all_models_workbook(advisor):
    with signed_in(advisor.email, tenant_slug=advisor.slug_) as client:
        response = _post(client, "/models/export-all.xlsx")
    assert response.status_code != 403
    assert response.status_code in (200, 303), response.status_code


@needs_db
@pytest.mark.parametrize(
    "method, path, why",
    [
        ("GET", "/portfolios/new", "opening the builder"),
        ("POST", "/portfolios/new", "creating a model"),
        ("POST", "/api/portfolios", "creating a model over the API"),
        ("PUT", "/api/portfolios/{id}", "editing holdings or weights"),
        ("DELETE", "/api/portfolios/{id}", "deleting a model"),
        ("POST", "/models/{id}/archive", "archiving a model"),
        ("POST", "/models/{id}/status", "changing a model's lifecycle"),
        ("POST", "/api/portfolios/{id}/snapshots", "pinning an analysis"),
        ("GET", "/admin/enrichment", "the master enrichment screen"),
        ("POST", "/admin/enrichment/import", "importing the master workbook"),
        ("GET", "/admin/users", "user management"),
        ("POST", "/admin/users/role", "changing somebody's role"),
        ("GET", "/admin/keys", "API key management"),
        ("POST", "/admin/keys", "minting an API key"),
        ("GET", "/admin/audit", "the audit log"),
    ],
)
def test_an_advisor_is_refused_everything_that_changes_a_model(
    advisor, method, path, why
):
    """The negative space, and it is the larger half of the requirement.

    A permission that let an advisor download *and* quietly kept some write
    would be worse than the bundling it replaced, because it would look
    least-privilege.
    """
    target = path.replace("{id}", advisor.model)
    with signed_in(advisor.email, tenant_slug=advisor.slug_) as client:
        client.headers["x-csrf-token"] = csrf(client)
        response = client.request(method, target, follow_redirects=False)
    assert response.status_code == 403, (
        f"an advisor reached {why} ({method} {target}) with {response.status_code}"
    )


@needs_db
def test_an_advisor_can_still_read_the_screens_they_need(advisor):
    """Least privilege has to leave the job possible.

    **This list shrank, and that is the change rather than a regression.**
    It used to include `/holdings`, `/analytics`, `/risk` and `/reports` --
    the portfolio manager's workspace sections -- because an advisor could
    reach them. The advisor product says they are not for an advisor, and the
    permission split made that true of the server rather than of the
    navigation. What is left is the job: find a model, read it, open a fund,
    send the client a workbook.
    """
    with signed_in(advisor.email, tenant_slug=advisor.slug_) as client:
        for path in (
            "/models",
            f"/models/{advisor.model}",
        ):
            assert client.get(path, follow_redirects=False).status_code == 200, path


@needs_db
def test_the_model_workspace_is_closed_to_an_advisor(advisor):
    """The counterpart, through real requests rather than through the table.

    Every section of the portfolio manager's workspace, including Holdings --
    which is the builder, and the one a viewer could previously READ even
    though every save on it was already refused.
    """
    sections = (
        "holdings", "stats", "analytics", "benchmarks", "risk", "options",
        "alignment", "scenarios", "projection", "strategies", "monitoring",
        "transition", "reports", "activity",
    )
    with signed_in(advisor.email, tenant_slug=advisor.slug_) as client:
        for section in sections:
            response = client.get(
                f"/models/{advisor.model}/{section}", follow_redirects=False
            )
            assert response.status_code == 403, f"{section}: {response.status_code}"


@needs_db
def test_an_advisor_cannot_export_another_workspaces_model(advisor):
    """Cross-tenant, and it must fail the same way a nonexistent id does —
    knowing an id is not access, and that does not change because the caller
    now holds an export permission."""
    from ramos.db.engine import session, tenant_scope
    from ramos.db import portfolios as portfolio_store
    from ramos.portfolio.types import ConstructionMode, Holding, PortfolioDraft, Side

    other_slug = unique_tenant("Elsewhere")
    other_owner = f"owner-{other_slug}@ramos.test"
    other_user, other_tenant = ensure_account(
        other_owner, role=Role.OWNER, tenant_slug=other_slug, tenant_name="Elsewhere"
    )
    with tenant_scope(other_tenant), session() as conn:
        foreign = str(
            portfolio_store.create_portfolio(
                conn,
                other_user,
                PortfolioDraft(
                    name="Not yours",
                    construction_mode=ConstructionMode.WEIGHT_MODEL,
                    holdings=(Holding(ticker="SPY", target_weight=1.0, side=Side.LONG),),
                ),
            )
        )

    with signed_in(advisor.email, tenant_slug=advisor.slug_) as client:
        response = _post(client, f"/models/{foreign}/export.xlsx")
    assert response.status_code in (403, 404), response.status_code
    assert "Not yours" not in response.text


# ================================================ the claim under the permission
#
# The reason `WORKBOOK_EXPORT` is safe to give a viewer is that the export
# writes only shared market data and audit rows. That is a claim about the
# code, so it gets a test rather than a comment.


@needs_db
def test_the_export_changes_no_portfolio_version_or_position(advisor):
    """Counted across a real export, on the tables a workspace owns.

    If a future change made the export touch one of these, the permission would
    silently have become a write permission under a read-sounding name. This is
    the test that would catch it.
    """
    from ramos.db.engine import session, tenant_scope

    owned = ("portfolio", "portfolio_version", "position", "client", "report")

    def snapshot() -> dict[str, int]:
        with tenant_scope(advisor.tenant), session() as conn:
            return {
                table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
                for table in owned
            }

    before = snapshot()
    with signed_in(advisor.email, tenant_slug=advisor.slug_) as client:
        _post(client, f"/models/{advisor.model}/export.xlsx")
    after = snapshot()

    assert before == after, (
        f"the export changed workspace-owned rows: {before} -> {after}"
    )


def test_the_permission_is_named_for_what_it_does():
    """`workbook.export` matches `ActivityKind.WORKBOOK_EXPORTED`, the word this
    codebase already uses for the thing that comes out. Names are how a role
    matrix stays legible to whoever reads it next."""
    from ramos.deliverables.types import ActivityKind

    assert Permission.WORKBOOK_EXPORT.value == "workbook.export"
    assert ActivityKind.WORKBOOK_EXPORTED.value == "workbook_exported"
