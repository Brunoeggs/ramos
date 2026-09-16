"""Bulk removal at a size that broke production, and the shape of the request.

THE PRODUCTION FAILURE THIS MODULE PINS:

    {"detail":"Too many fields. Maximum number of fields is 1000."}

An operator opened Admin -> Users on a workspace holding more than a thousand
test memberships, ticked them all, and submitted. The form carried one
`user` field per member, so the request grew with the tenant; Starlette's
urlencoded `FormParser` counts fields in `on_field_end` and raises past
`max_fields=1000`, which `Request.form()` turns into an `HTTPException(400)`.
The feature built to clean up a large workspace could not be used on one.

**THE 1000-FIELD LIMIT IS NOT THE BUG AND IS NOT RAISED.** It is request-
resource hardening, it is Starlette's default, and this suite asserts it is
still in force. What changed is that "remove everybody eligible" stopped being
a list of operands: `mode=all` states the OPERATION, in a request whose size
does not depend on the workspace at all, and the server derives the set from the
authenticated tenant.

The second post matters as much as the first. Re-sending a thousand hidden ids
to confirm would have moved the same failure one request later, so the
confirmation for `mode=all` carries no ids either.
"""

from __future__ import annotations

import inspect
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

from ramos.api import admin as admin_mod
from ramos.db import platform as pstore
from ramos.db.engine import unscoped_session
from ramos.platform.types import MembershipStatus, Role, Scope

pytestmark = needs_db

BULK = "/admin/users/remove-selected"
REMOVE = "/admin/users/remove"

#: Starlette's own default, restated so a change to it fails here loudly.
STARLETTE_MAX_FIELDS = 1000


# ================================================================== fixtures


@pytest.fixture
def workspace():
    """A fresh workspace that EXISTS.

    `unique_tenant` only invents a slug; the tenant row is created by the first
    account placed in it. Several of these tests seed memberships directly
    before signing anybody in, so without this the very first `tenant_by_slug`
    returns None -- which reads as a broken fixture rather than as an ordering
    mistake.
    """
    slug = unique_tenant("rmscale")
    ensure_account(
        f"seed-{uuid.uuid4().hex[:8]}@scale.test", role=Role.OWNER, tenant_slug=slug
    )
    return slug


def _owner(workspace: str):
    return signed_in(
        f"owner-{uuid.uuid4().hex[:8]}@scale.test",
        role=Role.OWNER,
        tenant_slug=workspace,
    )


def _tenant_id(slug: str) -> str:
    with unscoped_session() as conn:
        tenant = pstore.tenant_by_slug(conn, slug)
        assert tenant is not None
        return tenant.id


def _is_member(workspace: str, user_id: str) -> bool:
    with unscoped_session() as conn:
        return pstore.membership(conn, user_id, _tenant_id(workspace)) is not None


def _member_count(workspace: str) -> int:
    with unscoped_session() as conn:
        return len(pstore.members_of(conn, _tenant_id(workspace)))


def _bulk_members(workspace: str, n: int, *, role: Role = Role.MEMBER) -> list[str]:
    """`n` memberships, written directly.

    `ensure_account` goes through the full account path and PRUNES an account's
    other memberships; at this size that is both slow and wrong. These are
    identities plus one membership row each, which is all the bulk path reads.
    """
    tenant = _tenant_id(workspace)
    ids: list[str] = []
    with unscoped_session() as conn:
        for _ in range(n):
            user = pstore.create_user(
                conn,
                email=f"bulk-{uuid.uuid4().hex}@scale.test",
                name="Bulk Tester",
                password_hash="x" * 32,
            )
            pstore.upsert_membership(
                conn,
                tenant_id=tenant,
                user_id=user.id,
                role=role,
                status=MembershipStatus.ACTIVE,
            )
            ids.append(user.id)
    return ids


def _eligible_count(workspace: str) -> int:
    """How many the server should offer an OWNER actor to remove.

    Every member except the actor. Derived rather than assumed to be
    `len(made)`: the fixture seeds an owner and signing in creates another, so
    the eligible set is larger than the accounts a test happened to make. Valid
    for an owner actor, who outranks everyone (peers included); an admin actor
    cannot reach owners and those tests do not use this.
    """
    return _member_count(workspace) - 1


def _principal_for(conn, user_id: str, tenant_id: str):
    """A Principal for somebody, built the way the middleware builds one.

    Not a hand-rolled stand-in: `principal_for_session` is what the request path
    uses, so a test that constructed its own could pass against a Principal the
    application never produces.
    """
    from ramos.platform.types import principal_for_session

    user = pstore.user_by_id(conn, user_id)
    tenant = pstore.tenant_by_id(conn, tenant_id)
    member = pstore.membership(conn, user_id, tenant_id)
    assert user and tenant and member
    return principal_for_session(user, tenant, member.role)


def _remove_all(client, *, confirm: bool) -> object:
    """The whole remove-all request. Note what is NOT in it: any user id."""
    data = {"mode": "all", "csrf_token": csrf(client, "/admin/users")}
    if confirm:
        data["confirm"] = "yes"
    return client.post(BULK, data=data, follow_redirects=False)


# ======================================================= the limit is intact


def test_starlettes_field_limit_is_still_in_force() -> None:
    """THE FIX MUST NOT BE "RAISE THE CEILING".

    That limit is a denial-of-service control: an attacker who can make the
    server parse an unbounded number of fields can spend its memory and CPU for
    the price of one request. If a later change raises it to make a big
    selection work, this fails and says why.
    """
    from starlette.formparsers import FormParser

    default = inspect.signature(FormParser.__init__).parameters["max_fields"].default
    assert default == STARLETTE_MAX_FIELDS, (
        f"Starlette's max_fields default is now {default}. The bulk-removal "
        "design must not depend on this number being large."
    )


def test_the_application_does_not_override_the_field_limit_anywhere() -> None:
    """Not in the app, not in a route, not in a middleware.

    `Request.form()` accepts max_fields, so the tempting local fix is one
    keyword argument in one handler. Searched across the package rather than in
    admin.py, because the tempting place is wherever somebody is debugging.
    """
    import pathlib

    root = pathlib.Path(admin_mod.__file__).resolve().parents[1]
    offenders = []
    for path in root.rglob("*.py"):
        body = path.read_text(encoding="utf-8")
        for num, line in enumerate(body.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if "max_fields" in stripped or "max_part_size" in stripped:
                offenders.append(f"{path.name}:{num}: {stripped}")
    assert not offenders, (
        f"the form parser's limits are being overridden: {offenders}"
    )


# ============================================ 1 + 2: the shape of the request


def test_the_remove_all_request_is_constant_size(workspace) -> None:
    """REQUIREMENT 2. The request does not grow with the workspace.

    Rendered at three wildly different member counts and required to produce
    the same number of fields, so this cannot pass by the page merely being
    small in the test.
    """
    admin_mod_csrf = admin_mod._hidden_csrf
    try:
        admin_mod._hidden_csrf = lambda request: (
            '<input type="hidden" name="csrf_token" value="T">'
        )
        shapes = set()
        for removable in (1, 200, 5000, 100000):
            html = admin_mod._bulk_form(None, removable)
            # The all-form is the second <form>; count its input fields.
            second = "<form" + html.split("<form")[2]
            fields = second.count("<input")
            shapes.add(fields)
            assert 'name="user"' not in second, (
                "the remove-all form carries member ids; it must not"
            )
        assert len(shapes) == 1, f"the request size varies with the tenant: {shapes}"
        assert shapes.pop() <= 5, "the remove-all form is not constant-small"
    finally:
        admin_mod._hidden_csrf = admin_mod_csrf


def test_a_workspace_over_the_field_limit_can_be_cleared(workspace) -> None:
    """REQUIREMENT 1. THE PRODUCTION CASE, at a size that used to 400.

    More than 1000 removable memberships, removed in one operation, with a
    request carrying three fields. Before the fix this returned
    `{"detail":"Too many fields..."}` and removed nobody.
    """
    made = _bulk_members(workspace, STARLETTE_MAX_FIELDS + 25)
    assert len(made) > STARLETTE_MAX_FIELDS

    with _owner(workspace) as admin:
        before = _member_count(workspace)
        assert before > STARLETTE_MAX_FIELDS

        preview = _remove_all(admin, confirm=False)
        assert preview.status_code == 200, preview.status_code
        assert "Too many fields" not in preview.text
        # The count on the confirmation is the SERVER'S OWN, and it is the whole
        # eligible set -- every member except the actor, not merely the accounts
        # this test created.
        expected = _eligible_count(workspace)
        assert expected > STARLETTE_MAX_FIELDS, expected
        assert str(expected) in preview.text, expected

        done = _remove_all(admin, confirm=True)
        assert done.status_code == 303, done.status_code
        assert "Too many fields" not in done.text

    for user_id in made[:5] + made[-5:]:
        assert not _is_member(workspace, user_id)
    # The owner is still there; everybody else is gone.
    assert _member_count(workspace) == 1


def test_the_confirmation_for_remove_all_carries_no_member_ids(workspace) -> None:
    """The second post must be constant-size too, or the bug moves one step.

    A thousand hidden inputs on the confirmation page would fail on the
    CONFIRMING request instead of the confirming one -- same parser, same limit,
    one click later, and much harder to recognise.
    """
    _bulk_members(workspace, 1200)
    with _owner(workspace) as admin:
        preview = _remove_all(admin, confirm=False)
        assert preview.status_code == 200
        assert preview.text.count('name="user"') == 0, (
            "the remove-all confirmation re-sends member ids"
        )
        assert 'name="mode" value="all"' in preview.text
        assert 'name="confirm" value="yes"' in preview.text


def test_the_confirmation_does_not_list_a_thousand_names(workspace) -> None:
    """A confirmation nobody can read is not a confirmation.

    The COUNT stays exact -- it is the thing the operator is meant to check --
    but the table is capped and says how many it is not showing.
    """
    _bulk_members(workspace, 1200)
    with _owner(workspace) as admin:
        preview = _remove_all(admin, confirm=False)
        assert preview.text.count("<tr>") <= admin_mod.CONFIRM_PREVIEW_ROWS + 5
        assert "more" in preview.text
        assert str(_eligible_count(workspace)) in preview.text


# ================================================ 3: the tenant is the server's


def test_remove_all_uses_the_authenticated_tenant_not_a_submitted_one(
    workspace,
) -> None:
    """REQUIREMENT 3. A tenant field in the body must change nothing.

    "All" is defined by the session's workspace. If a submitted tenant could
    redefine it, one administrator could empty another workspace with a form
    field -- and the request would look completely ordinary in a log.
    """
    other = unique_tenant("rmscale-other")
    victim_email = f"victim-{uuid.uuid4().hex[:8]}@scale.test"
    # The account FIRST: `unique_tenant` only invents a slug, so reading the
    # tenant id before anybody is in it returns None.
    victim_id, _ = ensure_account(victim_email, role=Role.MEMBER, tenant_slug=other)
    other_tenant = _tenant_id(other)
    _bulk_members(workspace, 3)

    with _owner(workspace) as admin:
        response = admin.post(
            BULK,
            data={
                "mode": "all",
                "confirm": "yes",
                "tenant_id": other_tenant,
                "tenant": other,
                "csrf_token": csrf(admin, "/admin/users"),
            },
            follow_redirects=False,
        )
        assert response.status_code == 303

    assert _is_member(other, victim_id), (
        "a submitted tenant id redirected the operation at another workspace"
    )
    # The other workspace holds exactly the one account this test put there,
    # and it is untouched. (Its own membership list is not what the operation
    # ran against, which is the whole point.)
    assert _member_count(other) == 1


def test_a_submitted_user_list_is_ignored_in_all_mode(workspace) -> None:
    """`mode=all` takes its operands from the database, never from the body.

    So a body that says `all` AND names somebody in another workspace must not
    reach them -- the list is not consulted at all.
    """
    other = unique_tenant("rmscale-ignored")
    outsider_email = f"outsider-{uuid.uuid4().hex[:8]}@scale.test"
    outsider_id, _ = ensure_account(
        outsider_email, role=Role.MEMBER, tenant_slug=other
    )
    _bulk_members(workspace, 2)

    with _owner(workspace) as admin:
        response = admin.post(
            BULK,
            data={
                "mode": "all",
                "confirm": "yes",
                "user": [outsider_id],
                "csrf_token": csrf(admin, "/admin/users"),
            },
            follow_redirects=False,
        )
        assert response.status_code == 303

    assert _is_member(other, outsider_id)
    assert _member_count(workspace) == 1


# ============================================== 4-6: what must survive it all


def test_app_user_identities_survive_remove_all(workspace) -> None:
    """REQUIREMENT 4. The membership goes; the person does not."""
    made = _bulk_members(workspace, 30)
    with _owner(workspace) as admin:
        _remove_all(admin, confirm=True)

    with unscoped_session() as conn:
        for user_id in made:
            assert pstore.user_by_id(conn, user_id) is not None, (
                "remove-all deleted an app_user row"
            )


def test_memberships_in_another_workspace_survive_remove_all(workspace) -> None:
    """REQUIREMENT 5. Being removed here is not being removed everywhere."""
    other = unique_tenant("rmscale-keep")
    _keep_email = f"seed-{uuid.uuid4().hex[:8]}@scale.test"
    ensure_account(_keep_email, role=Role.OWNER, tenant_slug=other)

    made = _bulk_members(workspace, 5)
    other_tenant = _tenant_id(other)
    with unscoped_session() as conn:
        for user_id in made:
            pstore.upsert_membership(
                conn,
                tenant_id=other_tenant,
                user_id=user_id,
                role=Role.MEMBER,
                status=MembershipStatus.ACTIVE,
            )

    with _owner(workspace) as admin:
        _remove_all(admin, confirm=True)

    for user_id in made:
        assert not _is_member(workspace, user_id)
        assert _is_member(other, user_id), (
            "removing somebody here removed them from another workspace"
        )


def test_history_and_audit_survive_remove_all(workspace) -> None:
    """REQUIREMENT 6. activity_event, transition_plan, goal_plan, audit_event.

    The first three CASCADE from `app_user`, so the only thing protecting them
    is that the identity is not deleted. Counted before and after rather than
    argued about.
    """
    made = _bulk_members(workspace, 10)
    tenant = _tenant_id(workspace)

    def counts() -> tuple[int, int, int, int]:
        with unscoped_session() as conn:
            def n(table: str, column: str = "user_id") -> int:
                return conn.execute(
                    f"SELECT count(*) FROM {table} "
                    f"WHERE {column} = ANY(%s::uuid[])",
                    (made,),
                ).fetchone()[0]

            audit = conn.execute(
                "SELECT count(*) FROM audit_event WHERE tenant_id = %s", (tenant,)
            ).fetchone()[0]
            return n("activity_event"), n("transition_plan"), n("goal_plan"), audit

    before = counts()
    with _owner(workspace) as admin:
        _remove_all(admin, confirm=True)
    after = counts()

    assert after[0] == before[0], "activity history was destroyed"
    assert after[1] == before[1], "transition plans were destroyed"
    assert after[2] == before[2], "goal plans were destroyed"
    assert after[3] >= before[3], "audit history shrank -- it is append-only"


# ============================================ 7: sessions and keys, this tenant


def test_sessions_and_keys_are_revoked_for_this_tenant_only(workspace) -> None:
    """REQUIREMENT 7. Revoked, not deleted, and not in another workspace."""
    other = unique_tenant("rmscale-sess")
    ensure_account(
        f"seed-{uuid.uuid4().hex[:8]}@scale.test", role=Role.OWNER, tenant_slug=other
    )
    made = _bulk_members(workspace, 3)
    here, there = _tenant_id(workspace), _tenant_id(other)

    with unscoped_session() as conn:
        for user_id in made:
            pstore.upsert_membership(
                conn,
                tenant_id=there,
                user_id=user_id,
                role=Role.MEMBER,
                status=MembershipStatus.ACTIVE,
            )
            for tenant in (here, there):
                pstore.create_session(
                    conn,
                    user_id=user_id,
                    token_hash=f"tok-{uuid.uuid4().hex}",
                    tenant_id=tenant,
                    lifetime_hours=12,
                    user_agent="test",
                    client_ip="127.0.0.1",
                )
            # SCOPED: migration 014 makes `api_key` strictly tenant-scoped, so an
            # unscoped insert is refused and an unscoped read returns nothing.
            pstore.scope_connection(conn, here)
            pstore.create_api_key(
                conn,
                tenant_id=here,
                user_id=user_id,
                name="k",
                key_prefix=uuid.uuid4().hex[:8],
                key_hash=f"kh-{uuid.uuid4().hex}",
                scopes=[Scope.PORTFOLIOS_READ],
            )
            pstore.scope_connection(conn, None)

    with _owner(workspace) as admin:
        _remove_all(admin, confirm=True)

    with unscoped_session() as conn:
        live_here = conn.execute(
            "SELECT count(*) FROM user_session WHERE tenant_id = %s"
            " AND user_id = ANY(%s::uuid[]) AND revoked_at IS NULL",
            (here, made),
        ).fetchone()[0]
        rows_here = conn.execute(
            "SELECT count(*) FROM user_session WHERE tenant_id = %s"
            " AND user_id = ANY(%s::uuid[])",
            (here, made),
        ).fetchone()[0]
        live_there = conn.execute(
            "SELECT count(*) FROM user_session WHERE tenant_id = %s"
            " AND user_id = ANY(%s::uuid[]) AND revoked_at IS NULL",
            (there, made),
        ).fetchone()[0]
        pstore.scope_connection(conn, here)
        live_keys = conn.execute(
            "SELECT count(*) FROM api_key WHERE tenant_id = %s"
            " AND user_id = ANY(%s::uuid[]) AND revoked_at IS NULL",
            (here, made),
        ).fetchone()[0]
        pstore.scope_connection(conn, None)

    assert live_here == 0, "a live session survived removal in this workspace"
    assert rows_here >= len(made), "session rows were DELETED rather than revoked"
    assert live_there == len(made), "sessions in another workspace were revoked"
    assert live_keys == 0, "an API key survived removal in this workspace"


# ================================================== 8-9: the actor and owners


def test_the_actor_cannot_remove_themselves_through_remove_all(workspace) -> None:
    """REQUIREMENT 8. `all` must never include the person clicking it.

    Excluded before policy is consulted, because `outranks` lets peers manage
    peers -- so for an owner "everybody I may act on" would otherwise reach
    themselves and the operator would lock themselves out of their own
    workspace in one click.
    """
    _bulk_members(workspace, 5)
    with _owner(workspace) as admin:
        me = admin.get("/admin/users")
        assert me.status_code == 200
        _remove_all(admin, confirm=True)
        # Still signed in, still an administrator, still on the member list.
        after = admin.get("/admin/users")
        assert after.status_code == 200, "the actor removed their own membership"
    assert _member_count(workspace) == 1


def test_the_eligible_set_never_contains_the_actor(workspace) -> None:
    """The property behind requirement 8, asserted on the set itself.

    DEFENDED TWICE, ON PURPOSE. `_eligible_for_all` skips the actor before
    asking the policy, and `can_remove_member` refuses SELF_DEMOTION if anything
    ever reaches it. Mutation testing showed that deleting the early skip alone
    changes nothing observable -- which is what defence in depth should look
    like -- so this reads the set directly rather than inferring it from a
    redirect, and would fail if BOTH guards were ever removed.
    """
    made = _bulk_members(workspace, 4)
    tenant = _tenant_id(workspace)
    actor_email = f"solo-{uuid.uuid4().hex[:8]}@scale.test"
    actor_id, _ = ensure_account(actor_email, role=Role.OWNER, tenant_slug=workspace)

    with unscoped_session() as conn:
        who = _principal_for(conn, actor_id, tenant)
        eligible = admin_mod._eligible_for_all(conn, who)

    ids = [target for target, _display, _role in eligible]
    assert actor_id not in ids, "the actor is in their own remove-all set"
    for user_id in made:
        assert user_id in ids, "an ordinary member was missing from the set"


def test_remove_all_always_leaves_an_owner(workspace) -> None:
    """REQUIREMENT 9. The workspace cannot be left ownerless.

    Two independent reasons, and the test does not care which one fires: the
    actor is excluded from the set, and `can_remove_member` refuses a removal
    that would leave no owner.
    """
    extra_owner = f"co-{uuid.uuid4().hex[:8]}@scale.test"
    ensure_account(extra_owner, role=Role.OWNER, tenant_slug=workspace)
    _bulk_members(workspace, 4)

    with _owner(workspace) as admin:
        _remove_all(admin, confirm=True)

    with unscoped_session() as conn:
        owners = pstore.owner_count(conn, _tenant_id(workspace))
    assert owners >= 1, "remove-all left the workspace with no owner"


def test_an_admin_running_remove_all_does_not_touch_owners(workspace) -> None:
    """Escalation by subtraction, at scale.

    An admin who cannot demote an owner must not be able to remove one, and
    `mode=all` must not become the way round it.
    """
    owner_email = f"keepowner-{uuid.uuid4().hex[:8]}@scale.test"
    owner_id, _ = ensure_account(owner_email, role=Role.OWNER, tenant_slug=workspace)
    _bulk_members(workspace, 3)

    with signed_in(
        f"adm-{uuid.uuid4().hex[:8]}@scale.test",
        role=Role.ADMIN,
        tenant_slug=workspace,
    ) as admin:
        response = _remove_all(admin, confirm=True)
        assert response.status_code == 303

    assert _is_member(workspace, owner_id), "an admin removed an owner via mode=all"


# ================================================= 10: eligibility, recomputed


def test_preview_and_execution_each_recompute_eligibility(workspace) -> None:
    """REQUIREMENT 10. The set is decided twice, from the database.

    Somebody promoted between the two posts must not be removed on the strength
    of a preview taken before the promotion -- and `mode=all` carries no ids, so
    the only way that can be true is for the server to work the set out again.
    """
    made = _bulk_members(workspace, 6)
    promoted = made[0]

    with signed_in(
        f"adm2-{uuid.uuid4().hex[:8]}@scale.test",
        role=Role.ADMIN,
        tenant_slug=workspace,
    ) as admin:
        preview = _remove_all(admin, confirm=False)
        assert preview.status_code == 200
        assert "6" in preview.text

        # Between the two requests, one target is promoted out of reach.
        with unscoped_session() as conn:
            pstore.upsert_membership(
                conn,
                tenant_id=_tenant_id(workspace),
                user_id=promoted,
                role=Role.OWNER,
                status=MembershipStatus.ACTIVE,
            )

        done = _remove_all(admin, confirm=True)
        assert done.status_code == 303

    assert _is_member(workspace, promoted), (
        "somebody promoted between preview and execution was still removed"
    )
    for user_id in made[1:]:
        assert not _is_member(workspace, user_id)


def test_a_promotion_landing_between_the_read_and_the_lock_is_caught(
    workspace, monkeypatch
) -> None:
    """The window the recompute-under-locks exists for.

    `_eligible_for_all` reads without locking, then `_lock_targets` locks. Under
    READ COMMITTED a promotion can commit in between, and the set decided a
    moment earlier would then remove somebody the actor may no longer touch --
    an admin removing a freshly-made owner, which is the escalation-by-
    subtraction this feature is guarded against everywhere else.

    Reproduced deterministically by committing the promotion FROM INSIDE the
    lock step, on its own connection, which is exactly where the race would put
    it. Mutation testing found this: deleting the second read left every other
    test green, because they all make their change between two HTTP requests --
    a window the first read already covers.
    """
    made = _bulk_members(workspace, 4)
    victim = made[0]
    tenant = _tenant_id(workspace)
    original = admin_mod._lock_targets

    def promote_then_lock(conn, who, targets):
        # Committed on a SEPARATE connection, so it is visible to the handler's
        # next statement under READ COMMITTED -- a real concurrent writer, not a
        # value smuggled into this transaction.
        with unscoped_session() as other:
            pstore.upsert_membership(
                other,
                tenant_id=tenant,
                user_id=victim,
                role=Role.OWNER,
                status=MembershipStatus.ACTIVE,
            )
        return original(conn, who, targets)

    monkeypatch.setattr(admin_mod, "_lock_targets", promote_then_lock)

    with signed_in(
        f"adm4-{uuid.uuid4().hex[:8]}@scale.test",
        role=Role.ADMIN,
        tenant_slug=workspace,
    ) as admin:
        response = _remove_all(admin, confirm=True)
        assert response.status_code == 303

    assert _is_member(workspace, victim), (
        "somebody promoted out of reach inside the read-to-lock window was "
        "still removed -- eligibility is not being recomputed under the locks"
    )
    for user_id in made[1:]:
        assert not _is_member(workspace, user_id), (
            "the eligible members were not removed"
        )


def test_becoming_ineligible_skips_rather_than_refusing_the_whole_operation(
    workspace,
) -> None:
    """The documented difference between the two modes.

    `selected` is all-or-nothing: the operator named people, so a silent
    omission would misreport what was asked. `all` means "everybody eligible",
    so somebody who stopped being eligible is simply not in the set -- refusing
    a thousand removals because one row changed would make the feature unusable
    on the busy workspace it exists for.
    """
    made = _bulk_members(workspace, 5)
    with signed_in(
        f"adm3-{uuid.uuid4().hex[:8]}@scale.test",
        role=Role.ADMIN,
        tenant_slug=workspace,
    ) as admin:
        _remove_all(admin, confirm=False)
        with unscoped_session() as conn:
            pstore.upsert_membership(
                conn,
                tenant_id=_tenant_id(workspace),
                user_id=made[0],
                role=Role.OWNER,
                status=MembershipStatus.ACTIVE,
            )
        done = _remove_all(admin, confirm=True)
        assert done.status_code == 303
        assert "error=" not in done.headers["location"], done.headers["location"]

    assert _is_member(workspace, made[0]), "the ineligible one was removed"
    assert not _is_member(workspace, made[1]), "the eligible ones were not removed"


# ================================================================ 11-12: CSRF


def test_remove_all_without_a_csrf_token_is_refused(workspace) -> None:
    """REQUIREMENT 11. A constant-size request is not a less dangerous one.

    `signed_in` sets a default `x-csrf-token` header so ordinary tests need not
    fetch one; a test proving CSRF works must remove it or it asserts nothing.
    """
    made = _bulk_members(workspace, 4)
    with _owner(workspace) as admin:
        admin.headers.pop("x-csrf-token", None)
        response = admin.post(
            BULK, data={"mode": "all", "confirm": "yes"}, follow_redirects=False
        )
        assert response.status_code in (400, 403), response.status_code
    for user_id in made:
        assert _is_member(workspace, user_id), "a request with no CSRF token removed somebody"


def test_remove_all_needs_no_javascript(workspace) -> None:
    """REQUIREMENT 12. The form is a plain POST of three fields.

    Asserted on the MARKUP the server sends: a real <form> with a real action
    and a real submit, no click handler, no fetch. The select-all checkbox is
    the only scripted part of this screen and it is not on this path at all --
    which is what makes `mode=all` the answer for an operator with scripting
    off, who could never tick a thousand boxes anyway.
    """
    _bulk_members(workspace, 3)
    with _owner(workspace) as admin:
        page = admin.get("/admin/users")
        assert page.status_code == 200
        assert 'name="mode" value="all"' in page.text
        assert 'action="/admin/users/remove-selected"' in page.text
        assert "<script" not in page.text.split('name="mode" value="all"')[0][-2000:]

        # And it completes without a single line of script having run.
        assert _remove_all(admin, confirm=False).status_code == 200
        assert _remove_all(admin, confirm=True).status_code == 303
    assert _member_count(workspace) == 1


# ======================================= 13: no partial mutation on a refusal


def test_an_over_limit_request_removes_nobody(workspace) -> None:
    """REQUIREMENT 13. THE PRODUCTION REQUEST, replayed exactly.

    More than 1000 `user` fields, which the form parser refuses before the
    handler runs. The important assertion is not the status code: it is that the
    workspace is untouched. `remove_selected` reads the principal and then calls
    `await request.form()`, so the raise happens before `unscoped_session()` is
    even opened -- there is no write to roll back, and this pins that.
    """
    made = _bulk_members(workspace, 30)

    with _owner(workspace) as admin:
        # MEASURED INSIDE THE SESSION. `signed_in` creates the actor's own
        # account, so a count taken before it is one short and the assertion
        # below would fail on the fixture rather than on the behaviour.
        before = _member_count(workspace)
        response = admin.post(
            BULK,
            data={
                "mode": "selected",
                "confirm": "yes",
                "user": made + [str(uuid.uuid4()) for _ in range(1100)],
                "csrf_token": csrf(admin, "/admin/users"),
            },
            follow_redirects=False,
        )
        assert response.status_code >= 400, response.status_code

    assert _member_count(workspace) == before, (
        "an unparseable request partially mutated the workspace"
    )
    for user_id in made:
        assert _is_member(workspace, user_id)


def test_a_selection_over_the_cap_is_refused_and_removes_nobody(workspace) -> None:
    """Bounded, and refused rather than truncated.

    Truncating would remove a DIFFERENT set from the one ticked and report
    success. The cap is this module's, below the parser's, so a supported
    selection never reaches the parser at all.
    """
    made = _bulk_members(workspace, admin_mod.MAX_SELECTED + 10)

    with _owner(workspace) as admin:
        before = _member_count(workspace)  # inside: signing in adds the actor
        response = admin.post(
            BULK,
            data={
                "mode": "selected",
                "confirm": "yes",
                "user": made,
                "csrf_token": csrf(admin, "/admin/users"),
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert "error=" in response.headers["location"]

    assert _member_count(workspace) == before, "a refused selection removed somebody"


def test_the_javascript_fallback_cap_matches_the_server() -> None:
    """Two copies of one number, pinned together.

    `app.js` reads the cap from `data-bulk-max`, which the server renders -- but
    it carries a literal fallback for the case the attribute is missing, and a
    fallback that drifted above MAX_SELECTED would let the page build a
    selection the server then refuses. Asserted on the JS source because nothing
    else can see across the two languages; this codebase's standing rule is that
    a class or contract shared by Python and JS is a multi-file change nothing
    type-checks.
    """
    import pathlib as _pathlib
    import re as _re

    js = (
        _pathlib.Path(admin_mod.__file__).resolve().parent
        / "static" / "js" / "app.js"
    ).read_text(encoding="utf-8")
    match = _re.search(r"Number\(bulkToggle\.dataset\.bulkMax\)\s*\|\|\s*(\d+)", js)
    assert match, "the select-all cap fallback is no longer recognisable in app.js"
    assert int(match.group(1)) == admin_mod.MAX_SELECTED, (
        f"app.js falls back to {match.group(1)} but the server refuses above "
        f"{admin_mod.MAX_SELECTED}"
    )


def test_the_server_renders_the_cap_for_the_page_to_read() -> None:
    """And the attribute is actually emitted, or the fallback is the only path."""
    admin_csrf = admin_mod._hidden_csrf
    try:
        admin_mod._hidden_csrf = lambda request: ""
        html = admin_mod._bulk_form(None, 500)
    finally:
        admin_mod._hidden_csrf = admin_csrf
    assert f'data-bulk-max="{admin_mod.MAX_SELECTED}"' in html, html[:400]


def test_the_cap_is_comfortably_below_the_parser_limit() -> None:
    """The two numbers must not drift together.

    MAX_SELECTED + the fixed fields must stay well under 1000, or a supported
    selection becomes a 400 again.
    """
    assert admin_mod.MAX_SELECTED + 10 < STARLETTE_MAX_FIELDS, admin_mod.MAX_SELECTED


# ================================== 14-15: the paths that already worked


def test_single_member_removal_still_works(workspace) -> None:
    """REQUIREMENT 14."""
    made = _bulk_members(workspace, 2)
    with _owner(workspace) as admin:
        response = post(admin, REMOVE, {"user": made[0]}, token_from="/admin/users")
        assert response.status_code == 303
    assert not _is_member(workspace, made[0])
    assert _is_member(workspace, made[1])


def test_a_small_explicit_selection_still_works(workspace) -> None:
    """REQUIREMENT 15. The old shape, unchanged, including the default mode.

    `mode` is omitted entirely here: a form from before this change, or a
    hand-built one, still means an explicit selection.
    """
    made = _bulk_members(workspace, 5)
    chosen = made[:3]
    with _owner(workspace) as admin:
        preview = admin.post(
            BULK,
            data={"user": chosen, "csrf_token": csrf(admin, "/admin/users")},
            follow_redirects=False,
        )
        assert preview.status_code == 200
        assert preview.text.count('name="user"') == len(chosen)

        done = admin.post(
            BULK,
            data={
                "user": chosen,
                "confirm": "yes",
                "csrf_token": csrf(admin, "/admin/users"),
            },
            follow_redirects=False,
        )
        assert done.status_code == 303

    for user_id in chosen:
        assert not _is_member(workspace, user_id)
    for user_id in made[3:]:
        assert _is_member(workspace, user_id)


def test_an_unknown_mode_is_refused(workspace) -> None:
    """Fail closed on a value nobody wrote.

    Defaulting an unrecognised mode to `all` would be catastrophic and
    defaulting it to `selected` would silently ignore a typo; refusing says so.
    """
    made = _bulk_members(workspace, 3)
    with _owner(workspace) as admin:
        response = admin.post(
            BULK,
            data={
                "mode": "everything",
                "confirm": "yes",
                "csrf_token": csrf(admin, "/admin/users"),
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert "error=" in response.headers["location"]
    for user_id in made:
        assert _is_member(workspace, user_id)


def test_remove_all_audits_the_operation(workspace) -> None:
    """One summary row naming the mode, and one row per person removed."""
    made = _bulk_members(workspace, 4)
    with _owner(workspace) as admin:
        _remove_all(admin, confirm=True)

    with unscoped_session() as conn:
        rows = pstore.read_audit(conn, _tenant_id(workspace), limit=200)
    actions = [r["action"] for r in rows]
    assert "user.remove.bulk" in actions
    assert actions.count("user.remove") >= len(made)
