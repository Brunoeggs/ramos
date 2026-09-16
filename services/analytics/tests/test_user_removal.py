"""Removing somebody from a workspace, and the six ways that could go wrong.

**Removal takes away a MEMBERSHIP, not an identity**, and the whole feature is
shaped by one fact about the schema that is invisible from the screen: `app_user`
is the parent of three `ON DELETE CASCADE` foreign keys that have nothing to do
with access control --

    activity_event.user_id     ON DELETE CASCADE
    transition_plan.user_id    ON DELETE CASCADE
    goal_plan.user_id          ON DELETE CASCADE

-- so `DELETE FROM app_user` to tidy a member list would take a workspace's
activity history and two kinds of deliverable with it, silently. `portfolio`
does not reference a user at all, so nothing is even gained in the case people
expect. `audit_event.user_id` deliberately carries NO foreign key, which is what
lets the trail outlive the membership: the row recording a removal still names
the person after they are gone.

THE THINGS THIS MODULE EXISTS TO STOP are not somebody deleting the permission
check. They are the small, defensible-sounding edits:

* letting the checkbox column decide who may be removed, so a forged id works;
* letting "select all" mean every row rather than every *removable* row;
* removing part of a list when one entry is protected, because "the rest were
  fine";
* revoking sessions globally rather than in this workspace, signing somebody out
  of a workspace this administrator has no authority over;
* letting an admin remove an owner -- escalation by subtraction, arriving where
  demotion was already stopped;
* deleting `app_user` because it is one line shorter.

Needs a database and goes through the real login route -- there is no test-only
authentication bypass in this suite, by design.
"""

from __future__ import annotations

import uuid

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")

from authenticated import (
    csrf,
    ensure_account,
    needs_db,
    post,
    signed_in,
    unique_tenant,
)

from ramos.db import platform as pstore
from ramos.db.engine import session, unscoped_session
from ramos.platform.policy import can_remove_member
from ramos.platform.routes import ACCESS
from ramos.platform.types import (
    MembershipStatus,
    Role,
    Scope,
    Tenant,
    User,
    principal_for_session,
)

pytestmark = needs_db

REMOVE = "/admin/users/remove"
BULK = "/admin/users/remove-selected"


def principal(role: Role, *, user_id: str = "actor", tenant: str = "t1"):
    return principal_for_session(
        User(id=user_id, email=f"{role.value}@x.test"),
        Tenant(id=tenant, slug="t", name="T"),
        role,
    )


@pytest.fixture
def workspace():
    """A fresh workspace, so nothing here can reach a real account."""
    return unique_tenant("rm")


def _member(workspace: str, role: Role, *, prefix: str = "m") -> tuple[str, str]:
    """An account in that workspace at that role. Returns (email, user_id)."""
    email = f"{prefix}-{role.value}-{uuid.uuid4().hex[:8]}@removal.test"
    user_id, _ = ensure_account(email, role=role, tenant_slug=workspace)
    return email, user_id


def _owner(workspace: str):
    """An owner of that workspace, signed in. The actor for most of these."""
    return signed_in(
        f"owner-{uuid.uuid4().hex[:8]}@removal.test",
        role=Role.OWNER,
        tenant_slug=workspace,
    )


def _tenant_id(slug: str) -> str:
    with unscoped_session() as conn:
        tenant = pstore.tenant_by_slug(conn, slug)
        assert tenant is not None, f"workspace {slug} was not created"
        return tenant.id


def _is_member(workspace: str, user_id: str) -> bool:
    with unscoped_session() as conn:
        return pstore.membership(conn, user_id, _tenant_id(workspace)) is not None


def _user_exists(user_id: str) -> bool:
    with unscoped_session() as conn:
        return pstore.user_by_id(conn, user_id) is not None


def _member_count(workspace: str) -> int:
    with unscoped_session() as conn:
        return len(pstore.members_of(conn, _tenant_id(workspace)))


def _audit_actions(workspace: str) -> list[str]:
    with unscoped_session() as conn:
        rows = pstore.read_audit(conn, _tenant_id(workspace), limit=200)
    return [r["action"] for r in rows]


# ========================================================= the policy, no HTTP


def test_the_permission_is_required():
    """A principal without USER_MANAGE is refused at the layer that does not
    depend on routing. Anonymous callers never reach it -- the middleware
    refuses an unauthenticated request first."""
    for role in (Role.VIEWER, Role.MEMBER):
        verdict = can_remove_member(
            principal(role), "somebody", current_role=Role.VIEWER, owners_remaining=1
        )
        assert not verdict.allowed
        assert verdict.code == "missing_permission"


def test_an_admin_cannot_remove_an_owner():
    """ESCALATION BY SUBTRACTION. An admin who cannot demote an owner but can
    remove one has the same power with one fewer step, and the audit row would
    say "removed" rather than "escalated"."""
    verdict = can_remove_member(
        principal(Role.ADMIN), "the-owner", current_role=Role.OWNER, owners_remaining=5
    )
    assert not verdict.allowed
    assert verdict.code == "role_escalation"


@pytest.mark.parametrize("target", [Role.VIEWER, Role.MEMBER, Role.ADMIN])
def test_an_admin_may_remove_a_peer_and_below(target):
    """The guard must not forbid the ordinary case the feature exists for."""
    assert can_remove_member(
        principal(Role.ADMIN), "somebody", current_role=target, owners_remaining=1
    ).allowed


def test_nobody_removes_themselves():
    """Worse than self-suspension, which is at least reversible by anybody with
    the permission: removing your own membership takes away the permission that
    would let you undo it."""
    verdict = can_remove_member(
        principal(Role.OWNER, user_id="me"),
        "me",
        current_role=Role.OWNER,
        owners_remaining=3,
    )
    assert not verdict.allowed
    assert verdict.code == "self_demotion"


def test_the_last_owner_cannot_be_removed():
    """A workspace with no owner has nobody who can appoint one, and unlike a
    demotion there is not even a role left to restore."""
    verdict = can_remove_member(
        principal(Role.OWNER), "the-only-owner", current_role=Role.OWNER,
        owners_remaining=0,
    )
    assert not verdict.allowed
    assert verdict.code == "last_owner"


def test_an_owner_may_remove_another_owner_while_one_remains():
    """Mirrors `can_change_status` exactly rather than inventing a stricter rule
    for this verb. `owners_remaining` excludes the target, so it reads as the
    invariant it protects: who would be left."""
    assert can_remove_member(
        principal(Role.OWNER), "peer", current_role=Role.OWNER, owners_remaining=1
    ).allowed


# ============================================================== the registry


def test_both_routes_are_registered_with_permission_and_csrf():
    """An unclassified route is refused at runtime and fails the suite; these
    two must be classified as deliberately as every other admin POST."""
    for path in (REMOVE, BULK):
        entry = ACCESS.get(("POST", path))
        assert entry is not None, f"{path} is not in the route inventory"
        assert entry.permission is not None
        assert entry.permission.value == "user.manage", entry.permission
        assert entry.csrf is True, f"{path} does not require a CSRF token"
    assert ("GET", REMOVE) not in ACCESS, "removal must never be reachable by GET"
    assert ("GET", BULK) not in ACCESS


# ================================================ individual removal, end to end


def test_an_owner_removes_a_member(workspace):
    """The ordinary case, and the thing it must NOT do: delete the person."""
    _email, target = _member(workspace, Role.MEMBER)
    assert _is_member(workspace, target)

    with _owner(workspace) as admin:
        response = post(
            admin, REMOVE, {"user": target}, token_from="/admin/users"
        )
        assert response.status_code == 303, response.text[:300]
        assert "error=" not in response.headers["location"], response.headers["location"]

    assert not _is_member(workspace, target), "the membership survived"
    assert _user_exists(target), "THE IDENTITY WAS DELETED -- it must not be"


def test_an_admin_removes_a_viewer(workspace):
    _email, target = _member(workspace, Role.VIEWER)
    with signed_in(
        f"admin-{uuid.uuid4().hex[:8]}@removal.test",
        role=Role.ADMIN,
        tenant_slug=workspace,
    ) as admin:
        response = post(admin, REMOVE, {"user": target}, token_from="/admin/users")
        assert response.status_code == 303
        assert "error=" not in response.headers["location"]
    assert not _is_member(workspace, target)


@pytest.mark.parametrize("role", [Role.VIEWER, Role.MEMBER])
def test_a_role_without_the_permission_is_refused(workspace, role):
    """The middleware refuses before the handler is reached."""
    _email, target = _member(workspace, Role.MEMBER, prefix="victim")
    with signed_in(
        f"{role.value}-{uuid.uuid4().hex[:8]}@removal.test",
        role=role,
        tenant_slug=workspace,
    ) as weak:
        response = post(weak, REMOVE, {"user": target}, token_from="/models")
        assert response.status_code in (403, 404), response.status_code
    assert _is_member(workspace, target), "an unauthorized caller removed somebody"


def test_an_unauthenticated_caller_is_refused(workspace):
    from fastapi.testclient import TestClient

    from ramos.api.app import app

    _email, target = _member(workspace, Role.MEMBER)
    with TestClient(app) as anon:
        response = anon.post(REMOVE, data={"user": target}, follow_redirects=False)
        assert response.status_code in (303, 401, 403), response.status_code
    assert _is_member(workspace, target)


def test_removal_without_a_csrf_token_is_refused(workspace):
    """A state change reachable by any page anywhere is not protected by being
    a POST.

    THE HEADER HAS TO BE REMOVED EXPLICITLY. `signed_in` sets a default
    `x-csrf-token` on the client so the many tests that post JSON need not each
    fetch one -- its own comment says a test proving CSRF works must omit it.
    Leaving it on would make this test pass while asserting nothing.
    """
    _email, target = _member(workspace, Role.MEMBER)
    with _owner(workspace) as admin:
        admin.headers.pop("x-csrf-token", None)
        response = admin.post(
            REMOVE, data={"user": target}, follow_redirects=False
        )
        assert response.status_code in (403, 400), response.status_code
    assert _is_member(workspace, target), "a request with no CSRF token removed somebody"


def test_a_cross_tenant_target_cannot_be_removed(workspace):
    """THE TENANT PREDICATE IS ON THE STATEMENT. An id from another workspace
    matches no membership row here, so it is refused before any write."""
    other = unique_tenant("rm-other")
    _email, outsider = _member(other, Role.MEMBER, prefix="outsider")

    with _owner(workspace) as admin:
        response = post(admin, REMOVE, {"user": outsider}, token_from="/admin/users")
        assert response.status_code == 303
        assert "error=" in response.headers["location"]

    assert _is_member(other, outsider), "a cross-tenant membership was removed"
    assert _user_exists(outsider)


def test_the_actor_cannot_remove_themselves(workspace):
    with _owner(workspace) as admin:
        # The actor's own id is whatever the session resolved to; read it back
        # rather than guessing.
        with unscoped_session() as conn:
            rows = pstore.members_of(conn, _tenant_id(workspace))
        actor = next(u for u, _r, _s in rows if u.email.startswith("owner-"))

        response = post(admin, REMOVE, {"user": actor.id}, token_from="/admin/users")
        assert response.status_code == 303
        assert "error=" in response.headers["location"]
    assert _is_member(workspace, actor.id), "the actor removed themselves"


def test_the_last_owner_cannot_be_removed_over_http(workspace):
    """One owner in the workspace, and that owner is the actor -- so this is
    refused twice over. The second owner case is the policy test above."""
    with _owner(workspace) as admin:
        with unscoped_session() as conn:
            rows = pstore.members_of(conn, _tenant_id(workspace))
        owners = [u for u, r, _s in rows if r is Role.OWNER]
        assert len(owners) == 1, f"fixture gave {len(owners)} owners"
        response = post(
            admin, REMOVE, {"user": owners[0].id}, token_from="/admin/users"
        )
        assert response.status_code == 303
        assert "error=" in response.headers["location"]
    assert _is_member(workspace, owners[0].id)


@pytest.mark.parametrize("bad", ["", "not-a-uuid", "00000000-0000-0000-0000-000000000000"])
def test_an_invalid_target_is_handled_safely(workspace, bad):
    """Malformed and nonexistent ids are refusals, not crashes -- and must not
    take the rest of the workspace with them."""
    _email, bystander = _member(workspace, Role.MEMBER, prefix="bystander")
    with _owner(workspace) as admin:
        response = post(admin, REMOVE, {"user": bad}, token_from="/admin/users")
        assert response.status_code == 303, response.text[:300]
        assert "error=" in response.headers["location"]
    assert _is_member(workspace, bystander)


# ==================================================== bulk removal, end to end


def _bulk_post(admin, ids: list[str], **extra: str):
    """POST the repeated `user` field with a valid token.

    A DICT WHOSE VALUE IS A LIST, not a list of pairs. httpx's `data=` takes a
    mapping and expands a sequence value into repeated fields; handed a list of
    2-tuples it silently produces something the server reads as no `user` fields
    at all -- which looks exactly like a broken handler and is not one. Found the
    hard way, and written down so the next person does not re-find it.

    `authenticated.post` cannot be used here because it does `dict(data)`, which
    keeps one value per key -- the test would then be about removing one person
    rather than several.
    """
    payload: dict[str, object] = {"user": list(ids)}
    payload.update(extra)
    payload["csrf_token"] = csrf(admin, "/admin/users")
    return admin.post(BULK, data=payload, follow_redirects=False)


def _confirm(admin, ids: list[str]):
    """First POST: the confirmation. Returns the rendered page."""
    return _bulk_post(admin, ids)


def _execute(admin, ids: list[str]):
    """Second POST: with confirm=yes, the operation."""
    return _bulk_post(admin, ids, confirm="yes")


def test_bulk_removal_confirms_before_it_acts(workspace):
    """The first POST changes nothing and names the exact count."""
    ids = [_member(workspace, Role.MEMBER, prefix=f"b{i}")[1] for i in range(3)]

    with _owner(workspace) as admin:
        page = _confirm(admin, ids)
        assert page.status_code == 200, page.status_code
        assert "Remove 3 selected users from this workspace?" in page.text
        assert "cannot be undone" in page.text

    for uid in ids:
        assert _is_member(workspace, uid), "the confirmation step removed somebody"


def test_bulk_removal_removes_every_selected_member(workspace):
    ids = [_member(workspace, Role.MEMBER, prefix=f"c{i}")[1] for i in range(4)]
    _keep_email, keep = _member(workspace, Role.MEMBER, prefix="keeper")

    with _owner(workspace) as admin:
        response = _execute(admin, ids)
        assert response.status_code == 303, response.text[:300]
        assert "error=" not in response.headers["location"], response.headers["location"]

    for uid in ids:
        assert not _is_member(workspace, uid)
        assert _user_exists(uid), "a bulk removal deleted an identity"
    assert _is_member(workspace, keep), "an unselected member was removed"


def test_the_actor_is_never_removed_even_if_submitted(workspace):
    """The checkbox cannot be ticked for the actor -- and the id can still be
    typed into the request, which is the case that matters."""
    _email, other = _member(workspace, Role.MEMBER, prefix="alongside")
    with _owner(workspace) as admin:
        with unscoped_session() as conn:
            rows = pstore.members_of(conn, _tenant_id(workspace))
        actor = next(u for u, _r, _s in rows if u.email.startswith("owner-"))

        response = _execute(admin, [other, actor.id])
        assert response.status_code == 303
        assert "error=" in response.headers["location"]

    assert _is_member(workspace, actor.id), "the actor removed themselves in bulk"
    assert _is_member(workspace, other), "ATOMICITY BROKEN -- the valid target went"


def test_an_admin_cannot_bulk_remove_an_owner(workspace):
    """The role hierarchy survives the bulk path."""
    _oe, extra_owner = _member(workspace, Role.OWNER, prefix="second")
    _me, ordinary = _member(workspace, Role.MEMBER, prefix="ordinary")

    with signed_in(
        f"admin-{uuid.uuid4().hex[:8]}@removal.test",
        role=Role.ADMIN,
        tenant_slug=workspace,
    ) as admin:
        response = _execute(admin, [ordinary, extra_owner])
        assert response.status_code == 303
        assert "error=" in response.headers["location"]

    assert _is_member(workspace, extra_owner), "an admin bulk-removed an owner"
    assert _is_member(workspace, ordinary), "ATOMICITY BROKEN"


def test_cross_tenant_ids_cannot_be_used_in_bulk(workspace):
    other = unique_tenant("rm-bulk-other")
    _oe, outsider = _member(other, Role.MEMBER, prefix="outsider")
    _me, mine = _member(workspace, Role.MEMBER, prefix="mine")

    with _owner(workspace) as admin:
        response = _execute(admin, [mine, outsider])
        assert response.status_code == 303
        assert "error=" in response.headers["location"]

    assert _is_member(other, outsider), "a cross-tenant membership was removed"
    assert _is_member(workspace, mine), "ATOMICITY BROKEN"


def test_duplicate_ids_collapse(workspace):
    """A repeated id is not an error, but it must not be processed twice or the
    count shown to the operator disagrees with what happened."""
    _e, target = _member(workspace, Role.MEMBER, prefix="dupe")
    with _owner(workspace) as admin:
        page = _confirm(admin, [target, target, target])
        assert page.status_code == 200
        assert "Remove 1 selected user from this workspace?" in page.text

        response = _execute(admin, [target, target])
        assert response.status_code == 303
        assert "error=" not in response.headers["location"]
    assert not _is_member(workspace, target)


@pytest.mark.parametrize("bad", ["not-a-uuid", "00000000-0000-0000-0000-000000000000"])
def test_a_malformed_id_refuses_the_whole_batch(workspace, bad):
    """ATOMICITY. One bad entry in a list of three hundred stops the operation
    rather than leaving a partially-removed workspace."""
    _e, good = _member(workspace, Role.MEMBER, prefix="withbad")
    with _owner(workspace) as admin:
        response = _execute(admin, [good, bad])
        assert response.status_code == 303, response.text[:300]
        assert "error=" in response.headers["location"]
    assert _is_member(workspace, good), "a valid target went with an invalid one"


def test_bulk_removal_without_a_csrf_token_is_refused(workspace):
    _e, target = _member(workspace, Role.MEMBER, prefix="nocsrf")
    with _owner(workspace) as admin:
        admin.headers.pop("x-csrf-token", None)  # see the individual case above
        response = admin.post(
            BULK, data={"user": [target], "confirm": "yes"}, follow_redirects=False
        )
        assert response.status_code in (403, 400)
    assert _is_member(workspace, target)


@pytest.mark.parametrize("role", [Role.VIEWER, Role.MEMBER])
def test_bulk_removal_rejects_an_unauthorized_role(workspace, role):
    _e, target = _member(workspace, Role.MEMBER, prefix="bulkvictim")
    with signed_in(
        f"{role.value}-{uuid.uuid4().hex[:8]}@removal.test",
        role=role,
        tenant_slug=workspace,
    ) as weak:
        response = weak.post(
            BULK,
            data={
                "user": [target],
                "confirm": "yes",
                "csrf_token": csrf(weak, "/models"),
            },
            follow_redirects=False,
        )
        assert response.status_code in (403, 404)
    assert _is_member(workspace, target)


def test_an_empty_selection_is_refused_rather_than_meaning_everyone(workspace):
    """THE ONE THAT WOULD BE CATASTROPHIC. Nothing selected must never be read
    as "all".

    DEFENDED TWICE, ON PURPOSE, and the test now pins the refusal rather than
    merely the absence of damage. `if not ids` catches a submission with no
    field at all; `if not targets` catches one whose ids were all blank. Mutation
    testing showed that deleting either alone changes nothing observable -- which
    is what defence in depth should look like -- so this asserts the message an
    operator actually gets, and the two counts below prove nobody went.
    """
    _e, target = _member(workspace, Role.MEMBER, prefix="empty")

    with _owner(workspace) as admin:
        # Counted here, not before: `unique_tenant` only mints a slug, and the
        # workspace does not exist until an account is created in it.
        members_before = _member_count(workspace)

        # No `user` field at all.
        response = post(admin, BULK, {"confirm": "yes"}, token_from="/admin/users")
        assert response.status_code == 303
        assert "error=Nobody" in response.headers["location"], (
            response.headers["location"]
        )

        # And one whose only ids are blank, which reaches the second guard.
        blank = admin.post(
            BULK,
            data={
                "user": ["", "   "],
                "confirm": "yes",
                "csrf_token": csrf(admin, "/admin/users"),
            },
            follow_redirects=False,
        )
        assert blank.status_code == 303
        assert "error=Nobody" in blank.headers["location"], blank.headers["location"]

    assert _is_member(workspace, target)
    assert _member_count(workspace) == members_before, (
        "an empty selection removed somebody"
    )


# =========================================================== data integrity


def test_removal_keeps_the_identity_and_other_workspaces(workspace):
    """A person in two workspaces, removed from one."""
    # `ensure_account` PRUNES an account's other memberships when it is given a
    # tenant -- deliberately, so that a test signing in cannot land in the wrong
    # workspace. Calling it twice would therefore build the second membership by
    # destroying the first, which is the opposite of what this test needs. The
    # second one is written directly instead.
    other = unique_tenant("rm-second")
    _seed_email, _seed_id = _member(other, Role.OWNER, prefix="seed")
    email = f"dual-{uuid.uuid4().hex[:8]}@removal.test"
    user_id, _ = ensure_account(email, role=Role.MEMBER, tenant_slug=workspace)
    with unscoped_session() as conn:
        pstore.upsert_membership(
            conn,
            tenant_id=_tenant_id(other),
            user_id=user_id,
            role=Role.MEMBER,
            status=MembershipStatus.ACTIVE,
        )
    assert _is_member(workspace, user_id) and _is_member(other, user_id)

    with _owner(workspace) as admin:
        response = post(admin, REMOVE, {"user": user_id}, token_from="/admin/users")
        assert "error=" not in response.headers["location"]

    assert not _is_member(workspace, user_id)
    assert _is_member(other, user_id), "the other workspace's membership was destroyed"
    assert _user_exists(user_id), "the identity was destroyed"


def test_removal_does_not_delete_portfolios(workspace):
    """`portfolio` has no user column at all -- it is tenant-owned. This pins
    that the count is unchanged, so a future `DELETE FROM app_user` would fail
    here rather than in production."""
    _e, target = _member(workspace, Role.MEMBER, prefix="pf")
    with unscoped_session() as conn:
        before = conn.execute("SELECT count(*) FROM portfolio").fetchone()[0]

    with _owner(workspace) as admin:
        post(admin, REMOVE, {"user": target}, token_from="/admin/users")

    with unscoped_session() as conn:
        after = conn.execute("SELECT count(*) FROM portfolio").fetchone()[0]
    assert after == before, "removing a member changed the portfolio count"


def test_removal_does_not_destroy_history(workspace):
    """`activity_event`, `transition_plan` and `goal_plan` all CASCADE from
    `app_user`. If removal ever became a user deletion, these counts would drop
    -- which is exactly the failure this module exists to prevent."""
    _e, target = _member(workspace, Role.MEMBER, prefix="hist")
    tables = ("activity_event", "transition_plan", "goal_plan", "audit_event")
    with unscoped_session() as conn:
        before = {
            t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tables
        }

    with _owner(workspace) as admin:
        post(admin, REMOVE, {"user": target}, token_from="/admin/users")

    with unscoped_session() as conn:
        after = {
            t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tables
        }
    for table in ("activity_event", "transition_plan", "goal_plan"):
        assert after[table] >= before[table], f"{table} lost rows to a removal"
    assert after["audit_event"] > before["audit_event"], "the removal was not audited"


def test_removal_revokes_the_targets_sessions_in_this_workspace(workspace):
    """A membership that is gone while the session still works is not a removal;
    it is a person who can still act in a workspace they were taken out of."""
    email, target = _member(workspace, Role.MEMBER, prefix="sess")

    with signed_in(email, tenant_slug=workspace) as victim:
        assert victim.get("/models", follow_redirects=False).status_code == 200

        with _owner(workspace) as admin:
            post(admin, REMOVE, {"user": target}, token_from="/admin/users")

        after = victim.get("/models", follow_redirects=False)
        assert after.status_code == 303, "the removed member's session still works"
        assert "/login" in after.headers.get("location", "")


def test_the_session_ROW_is_marked_revoked_in_this_workspace(workspace):
    """The column, not the consequence.

    The test above proves a removed member cannot act -- and that would stay
    true with the revocation deleted, because membership is re-read on every
    request. Mutation testing said so: removing the `revoke_user_sessions_in_tenant`
    call left it green. So this asserts the thing the code actually claims to
    do, which is the only way a silent regression in it could ever be seen.
    """
    email, target = _member(workspace, Role.MEMBER, prefix="sessrow")
    tenant = _tenant_id(workspace)

    with signed_in(email, tenant_slug=workspace):
        with unscoped_session() as conn:
            live = conn.execute(
                "SELECT count(*) FROM user_session WHERE user_id = %s"
                " AND tenant_id = %s AND revoked_at IS NULL",
                (target, tenant),
            ).fetchone()[0]
        assert live >= 1, "the fixture session was not created"

        with _owner(workspace) as admin:
            post(admin, REMOVE, {"user": target}, token_from="/admin/users")

    with unscoped_session() as conn:
        still_live = conn.execute(
            "SELECT count(*) FROM user_session WHERE user_id = %s"
            " AND tenant_id = %s AND revoked_at IS NULL",
            (target, tenant),
        ).fetchone()[0]
        rows = conn.execute(
            "SELECT count(*) FROM user_session WHERE user_id = %s AND tenant_id = %s",
            (target, tenant),
        ).fetchone()[0]
    assert still_live == 0, "a live session row survived the removal"
    assert rows >= 1, "the session row was DELETED -- it must be revoked, not removed"


def test_a_session_in_another_workspace_is_not_revoked(workspace):
    """`revoke_user_sessions` is global and is deliberately NOT what this uses.

    Somebody who also belongs to another workspace must not be signed out of it
    because an administrator here tidied up. Asserted on the rows, because the
    person is no longer a member here and so cannot demonstrate it by browsing.
    """
    other = unique_tenant("rm-sess-other")
    _seed_email, _seed = _member(other, Role.OWNER, prefix="seed")

    email = f"dualsess-{uuid.uuid4().hex[:8]}@removal.test"
    user_id, _ = ensure_account(email, role=Role.MEMBER, tenant_slug=workspace)
    other_tenant = _tenant_id(other)
    with unscoped_session() as conn:
        pstore.upsert_membership(
            conn,
            tenant_id=other_tenant,
            user_id=user_id,
            role=Role.MEMBER,
            status=MembershipStatus.ACTIVE,
        )
        # A live session bound to the OTHER workspace, written directly: signing
        # in would bind to whichever workspace `login` picks first, which is not
        # the thing under test.
        pstore.create_session(
            conn,
            user_id=user_id,
            token_hash=f"othersess-{uuid.uuid4().hex}",
            tenant_id=other_tenant,
            lifetime_hours=12,
            user_agent="test",
            client_ip="127.0.0.1",
        )

    with _owner(workspace) as admin:
        post(admin, REMOVE, {"user": user_id}, token_from="/admin/users")

    with unscoped_session() as conn:
        still_live = conn.execute(
            "SELECT count(*) FROM user_session WHERE user_id = %s"
            " AND tenant_id = %s AND revoked_at IS NULL",
            (user_id, other_tenant),
        ).fetchone()[0]
    assert still_live >= 1, (
        "removing somebody from one workspace signed them out of another"
    )


def test_removal_revokes_the_targets_api_keys_in_this_workspace(workspace):
    """A key's authority is its scopes intersected with its owner's role; a key
    outliving the membership would be a credential with no authorising role."""
    _e, target = _member(workspace, Role.MEMBER, prefix="key")
    tenant = _tenant_id(workspace)
    # SCOPED, NOT UNSCOPED. Migration 014 made `api_key`'s policy strict
    # (`tenant_id = ramos_tenant()`, with a matching WITH CHECK), so an insert on
    # a connection with no tenant in scope is refused -- which is the whole point
    # of that migration. The fixture therefore has to act as the workspace it is
    # creating the key in, exactly as the application does.
    with session(tenant_id=tenant) as conn:
        pstore.create_api_key(
            conn,
            tenant_id=tenant,
            user_id=target,
            name="test key",
            key_prefix="ramos_sk_t",
            key_hash=f"hash-{uuid.uuid4().hex}",
            scopes=[Scope.PORTFOLIOS_READ],
        )
        live = conn.execute(
            "SELECT count(*) FROM api_key WHERE user_id = %s AND tenant_id = %s"
            " AND revoked_at IS NULL",
            (target, tenant),
        ).fetchone()[0]
    assert live == 1, "the fixture key was not created"

    with _owner(workspace) as admin:
        post(admin, REMOVE, {"user": target}, token_from="/admin/users")

    # SCOPED for the same reason the insert is: under migration 014's strict
    # policy an unscoped read of `api_key` returns nothing, so "the row is gone"
    # and "I cannot see the row" would be indistinguishable -- and this test's
    # whole point is telling revoked apart from deleted.
    with session(tenant_id=tenant) as conn:
        still_live = conn.execute(
            "SELECT count(*) FROM api_key WHERE user_id = %s AND tenant_id = %s"
            " AND revoked_at IS NULL",
            (target, tenant),
        ).fetchone()[0]
        rows = conn.execute(
            "SELECT count(*) FROM api_key WHERE user_id = %s AND tenant_id = %s",
            (target, tenant),
        ).fetchone()[0]
    assert still_live == 0, "a live API key survived the removal"
    assert rows == 1, "the key row was DELETED -- it must be revoked, not removed"


# ================================================================== the audit


def test_an_individual_removal_is_audited(workspace):
    _e, target = _member(workspace, Role.MEMBER, prefix="audit")
    with _owner(workspace) as admin:
        post(admin, REMOVE, {"user": target}, token_from="/admin/users")

    with unscoped_session() as conn:
        rows = pstore.read_audit(conn, _tenant_id(workspace), limit=50)
    removals = [r for r in rows if r["action"] == "user.remove"]
    assert removals, "no audit row records the removal"
    row = removals[0]
    assert row["result"] == "allowed"
    assert row["resource_id"] == target, "the audit row does not name the target"
    assert row["actor"], "the audit row does not name the actor"
    assert row["occurred_at"] is not None


def test_a_refused_removal_is_audited_too(workspace):
    """A denial nobody records is a denial nobody can review."""
    other = unique_tenant("rm-audit-other")
    _oe, outsider = _member(other, Role.MEMBER, prefix="outsider")
    with _owner(workspace) as admin:
        post(admin, REMOVE, {"user": outsider}, token_from="/admin/users")

    with unscoped_session() as conn:
        rows = pstore.read_audit(conn, _tenant_id(workspace), limit=50)
    denied = [
        r for r in rows if r["action"] == "user.remove" and r["result"] == "denied"
    ]
    assert denied, "a refused removal left no audit row"


def test_a_bulk_removal_records_a_summary_and_each_target(workspace):
    """The summary is what an auditor reads; the per-target rows are what makes
    each removal individually attributable, which a count alone cannot do."""
    ids = [_member(workspace, Role.MEMBER, prefix=f"ba{i}")[1] for i in range(3)]
    with _owner(workspace) as admin:
        _execute(admin, ids)

    actions = _audit_actions(workspace)
    assert actions.count("user.remove.bulk") >= 1, "no summary row"
    assert actions.count("user.remove") >= 3, "not every target was attributed"

    with unscoped_session() as conn:
        rows = pstore.read_audit(conn, _tenant_id(workspace), limit=100)
    summary = next(r for r in rows if r["action"] == "user.remove.bulk")
    assert summary["result"] == "allowed"
    assert summary["detail"].get("removed") == 3, summary["detail"]
    # No credential or personal data beyond the ids the operator already had.
    assert "password" not in str(summary["detail"]).lower()
    assert "email" not in str(summary["detail"]).lower()


# ====================================================================== the UI


def test_the_screen_offers_removal_only_where_it_is_allowed(workspace):
    """The checkbox column is a courtesy; the server refuses a forged id either
    way. What it must not do is offer an action that will certainly be refused."""
    _e, member = _member(workspace, Role.MEMBER, prefix="uimem")

    with _owner(workspace) as admin:
        with unscoped_session() as conn:
            rows = pstore.members_of(conn, _tenant_id(workspace))
        actor = next(u for u, _r, _s in rows if u.email.startswith("owner-"))

        page = admin.get("/admin/users").text

    assert f'value="{member}"' in page, "no control for a removable member"
    assert 'name="user"' in page
    assert f'id="sel-{member}"' in page, "the member has no selection checkbox"
    assert f'id="sel-{actor.id}"' not in page, "THE ACTOR IS SELECTABLE"
    assert "Select all removable users" in page
    assert "Remove selected users" in page
    assert 'form="bulk-remove"' in page, "checkboxes are not bound to the bulk form"


def test_an_admin_sees_no_checkbox_for_an_owner(workspace):
    """Protected users the actor may not remove must not be selectable."""
    _oe, extra_owner = _member(workspace, Role.OWNER, prefix="protected")
    _me, ordinary = _member(workspace, Role.MEMBER, prefix="plain")

    with signed_in(
        f"admin-{uuid.uuid4().hex[:8]}@removal.test",
        role=Role.ADMIN,
        tenant_slug=workspace,
    ) as admin:
        page = admin.get("/admin/users").text

    assert f'id="sel-{ordinary}"' in page
    assert f'id="sel-{extra_owner}"' not in page, "an admin can select an owner"


def test_the_bulk_control_reports_the_removable_count(workspace):
    """The number beside the toggle is the server's own tally of the rows it
    rendered a checkbox for -- not a guess, and not the row count."""
    for i in range(3):
        _member(workspace, Role.MEMBER, prefix=f"cnt{i}")

    with _owner(workspace) as admin:
        page = admin.get("/admin/users").text

    # Three members plus the owner-actor, who is not removable.
    assert "3 of the people below can be removed by you." in page


def test_the_existing_user_management_controls_still_work(workspace):
    """The change is additive. Role, suspend and reset must be untouched."""
    _e, target = _member(workspace, Role.MEMBER, prefix="regress")
    with _owner(workspace) as admin:
        page = admin.get("/admin/users").text
        assert 'action="/admin/users/role"' in page
        assert 'action="/admin/users/status"' in page
        assert 'action="/admin/users/password"' in page

        response = post(
            admin,
            "/admin/users/role",
            {"user": target, "role": Role.VIEWER.value},
            token_from="/admin/users",
        )
        assert response.status_code == 303
        assert "error=" not in response.headers["location"]

    with unscoped_session() as conn:
        after = pstore.membership(conn, target, _tenant_id(workspace))
    assert after is not None and after.role is Role.VIEWER
    assert after.status is MembershipStatus.ACTIVE
