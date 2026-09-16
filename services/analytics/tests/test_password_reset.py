"""The closed system's only recovery path, and what it must never become.

Ramos has no Forgot Password, no emailed reset link and no self-service
recovery, deliberately: there is no mail infrastructure here and a reset flow
that half-works is worse than one honestly absent. Recovery is therefore an
administrator setting a replacement password on purpose, in front of an audit
row -- and that is a powerful enough action to deserve its own module.

THE THING THIS MODULE EXISTS TO STOP is not somebody deleting the permission
check. It is somebody making the reset *slightly* more convenient: letting an
admin reset an owner, letting the rejected password ride back in the redirect so
the form stays filled, putting the new password in the audit detail "for
support", leaving the old sessions alone because revoking them logs people out.
Each is a small, defensible-sounding edit, and each turns a recovery path into a
takeover path.

Two of those deserve stating plainly, because they are the non-obvious ones:

* **An admin resetting an owner's password IS becoming an owner**, with no role
  change anywhere in the audit trail. Escalation by credential rather than by
  permission. `outranks` is what closes it, and it is the same door that was
  found open on demotion during the Phase 8 review.
* **Nobody resets their own password here.** `/account/password` requires the
  *current* password, and that requirement is the only thing between a stolen
  session cookie and a permanent takeover -- an attacker riding a live session
  cannot lock the real owner out. An administrator's own session reaching a
  no-old-password reset would remove that protection for precisely the accounts
  worth stealing.

Needs a database and goes through the real login route -- there is no test-only
authentication bypass in this suite, by design. ~40 s.
"""

from __future__ import annotations

import uuid

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")

from ramos.db import platform as pstore  # noqa: E402
from ramos.db.engine import unscoped_session  # noqa: E402
from ramos.platform.policy import can_reset_password  # noqa: E402
from ramos.platform.routes import ACCESS, Access  # noqa: E402
from ramos.platform.types import (  # noqa: E402
    Permission,
    Role,
    Tenant,
    User,
    principal_for_session,
)

from authenticated import (  # noqa: E402
    TEST_PASSWORD,
    ensure_account,
    needs_db,
    post,
    signed_in,
    unique_tenant,
)

pytestmark = needs_db

NEW_PASSWORD = "a-replacement-password-the-admin-chose"


def principal(role: Role, *, user_id: str = "actor", tenant: str = "t1"):
    return principal_for_session(
        User(id=user_id, email=f"{role.value}@x.test"),
        Tenant(id=tenant, slug="t", name="T"),
        role,
    )


@pytest.fixture
def workspace():
    """A fresh workspace, so nothing here can reach a real account."""
    return unique_tenant("pwreset")


def _member(workspace: str, role: Role) -> tuple[str, str]:
    """An account in that workspace at that role. Returns (email, user_id)."""
    email = f"{role.value}-{uuid.uuid4().hex[:8]}@pwreset.test"
    user_id, _ = ensure_account(email, role=role, tenant_slug=workspace)
    return email, user_id


def _can_sign_in(email: str, password: str) -> bool:
    """Whether this PASSWORD is accepted, through the real login path.

    MFA IS MANDATORY, so a correct password no longer opens a session -- it
    opens a challenge. This module is about passwords, and every caller is
    asking "did the password change?", so the signal is whether the password
    step got as far as the second factor.

    The two outcomes are far apart and that is what makes this safe: a WRONG
    password re-renders the sign-in page with 401, a RIGHT one redirects to
    `/login/mfa`. A version of this helper that still looked for a session
    cookie would report every correct password as wrong, and several assertions
    in this module would then pass for entirely the wrong reason.
    """
    from fastapi.testclient import TestClient

    from ramos.api.app import app
    from ramos.config import settings

    with TestClient(app) as client:
        response = client.post(
            "/login",
            data={"email": email, "password": password},
            follow_redirects=False,
        )
        accepted = (
            response.status_code == 303
            and response.headers.get("location") == "/login/mfa"
        )
        # And the password step must never have produced a session on its own.
        assert not client.cookies.get(settings.security.cookie_name), (
            "the password step issued a session cookie; MFA is not being enforced"
        )
        return accepted


# ================================================== the policy, without HTTP


def test_the_permission_is_required():
    """Anonymous callers never reach the policy at all -- the middleware refuses
    an unauthenticated request first -- but a principal without `USER_MANAGE`
    is refused here, which is the layer that does not depend on routing."""
    for role in (Role.VIEWER, Role.MEMBER):
        verdict = can_reset_password(principal(role), "somebody", current_role=Role.VIEWER)
        assert not verdict.allowed
        assert verdict.code == "missing_permission"


def test_an_admin_cannot_reset_an_owners_password():
    """THE ONE THAT MATTERS. A reset is a complete account takeover, so this is
    escalation by credential -- and unlike a demotion, nothing in the audit
    trail would say a role had changed."""
    verdict = can_reset_password(
        principal(Role.ADMIN), "the-owner", current_role=Role.OWNER
    )
    assert not verdict.allowed
    assert verdict.code == "role_escalation"


@pytest.mark.parametrize("target", [Role.VIEWER, Role.MEMBER, Role.ADMIN])
def test_an_admin_may_reset_a_peer_and_below(target):
    """The fix must not forbid the ordinary case it exists for."""
    assert can_reset_password(
        principal(Role.ADMIN), "somebody", current_role=target
    ).allowed


def test_an_owner_may_reset_another_owner():
    assert can_reset_password(
        principal(Role.OWNER), "peer", current_role=Role.OWNER
    ).allowed


def test_nobody_resets_their_own_password_here():
    """Not an oversight. See the module docstring: `/account/password` asks for
    the current password, and that is what protects a hijacked session."""
    verdict = can_reset_password(
        principal(Role.OWNER, user_id="me"), "me", current_role=Role.OWNER
    )
    assert not verdict.allowed
    assert verdict.code == "self_demotion"


# ============================================== the route, end to end


def test_an_authorized_reset_replaces_the_password(workspace):
    """Old password stops working, new one starts, in one request."""
    target_email, target_id = _member(workspace, Role.VIEWER)
    assert _can_sign_in(target_email, TEST_PASSWORD), "fixture account cannot sign in"

    with signed_in(f"owner-{uuid.uuid4().hex[:8]}@pwreset.test",
                   role=Role.OWNER, tenant_slug=workspace) as admin:
        response = post(
            admin,
            "/admin/users/password",
            {"user": target_id, "password": NEW_PASSWORD},
            token_from="/admin/users",
        )
        assert response.status_code == 303, response.text[:300]
        assert "error=" not in response.headers["location"], response.headers["location"]

    assert not _can_sign_in(target_email, TEST_PASSWORD), "the old password still works"
    assert _can_sign_in(target_email, NEW_PASSWORD), "the new password does not work"


def test_the_reset_revokes_every_existing_session(workspace):
    """A password that no longer works while the old session still does is not a
    reset; it is a locked-out user and an attacker who is still signed in."""
    target_email, target_id = _member(workspace, Role.MEMBER)

    with signed_in(target_email, tenant_slug=workspace) as victim:
        assert victim.get("/models", follow_redirects=False).status_code == 200

        with signed_in(f"owner-{uuid.uuid4().hex[:8]}@pwreset.test",
                       role=Role.OWNER, tenant_slug=workspace) as admin:
            post(
                admin,
                "/admin/users/password",
                {"user": target_id, "password": NEW_PASSWORD},
                token_from="/admin/users",
            )

        # The same cookie, one request later.
        after = victim.get("/models", follow_redirects=False)
        assert after.status_code == 303, "the old session survived the reset"
        assert "/login" in after.headers.get("location", "")


@pytest.mark.parametrize("actor_role", [Role.VIEWER, Role.MEMBER])
def test_neither_job_title_can_reset_anybody(workspace, actor_role):
    """Advisor and Portfolio Manager, in the firm's own words."""
    _target_email, target_id = _member(workspace, Role.VIEWER)
    actor_email, _ = _member(workspace, actor_role)

    with signed_in(actor_email, tenant_slug=workspace) as client:
        response = client.post(
            "/admin/users/password",
            data={"user": target_id, "password": NEW_PASSWORD,
                  "csrf_token": client.headers.get("x-csrf-token", "")},
            follow_redirects=False,
        )
        assert response.status_code in (303, 403, 404), response.status_code
        assert "/admin/users" not in response.headers.get("location", ""), (
            "the refusal redirected to the admin screen, which suggests it ran"
        )

    assert _can_sign_in(_target_email, TEST_PASSWORD), "the password was changed"


def test_an_anonymous_caller_is_refused(workspace):
    from fastapi.testclient import TestClient

    from ramos.api.app import app

    _target_email, target_id = _member(workspace, Role.VIEWER)
    with TestClient(app) as client:
        response = client.post(
            "/admin/users/password",
            data={"user": target_id, "password": NEW_PASSWORD},
            follow_redirects=False,
        )
        assert response.status_code in (303, 401, 403), response.status_code
        assert "/admin/users" not in response.headers.get("location", "")

    assert _can_sign_in(_target_email, TEST_PASSWORD), "an anonymous reset succeeded"


def test_an_admin_is_refused_an_owner_over_http(workspace):
    """The policy test above, through the route, because a route that forgot to
    ask the policy would pass the policy test."""
    owner_email, owner_id = _member(workspace, Role.OWNER)
    admin_email, _ = _member(workspace, Role.ADMIN)

    with signed_in(admin_email, tenant_slug=workspace) as admin:
        response = post(
            admin,
            "/admin/users/password",
            {"user": owner_id, "password": NEW_PASSWORD},
            token_from="/admin/users",
        )
        assert response.status_code == 303
        assert "error=" in response.headers["location"]

    assert _can_sign_in(owner_email, TEST_PASSWORD), "an admin reset an owner"


# ==================================== the credential never leaves the request


def test_no_plaintext_or_hash_reaches_the_audit_trail(workspace):
    """Who, whom, where, when -- and nothing else.

    Checked against the stored row rather than against the code that writes it,
    because the failure this guards is a future `detail={"password": ...}` added
    "for support", and the row is where that would show up.
    """
    target_email, target_id = _member(workspace, Role.VIEWER)

    with unscoped_session() as conn:
        before = pstore.password_hash_for(conn, target_id)

    with signed_in(f"owner-{uuid.uuid4().hex[:8]}@pwreset.test",
                   role=Role.OWNER, tenant_slug=workspace) as admin:
        post(
            admin,
            "/admin/users/password",
            {"user": target_id, "password": NEW_PASSWORD},
            token_from="/admin/users",
        )

    with unscoped_session() as conn:
        after = pstore.password_hash_for(conn, target_id)
        rows = conn.execute(
            """
            SELECT action, result, resource_id::text, detail::text, occurred_at
              FROM audit_event
             WHERE action = 'user.password.reset' AND resource_id = %s
             ORDER BY occurred_at DESC LIMIT 5
            """,
            (target_id,),
        ).fetchall()

    assert rows, "the reset wrote no audit row"
    action, result, resource_id, detail, occurred_at = rows[0]
    assert result == "allowed"
    assert resource_id == target_id, "the audit row does not name the target"
    assert occurred_at is not None

    assert NEW_PASSWORD not in detail, "the plaintext password is in the audit trail"
    assert after not in detail, "the password hash is in the audit trail"
    assert before not in detail
    assert "argon2" not in detail.lower(), "something hash-shaped is in the audit trail"
    # Not even a length or a prefix, which is the "harmless" version of this.
    assert str(len(NEW_PASSWORD)) not in detail
    assert NEW_PASSWORD[:4] not in detail

    assert after != before, "the stored hash did not change"


def test_a_rejected_password_is_not_echoed_back(workspace):
    """The one place a well-meaning "keep the input" leaks a credential.

    `_back` puts what it is given into the redirect URL, and a URL travels
    through every proxy log, browser history and referrer between here and the
    screen. So the weak-password refusal deliberately keeps nothing.
    """
    _target_email, target_id = _member(workspace, Role.VIEWER)
    # Deliberately a string that appears nowhere in the policy's own refusal.
    # The first version used "short", which the message itself contains -- so
    # the test failed on the explanation rather than on a leak, which is a test
    # that would have been "fixed" by weakening the assertion.
    weak = "a1b2c3"

    with signed_in(f"owner-{uuid.uuid4().hex[:8]}@pwreset.test",
                   role=Role.OWNER, tenant_slug=workspace) as admin:
        response = post(
            admin,
            "/admin/users/password",
            {"user": target_id, "password": weak},
            token_from="/admin/users",
        )
        assert response.status_code == 303
        location = response.headers["location"]
        assert "error=" in location
        assert weak not in location, "the rejected password is in the redirect URL"

    assert _can_sign_in(_target_email, TEST_PASSWORD), "a weak password was accepted"


def test_the_screen_never_renders_a_password_or_a_hash(workspace):
    """A reset must not leave the credential on the page it returns to."""
    target_email, target_id = _member(workspace, Role.VIEWER)

    with signed_in(f"owner-{uuid.uuid4().hex[:8]}@pwreset.test",
                   role=Role.OWNER, tenant_slug=workspace) as admin:
        post(
            admin,
            "/admin/users/password",
            {"user": target_id, "password": NEW_PASSWORD},
            token_from="/admin/users",
        )
        body = admin.get("/admin/users").text

    assert NEW_PASSWORD not in body
    assert "$argon2" not in body
    assert target_email in body, "the screen did not render the account at all"


# ===================================== the system stays closed around it


def test_the_reset_route_is_classified_like_every_other_account_action():
    rule = ACCESS[("POST", "/admin/users/password")]
    assert rule.access is Access.PERMISSION
    assert rule.permission is Permission.USER_MANAGE
    assert rule.csrf, "a password reset without a CSRF token is a cross-site takeover"
    assert not rule.api_key, "a password reset must not be reachable with an API key"


def test_adding_recovery_introduced_no_self_service_route():
    """The anonymous surface is unchanged by this feature.

    A Forgot Password flow would have to be anonymous -- the person cannot sign
    in -- so if one is ever added, it appears here first. `test_no_self_registration`
    owns the same assertion for account creation; this is the recovery half.
    """
    public = {route for route, rule in ACCESS.items() if rule.access is Access.PUBLIC}
    assert public == {
        ("GET", "/login"),
        ("POST", "/login"),
        # The second factor. Neither route can create, enable or recover an
        # account: they verify a code for an account the password step already
        # resolved, which is the property this module is guarding.
        ("GET", "/login/mfa"),
        ("POST", "/login/mfa"),
        ("GET", "/api/health"),
        ("GET", "/api/v1"),
    }, "a route reachable without signing in was added"

    recovery_words = ("forgot", "reset-password", "recover", "password-reset")
    offenders = [
        f"{m} {p}"
        for (m, p) in ACCESS
        if any(word in p.lower() for word in recovery_words)
    ]
    assert offenders == [], f"a self-service recovery route appeared: {offenders}"


def test_bootstrap_is_no_longer_the_routine_recovery_path():
    """`jobs.bootstrap` still exists and is still the last resort -- it needs a
    shell on the host -- but it is not what an operator reaches for now.

    Asserted on the screen, because the place that used to send people to the
    host is the hint under the password field.
    """
    from pathlib import Path

    admin = (
        Path(__file__).resolve().parents[1] / "src" / "ramos" / "api" / "admin.py"
    ).read_text(encoding="utf-8")
    assert "/admin/users/password" in admin
    assert "Reset password" in admin


# ============================== regressions for the review findings


def test_the_plaintext_is_cleared_before_anything_can_log_a_traceback():
    """REGRESSION, and the finding corrected a claim this code used to make.

    The old comment said `log.exception` was safe "because `password` is not in
    any frame this traceback can reach". False: `password` is a parameter of
    the handler, Python does not clear a live local, and the `except` block
    shares that frame. Nothing leaks into the log *text* today -- `Logger.exception`
    does not print locals -- but the first crash reporter anybody wires in
    captures frame locals by default, and Sentry's logging integration is a
    routine addition to a module that already calls `log.exception` expecting
    it to be seen.

    Two independent reviewers found this in the same pass, which is the sort of
    agreement worth pinning rather than arguing with.
    """
    import inspect

    from ramos.api import admin

    for handler in (admin.reset_password, admin.create_account):
        source = inspect.getsource(handler)
        assert 'password = ""' in source, (
            f"{handler.__name__} never clears the plaintext, so it stays a live "
            "local in the frame `log.exception` is called from"
        )
        # In a `finally`, so it happens on the rejection path too -- a weak
        # password is still a password somebody typed.
        assert "finally:" in source, f"{handler.__name__} clears it only on success"


def test_authorization_happens_before_the_password_is_hashed():
    """REGRESSION: ~40ms of Argon2id was spent before discovering the caller was
    not allowed -- a CPU amplification any USER_MANAGE holder could trigger in a
    loop against a single-process deployment with no worker queue."""
    import inspect

    source = inspect.getsource(
        __import__("ramos.api.admin", fromlist=["x"]).reset_password
    )
    body = source[source.index('"""', source.index('"""') + 3) + 3:]
    check = body.index("can_reset_password(")
    hash_call = body.index("credentials.hash_password(")
    assert check < hash_call, (
        "the password is hashed before the caller is authorized"
    )


def test_the_role_is_locked_for_the_decision_it_authorizes():
    """REGRESSION: a TOCTOU between reading the target's role and writing.

    Postgres defaults to READ COMMITTED. Admin A checks that VIEWER X does not
    outrank them; Owner B promotes X to OWNER and commits; A's write lands
    anyway, on a grant that was true a moment ago -- and an admin has reset an
    owner's password. Narrow, and exactly the door `outranks` exists to close.
    """
    import inspect

    from ramos.api import admin

    for handler in (admin.reset_password, admin.set_role, admin.set_status):
        source = inspect.getsource(handler)
        assert "for_update=True" in source, (
            f"{handler.__name__} authorizes on a role it did not lock"
        )


def test_locking_is_confined_to_the_mutating_paths():
    """`FOR UPDATE` on the request-path lookup would take a row lock on every
    authenticated request in the application."""
    import inspect

    from ramos.db import platform as pstore

    source = inspect.getsource(pstore.membership)
    assert "for_update: bool = False" in source, "locking became the default"
    # `OF m` matters: the statement joins `tenant`, and a bare FOR UPDATE would
    # lock the tenant row too -- serialising every administrative action in the
    # workspace against every other one.
    assert "FOR UPDATE OF m" in source
