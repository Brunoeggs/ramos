"""API keys must not outlive the membership that authorised them.

**THE DEFECT THIS MODULE EXISTS FOR, and it was live.**

Migration 014 replaced `api_key`'s permissive row policy with a strict one --
`tenant_id = ramos_tenant()`, with a matching `WITH CHECK`. On a connection with
no tenant in scope the table is therefore empty and every write matches nothing.

Both administrative paths that revoke keys -- `_remove_one` and `_remove_many`
in `api/admin.py` -- run on `unscoped_session()`, because everything else they
touch is a platform table that RLS does not govern. So after 014 they silently
stopped revoking anything:

    UPDATE api_key SET revoked_at = now() WHERE ... -> rowcount 0

It does not raise. `rowcount` comes back 0, the handler records
`keys_revoked: 0`, and the audit row says the person had no keys. Removing a
member left their API keys **live and usable**, and a key's authority is its
scopes intersected with its owner's role -- so the credential outlived the role
that authorised it, which is exactly what the revocation exists to prevent.

The fix is `db.platform._api_key_scope`, which sets the connection's tenant for
the duration of the statement and restores whatever was there before. It is in
the STORE rather than at the call sites so a future caller cannot reintroduce
the bug by opening the wrong kind of session.

**This module does not test that migration 014 is correct.** It is, it is
deployed, and it is not rewritten here. What is tested is that the application
works correctly underneath it.
"""

from __future__ import annotations

import uuid

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")

from authenticated import (
    ensure_account,
    needs_db,
    post,
    signed_in,
    unique_tenant,
)

from ramos.db import platform as pstore
from ramos.db.engine import session, unscoped_session
from ramos.platform.types import MembershipStatus, Role, Scope

pytestmark = needs_db

REMOVE = "/admin/users/remove"


# ================================================================== helpers


@pytest.fixture
def workspace():
    slug = unique_tenant("keyrev")
    ensure_account(
        f"seed-{uuid.uuid4().hex[:8]}@keyrev.test", role=Role.OWNER, tenant_slug=slug
    )
    return slug


def _tenant_id(slug: str) -> str:
    with unscoped_session() as conn:
        tenant = pstore.tenant_by_slug(conn, slug)
        assert tenant is not None, slug
        return tenant.id


def _member(slug: str, role: Role = Role.MEMBER) -> tuple[str, str]:
    email = f"m-{uuid.uuid4().hex[:8]}@keyrev.test"
    user_id, _ = ensure_account(email, role=role, tenant_slug=slug)
    return email, user_id


def _make_key(tenant: str, user_id: str) -> str:
    """One live API key, created the way the application creates one.

    SCOPED, because migration 014 refuses an unscoped insert -- which is the
    whole subject of this module. A fixture that inserted unscoped would fail to
    create the key at all and the test would pass for the wrong reason.
    """
    with session(tenant_id=tenant) as conn:
        return pstore.create_api_key(
            conn,
            tenant_id=tenant,
            user_id=user_id,
            name="audit key",
            key_prefix=uuid.uuid4().hex[:8],
            key_hash=f"kh-{uuid.uuid4().hex}",
            scopes=[Scope.PORTFOLIOS_READ],
        )


def _live_keys(tenant: str, user_id: str) -> int:
    with session(tenant_id=tenant) as conn:
        return conn.execute(
            "SELECT count(*) FROM api_key WHERE tenant_id = %s AND user_id = %s"
            " AND revoked_at IS NULL",
            (tenant, user_id),
        ).fetchone()[0]


def _key_rows(tenant: str, user_id: str) -> int:
    with session(tenant_id=tenant) as conn:
        return conn.execute(
            "SELECT count(*) FROM api_key WHERE tenant_id = %s AND user_id = %s",
            (tenant, user_id),
        ).fetchone()[0]


# ============================================== the defect, and that it is fixed


def test_an_unscoped_update_of_api_key_still_matches_nothing():
    """THE ROOT CAUSE, pinned so the fix cannot be mistaken for something else.

    This is migration 014 behaving exactly as designed. The bug was never that
    the policy is strict; it was that the application wrote through a connection
    the policy correctly refuses, and read `rowcount 0` as "no keys".
    """
    with unscoped_session() as conn:
        affected = conn.execute(
            "UPDATE api_key SET revoked_at = now() WHERE revoked_at IS NULL"
        ).rowcount
        visible = conn.execute("SELECT count(*) FROM api_key").fetchone()[0]
    assert affected == 0, "an unscoped write reached api_key; 014 is not in force"
    assert visible == 0, "an unscoped read saw api_key rows; 014 is not in force"


def test_the_store_revokes_through_an_unscoped_connection(workspace):
    """THE FIX. The caller may hand in an unscoped connection -- both admin paths
    do -- and the revocation must still happen."""
    tenant = _tenant_id(workspace)
    _email, user_id = _member(workspace)
    _make_key(tenant, user_id)
    assert _live_keys(tenant, user_id) == 1

    with unscoped_session() as conn:
        revoked = pstore.revoke_user_api_keys(
            conn, user_id=user_id, tenant_id=tenant
        )
    assert revoked == 1, "the unscoped revocation matched nothing -- the defect"
    assert _live_keys(tenant, user_id) == 0


def test_the_set_based_revocation_works_unscoped_too(workspace):
    """`_remove_many`'s path, which the bulk removal uses."""
    tenant = _tenant_id(workspace)
    ids = []
    for _ in range(3):
        _email, user_id = _member(workspace)
        _make_key(tenant, user_id)
        ids.append(user_id)

    with unscoped_session() as conn:
        revoked = pstore.revoke_api_keys_for_users_in_tenant(
            conn, tenant_id=tenant, user_ids=ids
        )
    assert revoked == 3
    for user_id in ids:
        assert _live_keys(tenant, user_id) == 0


def test_the_connection_scope_is_restored_afterwards(workspace):
    """The helper must not leave the caller's connection scoped to somebody.

    A connection that silently stayed scoped would make every subsequent
    statement on it act as that workspace -- which on an `unscoped_session` used
    for administration is precisely the kind of quiet cross-tenant read this
    codebase spends so much effort preventing.
    """
    tenant = _tenant_id(workspace)
    _email, user_id = _member(workspace)
    _make_key(tenant, user_id)

    with unscoped_session() as conn:
        before = pstore.current_scope(conn)
        pstore.revoke_user_api_keys(conn, user_id=user_id, tenant_id=tenant)
        after = pstore.current_scope(conn)
    assert before == after, f"the connection scope leaked: {before!r} -> {after!r}"


# ============================================ removal revokes, end to end


def test_removing_a_member_revokes_their_api_keys(workspace):
    """THE PRODUCT BEHAVIOUR, through the real route."""
    tenant = _tenant_id(workspace)
    _email, target = _member(workspace)
    _make_key(tenant, target)
    assert _live_keys(tenant, target) == 1

    with signed_in(
        f"own-{uuid.uuid4().hex[:8]}@keyrev.test", role=Role.OWNER, tenant_slug=workspace
    ) as admin:
        response = post(admin, REMOVE, {"user": target}, token_from="/admin/users")
        assert response.status_code == 303
        assert "error=" not in response.headers["location"]

    assert _live_keys(tenant, target) == 0, "the key survived the removal"
    assert _key_rows(tenant, target) == 1, "the row was DELETED, not revoked"


def test_an_unrelated_members_keys_are_untouched(workspace):
    """Revocation is scoped to the person removed, not to the workspace."""
    tenant = _tenant_id(workspace)
    _e1, target = _member(workspace)
    _e2, bystander = _member(workspace)
    _make_key(tenant, target)
    _make_key(tenant, bystander)

    with signed_in(
        f"own-{uuid.uuid4().hex[:8]}@keyrev.test", role=Role.OWNER, tenant_slug=workspace
    ) as admin:
        post(admin, REMOVE, {"user": target}, token_from="/admin/users")

    assert _live_keys(tenant, target) == 0
    assert _live_keys(tenant, bystander) == 1, "an unrelated member's key was revoked"


def test_another_tenants_keys_cannot_be_revoked(workspace):
    """TENANT BOUNDARY. The scope the fix installs is the ACTOR's workspace, so
    it cannot reach a key belonging to another one -- and the same person may
    legitimately hold keys in both."""
    here = _tenant_id(workspace)
    other_slug = unique_tenant("keyrev-other")
    ensure_account(
        f"seed-{uuid.uuid4().hex[:8]}@keyrev.test",
        role=Role.OWNER,
        tenant_slug=other_slug,
    )
    there = _tenant_id(other_slug)

    _email, target = _member(workspace)
    with unscoped_session() as conn:
        pstore.upsert_membership(
            conn,
            tenant_id=there,
            user_id=target,
            role=Role.MEMBER,
            status=MembershipStatus.ACTIVE,
        )
    _make_key(here, target)
    _make_key(there, target)

    with signed_in(
        f"own-{uuid.uuid4().hex[:8]}@keyrev.test", role=Role.OWNER, tenant_slug=workspace
    ) as admin:
        post(admin, REMOVE, {"user": target}, token_from="/admin/users")

    assert _live_keys(here, target) == 0, "the key in this workspace survived"
    assert _live_keys(there, target) == 1, (
        "removing somebody from one workspace revoked their key in another"
    )


def test_the_store_refuses_to_revoke_across_tenants(workspace):
    """The same boundary at the store, without the route in the way."""
    here = _tenant_id(workspace)
    other_slug = unique_tenant("keyrev-store")
    ensure_account(
        f"seed-{uuid.uuid4().hex[:8]}@keyrev.test",
        role=Role.OWNER,
        tenant_slug=other_slug,
    )
    there = _tenant_id(other_slug)
    _email, user_id = _member(other_slug)
    _make_key(there, user_id)

    # An actor in `workspace` asking to revoke, naming the other workspace's
    # user. The scope installed is `here`, so nothing matches.
    with unscoped_session() as conn:
        revoked = pstore.revoke_user_api_keys(conn, user_id=user_id, tenant_id=here)
    assert revoked == 0
    assert _live_keys(there, user_id) == 1, "a cross-tenant revocation succeeded"


# ==================================================================== audit


def test_the_audit_records_the_true_number_of_keys_revoked(workspace):
    """THE COUNT THAT WAS WRONG. Before the fix this said 0 for a member who had
    keys, which is worse than saying nothing: it is a record asserting the
    revocation happened."""
    tenant = _tenant_id(workspace)
    _email, target = _member(workspace)
    for _ in range(2):
        _make_key(tenant, target)
    assert _live_keys(tenant, target) == 2

    with signed_in(
        f"own-{uuid.uuid4().hex[:8]}@keyrev.test", role=Role.OWNER, tenant_slug=workspace
    ) as admin:
        post(admin, REMOVE, {"user": target}, token_from="/admin/users")

    with unscoped_session() as conn:
        rows = pstore.read_audit(conn, tenant, limit=50)
    removals = [
        r for r in rows if r["action"] == "user.remove" and r["result"] == "allowed"
    ]
    assert removals, "the removal was not audited"
    detail = removals[0].get("detail") or {}
    assert detail.get("keys_revoked") == 2, (
        f"the audit reports {detail.get('keys_revoked')!r} keys revoked, but two "
        "were live -- the count is the thing that made this defect invisible"
    )


def test_the_audit_count_is_zero_only_when_there_were_no_keys(workspace):
    """The other half: a genuine zero must still be reportable as zero."""
    tenant = _tenant_id(workspace)
    _email, target = _member(workspace)
    assert _live_keys(tenant, target) == 0

    with signed_in(
        f"own-{uuid.uuid4().hex[:8]}@keyrev.test", role=Role.OWNER, tenant_slug=workspace
    ) as admin:
        post(admin, REMOVE, {"user": target}, token_from="/admin/users")

    with unscoped_session() as conn:
        rows = pstore.read_audit(conn, tenant, limit=50)
    removals = [
        r for r in rows if r["action"] == "user.remove" and r["result"] == "allowed"
    ]
    assert (removals[0].get("detail") or {}).get("keys_revoked") == 0


# ============================================================ no new migration


def test_the_fix_needs_no_schema_change():
    """It is an application fix. Migration 014 is deployed and is NOT rewritten.

    Asserted by reading the migration directory: nothing after 014 touches
    `api_key`, and 014 itself still carries the strict policy it shipped with.
    """
    from pathlib import Path

    migrations = Path(__file__).resolve().parents[1] / "src" / "ramos" / "db" / "migrations"
    # STRICTLY AFTER 014, by migration NUMBER. `p.name > "014"` also matches
    # `014_api_key_tenant_isolation.sql` itself, which is the one file that is
    # supposed to mention api_key -- so the first version of this test failed on
    # the migration it was written to protect.
    after_014 = [
        p for p in sorted(migrations.glob("*.sql")) if int(p.name[:3]) > 14
    ]
    for path in after_014:
        body = path.read_text(encoding="utf-8").upper()
        assert "API_KEY" not in body, (
            f"{path.name} touches api_key; the revocation fix was supposed to be "
            "application-only"
        )

    fourteen = (migrations / "014_api_key_tenant_isolation.sql").read_text(
        encoding="utf-8"
    )
    assert "tenant_id = ramos_tenant()" in fourteen, (
        "migration 014 was modified; it is already deployed and must not be"
    )
