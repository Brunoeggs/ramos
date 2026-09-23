"""Tenant isolation and roles.

Two workspaces, built for real, with a real portfolio each. Every test here asks
the same question in a different place: can a member of one see or change anything
belonging to the other?

The answer has to be no in two independent ways, and both are checked. The
application refuses — `platform.policy` denies the action — and the database
refuses — the row-level policy returns no rows. Either alone would be a defensible
design; the reason for both is that they fail differently. A missed permission
check is caught by the database; a missed tenant predicate is caught by the policy;
and the tests below deliberately exercise each layer with the other one's normal
protection stripped away where that is possible.
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")

from ramos.db import platform as pstore  # noqa: E402
from ramos.db import portfolios as portfolio_store  # noqa: E402
from ramos.db.engine import session, tenant_scope, unscoped_session  # noqa: E402
from ramos.platform.policy import (  # noqa: E402
    DenialCode,
    can_change_membership,
    can_grant_role,
    decide,
)
from ramos.platform.types import (  # noqa: E402
    MembershipStatus,
    Permission,
    Role,
    Tenant,
    User,
    permissions_for,
    principal_for_session,
)
from ramos.portfolio.types import ConstructionMode, Holding, PortfolioDraft, Side  # noqa: E402
from tests.authenticated import (  # noqa: E402
    csrf,
    ensure_account,
    needs_db,
    signed_in,
    unique_tenant,
)

pytestmark = needs_db


def _draft(name: str) -> PortfolioDraft:
    return PortfolioDraft(
        name=name,
        construction_mode=ConstructionMode.WEIGHT_MODEL,
        holdings=(
            Holding(ticker="SPY", target_weight=0.6, side=Side.LONG),
            Holding(ticker="QQQ", target_weight=0.4, side=Side.LONG),
        ),
    )


class Workspace:
    """One tenant, one owner, one portfolio — everything a test needs to be isolated."""

    def __init__(self, label: str) -> None:
        self.slug = unique_tenant(label)
        self.email = f"{self.slug}@ramos.test"
        self.user_id, self.tenant_id = ensure_account(
            self.email, role=Role.OWNER, tenant_slug=self.slug, tenant_name=label
        )
        with tenant_scope(self.tenant_id), session() as conn:
            self.portfolio_id = str(
                portfolio_store.create_portfolio(conn, self.user_id, _draft(f"{label} book"))
            )
            record = portfolio_store.get_portfolio(conn, self.portfolio_id)
            self.version_id = str(record["version_id"])


@pytest.fixture(scope="module")
def alpha() -> Workspace:
    return Workspace("Alpha")


@pytest.fixture(scope="module")
def beta() -> Workspace:
    return Workspace("Beta")


# =========================================================== the two workspaces


def test_two_workspaces_each_see_only_their_own_portfolio(alpha, beta):
    with signed_in(alpha.email, tenant_slug=alpha.slug) as client:
        ids = {p["id"] for p in client.get("/api/portfolios").json()}
    assert alpha.portfolio_id in ids
    assert beta.portfolio_id not in ids

    with signed_in(beta.email, tenant_slug=beta.slug) as client:
        ids = {p["id"] for p in client.get("/api/portfolios").json()}
    assert beta.portfolio_id in ids
    assert alpha.portfolio_id not in ids


@pytest.mark.parametrize(
    "path",
    [
        "/api/portfolios/{id}",
        "/api/portfolios/{id}/analytics",
        "/api/portfolios/{id}/risk",
        "/api/portfolios/{id}/drift",
        "/api/portfolios/{id}/versions",
        "/api/portfolios/{id}/options",
        "/portfolios/{id}",
        # Phase 9: the workspace routes take the same id and must refuse it the
        # same way. `/models/{id}` is the Overview and the rest delegate, so a gap
        # here would be a gap on eleven screens at once.
        "/models/{id}",
        "/models/{id}/holdings",
        "/models/{id}/analytics",
        "/models/{id}/risk",
        "/models/{id}/alignment",
        "/models/{id}/scenarios",
        "/models/{id}/options",
        "/models/{id}/benchmarks",
        "/models/{id}/projection",
        "/models/{id}/strategies",
        "/models/{id}/transition",
        "/models/{id}/monitoring",
        "/models/{id}/reports",
        "/models/{id}/activity",
        "/api/v1/portfolios/{id}",
        "/api/v1/portfolios/{id}/analytics",
        "/api/v1/portfolios/{id}/risk",
    ],
)
def test_a_foreign_portfolio_id_is_not_readable(alpha, beta, path):
    """§19: knowing the id is not access, on every route that takes one."""
    with signed_in(beta.email, tenant_slug=beta.slug) as client:
        response = client.get(
            path.format(id=alpha.portfolio_id), follow_redirects=False
        )
    # 401 belongs in this list for the `/api/v1` rows only, and it is a stronger
    # answer than the other two rather than a weaker one: that surface now
    # requires its own bearer key, so a session cookie is turned away *before*
    # any object is looked up. The property under test is unchanged — knowing the
    # id is not access — and the assertion below is the half that actually says
    # so, because it holds whichever refusal was returned.
    assert response.status_code in (401, 403, 404), (
        f"{path} answered {response.status_code} for another workspace's portfolio"
    )
    assert "Alpha book" not in response.text


def test_a_foreign_portfolio_cannot_be_written(alpha, beta):
    with signed_in(beta.email, tenant_slug=beta.slug) as client:
        deleted = client.delete(
            f"/api/portfolios/{alpha.portfolio_id}", follow_redirects=False
        )
        archived = client.post(
            f"/api/portfolios/{alpha.portfolio_id}/archive",
            follow_redirects=False,
        )
    assert deleted.status_code in (403, 404)
    assert archived.status_code in (403, 404)

    # And it is still there afterwards.
    with tenant_scope(alpha.tenant_id), session() as conn:
        assert portfolio_store.get_portfolio(conn, alpha.portfolio_id) is not None


def test_a_child_object_cannot_be_reached_without_its_parent(alpha, beta):
    """§87: a version id requested directly, never having asked for the portfolio.

    The database answers this one — `portfolio_version` has no tenant column of its
    own and its policy walks the ownership path to `portfolio`. This is the test
    that would fail if child tables had been left to inherit protection by
    assumption.
    """
    with tenant_scope(beta.tenant_id), session() as conn:
        found = conn.execute(
            "SELECT count(*) FROM portfolio_version WHERE id = %s", (alpha.version_id,)
        ).fetchone()[0]
        positions = conn.execute(
            "SELECT count(*) FROM position WHERE portfolio_version_id = %s",
            (alpha.version_id,),
        ).fetchone()[0]
    assert found == 0, "another workspace's portfolio version was visible"
    assert positions == 0, "another workspace's positions were visible"

    # And the same ids are visible to their own workspace, so the test is not
    # passing because the rows do not exist.
    with tenant_scope(alpha.tenant_id), session() as conn:
        assert (
            conn.execute(
                "SELECT count(*) FROM portfolio_version WHERE id = %s",
                (alpha.version_id,),
            ).fetchone()[0]
            == 1
        )


def test_the_database_refuses_a_cross_tenant_write_even_without_a_predicate(alpha, beta):
    """The belt, with the braces removed.

    A bare `UPDATE ... WHERE id = ...` with no tenant filter — the exact shape of
    the hundred and fifty statements Phase 8 did not rewrite. It changes nothing,
    because the policy is on the table rather than in the query.
    """
    with tenant_scope(beta.tenant_id), session() as conn:
        changed = conn.execute(
            "UPDATE portfolio SET name = 'stolen' WHERE id = %s", (alpha.portfolio_id,)
        ).rowcount
        removed = conn.execute(
            "DELETE FROM portfolio WHERE id = %s", (alpha.portfolio_id,)
        ).rowcount
    assert changed == 0 and removed == 0

    with tenant_scope(alpha.tenant_id), session() as conn:
        assert portfolio_store.get_portfolio(conn, alpha.portfolio_id)["name"] == "Alpha book"


def test_a_row_cannot_be_inserted_into_another_workspace(alpha, beta):
    """The write policy, not only the read one."""
    import psycopg

    with tenant_scope(beta.tenant_id), session() as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(
                "INSERT INTO portfolio (user_id, tenant_id, name, construction_mode) "
                "VALUES (%s, %s, 'planted', 'weight_model')",
                (beta.user_id, alpha.tenant_id),
            )


def test_with_no_tenant_in_scope_nothing_is_visible(alpha, beta):
    """Fail closed. An unscoped connection is blind, not omniscient."""
    with unscoped_session() as conn:
        for table in (
            "portfolio",
            "portfolio_version",
            "position",
            "report",
            "analysis_run",
            "activity_event",
            "risk_profile",
            "alert_rule",
        ):
            count = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            assert count == 0, f"{table} was visible with no tenant scope"


def test_current_version_resolution_is_scoped(alpha, beta):
    """§87: `is_current` must be resolved inside the caller's workspace."""
    with tenant_scope(beta.tenant_id), session() as conn:
        assert portfolio_store.get_portfolio(conn, alpha.portfolio_id) is None
    with tenant_scope(alpha.tenant_id), session() as conn:
        record = portfolio_store.get_portfolio(conn, alpha.portfolio_id)
        assert record is not None and record["version_no"] == 1


# ============================================ deliverables, alerts and activity


def test_a_foreign_snapshot_and_report_are_both_unreachable(alpha, beta):
    """The whole chain: a report points at a snapshot, and neither may cross."""
    with signed_in(alpha.email, tenant_slug=alpha.slug) as client:
        snapshot = client.post(
            f"/api/portfolios/{alpha.portfolio_id}/snapshots?scope=portfolio_analysis"
        ).json()
        snapshot_id = snapshot.get("snapshot_id")
        assert snapshot_id, snapshot
        report = client.post(
            f"/api/reports?snapshot={snapshot_id}&kind=portfolio_analysis"
        ).json()
        report_id = report.get("report_id")
        assert report_id, report

    with signed_in(beta.email, tenant_slug=beta.slug) as client:
        for path in (
            f"/api/snapshots/{snapshot_id}",
            f"/api/snapshots/{snapshot_id}/metrics",
            f"/api/reports/{report_id}",
            f"/reports/{report_id}",
            f"/reports/{report_id}/print",
            f"/api/v1/reports/{report_id}",
        ):
            response = client.get(path, follow_redirects=False)
            # 401 for the `/api/v1` row: see the note in
            # `test_a_foreign_portfolio_id_is_not_readable`.
            assert response.status_code in (401, 403, 404), (
                f"{path} -> {response.status_code}"
            )


def test_activity_and_alerts_do_not_cross(alpha, beta):
    with signed_in(alpha.email, tenant_slug=alpha.slug) as client:
        client.post(
            f"/api/portfolios/{alpha.portfolio_id}/snapshots?scope=portfolio_analysis"
        )
    with signed_in(beta.email, tenant_slug=beta.slug) as client:
        activity = client.get("/api/activity").json()
        alerts = client.get("/api/alerts").json()
    assert not [a for a in activity if a.get("portfolio_id") == alpha.portfolio_id]
    assert not [a for a in alerts if a.get("portfolio_id") == alpha.portfolio_id]


def test_questionnaire_responses_do_not_cross(alpha, beta):
    """`risk_profile` had no owner column at all before Phase 8."""
    with signed_in(alpha.email, tenant_slug=alpha.slug) as client:
        questions = client.get("/api/questionnaire").json()["questions"]
        answers = {q["id"]: q["options"][0]["id"] for q in questions}
        saved = client.post("/api/investor/questionnaire", json=answers).json()
        response_id = saved.get("response_id")
        assert response_id, saved

    with signed_in(beta.email, tenant_slug=beta.slug) as client:
        response = client.get(f"/api/investor/tolerance?response={response_id}")
        assert response.status_code in (403, 404), response.status_code


# ======================================================================= roles


@pytest.mark.parametrize(
    "role,allowed",
    [
        (Role.VIEWER, False),
        (Role.MEMBER, True),
        (Role.ADMIN, True),
        (Role.OWNER, True),
    ],
)
def test_only_a_member_and_above_may_write_a_portfolio(role, allowed):
    slug = unique_tenant("roles")
    email = f"role-{role.value}-{slug}@ramos.test"
    ensure_account(email, role=role, tenant_slug=slug)
    with signed_in(email, tenant_slug=slug) as client:
        response = client.get("/portfolios/new", follow_redirects=False)
    assert (response.status_code == 200) is allowed, (
        f"{role.value} got {response.status_code} from a write screen"
    )


def test_a_viewer_can_read_and_cannot_change(alpha):
    email = f"viewer-{alpha.slug}@ramos.test"
    ensure_account(email, role=Role.VIEWER, tenant_slug=alpha.slug)
    with signed_in(email, tenant_slug=alpha.slug) as client:
        assert client.get("/portfolios").status_code == 200
        assert client.get(f"/api/portfolios/{alpha.portfolio_id}").status_code == 200
        # The advisor's own model surface, which is what a viewer is for.
        assert client.get("/models").status_code == 200

        # `/analytics` was asserted 200 here and is now 403. A viewer is an
        # ADVISOR, and the portfolio manager's analytical screens are not
        # theirs -- `ANALYTICS_READ` moved to `_MEMBER`. The distinction this
        # test exists for is unchanged and is asserted below: a viewer reads
        # what they are entitled to and writes nothing.
        for path in (
            "/portfolios/new", "/import", "/strategies", "/analytics", "/risk"
        ):
            assert client.get(path, follow_redirects=False).status_code == 403, path
        assert (
            client.post(
                f"/api/portfolios/{alpha.portfolio_id}/snapshots",
                follow_redirects=False,
            ).status_code
            == 403
        )
        assert (
            client.delete(
                f"/api/portfolios/{alpha.portfolio_id}", follow_redirects=False
            ).status_code
            == 403
        )


def test_only_an_admin_reaches_the_management_screens(alpha):
    for role, allowed in ((Role.VIEWER, False), (Role.MEMBER, False), (Role.ADMIN, True)):
        email = f"manage-{role.value}-{alpha.slug}@ramos.test"
        ensure_account(email, role=role, tenant_slug=alpha.slug)
        with signed_in(email, tenant_slug=alpha.slug) as client:
            for path in ("/admin/users", "/admin/keys", "/admin/audit"):
                response = client.get(path, follow_redirects=False)
                assert (response.status_code == 200) is allowed, (
                    f"{role.value} got {response.status_code} from {path}"
                )


def test_the_role_map_grants_nothing_a_viewer_should_not_have():
    """A viewer's permissions contain nothing that changes state."""
    writing = {
        p
        for p in Permission
        if any(
            word in p.value
            for word in ("write", "create", "generate", "manage", "onboard", "run")
        )
    }
    assert not (permissions_for(Role.VIEWER) & writing)


def test_roles_are_strictly_nested():
    """Each role contains the one below it, so a promotion never removes anything."""
    order = [Role.VIEWER, Role.MEMBER, Role.ADMIN, Role.OWNER]
    for lower, higher in zip(order, order[1:]):
        assert permissions_for(lower) < permissions_for(higher), (
            f"{higher.value} does not contain {lower.value}"
        )


# ============================================================== role escalation


def _principal(role: Role, *, user_id: str = "u1", tenant_id: str = "t1"):
    return principal_for_session(
        User(id=user_id, email=f"{role.value}@x.test", is_enabled=True),
        Tenant(id=tenant_id, slug="t", name="T"),
        role,
    )


def test_an_admin_may_not_create_an_owner():
    admin = _principal(Role.ADMIN)
    assert can_grant_role(admin, Role.MEMBER).allowed
    assert can_grant_role(admin, Role.ADMIN).allowed
    verdict = can_grant_role(admin, Role.OWNER)
    assert not verdict.allowed
    assert verdict.code is DenialCode.ROLE_ESCALATION


def test_a_member_may_not_grant_any_role():
    assert not can_grant_role(_principal(Role.MEMBER), Role.VIEWER).allowed


def test_nobody_may_change_their_own_role():
    owner = _principal(Role.OWNER, user_id="self")
    verdict = can_change_membership(
        owner, "self", Role.OWNER, current_role=Role.OWNER, owners_remaining=5
    )
    assert not verdict.allowed
    assert verdict.code is DenialCode.SELF_DEMOTION


def test_the_last_owner_may_not_be_demoted():
    owner = _principal(Role.OWNER, user_id="me")
    verdict = can_change_membership(
        owner, "other", Role.MEMBER, current_role=Role.OWNER, owners_remaining=0
    )
    assert not verdict.allowed
    assert verdict.code is DenialCode.LAST_OWNER


def test_an_object_in_another_tenant_is_refused_by_the_policy():
    """The application layer's own check, independent of the database's."""
    verdict = decide(
        _principal(Role.OWNER, tenant_id="mine"),
        Permission.PORTFOLIO_READ,
        tenant_id="theirs",
    )
    assert not verdict.allowed
    assert verdict.code is DenialCode.WRONG_TENANT
    assert verdict.public == "Not found.", "a denial named the owning workspace"


def test_a_denial_tells_the_log_more_than_it_tells_the_caller():
    verdict = decide(
        _principal(Role.VIEWER), Permission.PORTFOLIO_WRITE
    )
    assert not verdict.allowed
    assert "viewer" in verdict.reason
    assert "viewer" not in verdict.public.lower()


# ============================================================== live membership


def test_a_suspended_membership_stops_working_immediately(alpha):
    """Authorization reads the membership now, not a copy taken at sign-in (§87)."""
    email = f"suspend-{alpha.slug}@ramos.test"
    ensure_account(email, role=Role.MEMBER, tenant_slug=alpha.slug)
    with signed_in(email, tenant_slug=alpha.slug) as client:
        assert client.get("/portfolios").status_code == 200

        with unscoped_session() as conn:
            user = pstore.user_by_email(conn, email)
            pstore.upsert_membership(
                conn,
                tenant_id=alpha.tenant_id,
                user_id=user.id,
                role=Role.MEMBER,
                status=MembershipStatus.SUSPENDED,
            )
        assert client.get("/portfolios", follow_redirects=False).status_code == 303


def test_a_role_change_binds_on_the_next_request(alpha):
    """A demotion must not wait for the session to lapse."""
    email = f"demote-{alpha.slug}@ramos.test"
    ensure_account(email, role=Role.MEMBER, tenant_slug=alpha.slug)
    with signed_in(email, tenant_slug=alpha.slug) as client:
        assert client.get("/portfolios/new", follow_redirects=False).status_code == 200

        with unscoped_session() as conn:
            user = pstore.user_by_email(conn, email)
            pstore.upsert_membership(
                conn,
                tenant_id=alpha.tenant_id,
                user_id=user.id,
                role=Role.VIEWER,
                status=MembershipStatus.ACTIVE,
            )
        assert client.get("/portfolios/new", follow_redirects=False).status_code == 403


def test_a_promotion_also_binds_on_the_next_request(alpha):
    email = f"promote-{alpha.slug}@ramos.test"
    ensure_account(email, role=Role.VIEWER, tenant_slug=alpha.slug)
    with signed_in(email, tenant_slug=alpha.slug) as client:
        assert client.get("/portfolios/new", follow_redirects=False).status_code == 403
        with unscoped_session() as conn:
            user = pstore.user_by_email(conn, email)
            pstore.upsert_membership(
                conn,
                tenant_id=alpha.tenant_id,
                user_id=user.id,
                role=Role.MEMBER,
                status=MembershipStatus.ACTIVE,
            )
        assert client.get("/portfolios/new", follow_redirects=False).status_code == 200


# ==================================================================== the audit


def test_a_denied_action_is_recorded(alpha):
    email = f"audited-{alpha.slug}@ramos.test"
    ensure_account(email, role=Role.VIEWER, tenant_slug=alpha.slug)
    with signed_in(email, tenant_slug=alpha.slug) as client:
        client.get("/admin/users", follow_redirects=False)

    with unscoped_session() as conn:
        rows = pstore.read_audit(conn, alpha.tenant_id, limit=50, action="security.denied")
    assert any(r["email"] == email for r in rows), "the refusal was not audited"


def test_the_audit_log_cannot_be_rewritten(alpha):
    """Append-only, enforced by the database rather than by convention (§25)."""
    import psycopg

    with unscoped_session() as conn:
        pstore.record_audit(
            conn,
            action="test.immutability",
            result="allowed",
            tenant_id=alpha.tenant_id,
            user_id=alpha.user_id,
        )
    for statement in (
        "UPDATE audit_event SET action = 'rewritten' WHERE action = 'test.immutability'",
        "DELETE FROM audit_event WHERE action = 'test.immutability'",
        "TRUNCATE audit_event",
    ):
        with unscoped_session() as conn:
            with pytest.raises(psycopg.errors.RestrictViolation):
                conn.execute(statement)


def test_no_secret_reaches_the_audit_log(alpha):
    """Belt and braces over "do not pass secrets": the writer redacts them."""
    with unscoped_session() as conn:
        pstore.record_audit(
            conn,
            action="test.redaction",
            result="allowed",
            tenant_id=alpha.tenant_id,
            detail={
                "password": "hunter2",
                "api_key_secret": "ramos_sk_leak",
                "nested": {"session_token": "abc"},
                "harmless": "kept",
            },
        )
        rows = pstore.read_audit(conn, alpha.tenant_id, limit=5, action="test.redaction")
    detail = rows[0]["detail"]
    assert detail["password"] == "[redacted]"
    assert detail["api_key_secret"] == "[redacted]"
    assert detail["nested"]["session_token"] == "[redacted]"
    assert detail["harmless"] == "kept"
