"""A signed-in test client, and the fixtures the security tests build on.

Phase 8 changed what it means to request a screen. Before it, `TestClient(app).get("/risk")`
returned a page; after it, that same call returns a redirect to `/login`, which is
the entire point of the phase. So the suite needs a way in.

The way in is **the real one**. `signed_in()` posts to `/login` with a real
password and keeps the cookie the application sets, exactly as a browser would.
There is deliberately no test-only bypass — no header the middleware honours in
tests, no flag that installs a principal directly, no fixture that reaches past
the middleware to set a context variable. Every one of those would be a second
authentication path, and a second authentication path is a thing that has to be
secured twice and gets secured once.

The consequence is that a test which renders a screen now needs a database, and
several that used to run offline are marked `database` for that reason. That is
not a limitation of the harness; it is what an application with accounts is. A
screen cannot be authorized without somewhere to look the account up.
"""

from __future__ import annotations

import os
import re
import uuid
from contextlib import contextmanager
from typing import Iterator

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")

import pyotp
from fastapi.testclient import TestClient  # noqa: E402

from ramos.api.app import app  # noqa: E402
from ramos.config import settings  # noqa: E402
from ramos.db import platform as pstore  # noqa: E402
from ramos.db.engine import unscoped_session  # noqa: E402
from ramos.platform import credentials, mfa, secretbox  # noqa: E402
from ramos.platform.types import MembershipStatus, Role  # noqa: E402

#: A password used only by the suite. Long enough to satisfy the real policy,
#: because the tests exercise the real policy.
TEST_PASSWORD = "ramos-test-suite-password"

HAS_DB = bool(os.environ.get("DATABASE_URL"))
needs_db = pytest.mark.skipif(not HAS_DB, reason="DATABASE_URL is not set")


def ensure_account(
    email: str,
    *,
    role: Role | None = Role.OWNER,
    tenant_slug: str = "bootstrap",
    tenant_name: str | None = None,
    enabled: bool = True,
) -> tuple[str, str]:
    """Create (or update) an account and its membership. Returns (user_id, tenant_id).

    Idempotent, so a module-scoped fixture and a function-scoped one can both call
    it without fighting.
    """
    with unscoped_session() as conn:
        tenant = pstore.tenant_by_slug(conn, tenant_slug)
        if tenant is None:
            tenant = pstore.create_tenant(
                conn, slug=tenant_slug, name=tenant_name or tenant_slug.title()
            )
        user = pstore.user_by_email(conn, email)
        hashed = credentials.hash_password(TEST_PASSWORD)
        if user is None:
            user = pstore.create_user(
                conn, email=email, name=email.split("@")[0], password_hash=hashed
            )
        else:
            pstore.set_password(conn, user.id, hashed)
        pstore.set_user_enabled(conn, user.id, enabled)
        existing = pstore.membership(conn, user.id, tenant.id)
        # `role=None` means "leave whatever role they have". Without it, signing in
        # as a viewer re-granted them owner, because `signed_in` calls this helper
        # and its default is owner — which silently turned every role test green.
        wanted = role if role is not None else (existing.role if existing else Role.VIEWER)
        pstore.upsert_membership(
            conn,
            tenant_id=tenant.id,
            user_id=user.id,
            role=wanted,
            status=MembershipStatus.ACTIVE,
        )

        # An account asked for a *named* workspace gets that one and no other.
        #
        # This is not tidiness. `db.platform.memberships_for` orders by tenant
        # name and `pipeline.auth.login` takes the first, so a user holding both
        # `Bootstrap` and `Fresh-Export` signs into **Bootstrap** every time --
        # alphabetically first, deterministically wrong. Three test accounts had
        # picked up a stray `bootstrap` membership (an early draft called
        # `signed_in(email)` without a slug, and `ensure_account` is idempotent by
        # design so it never removed it), which meant those modules' books were
        # created in the *user's own workspace* while their own reads looked in
        # the workspace they thought they had. One of those books outlived its
        # module and broke twenty-five tests in two unrelated files.
        #
        # `bootstrap` itself is exempt: it is the default, most of the suite uses
        # it, and a caller who passes nothing is not asking for isolation.
        if tenant_slug != "bootstrap":
            conn.execute(
                """
                DELETE FROM tenant_membership
                 WHERE user_id = %s AND tenant_id <> %s
                """,
                (user.id, tenant.id),
            )
        return user.id, tenant.id


def unique_tenant(prefix: str = "t") -> str:
    """A fresh workspace slug, for isolation tests that need two of them."""
    return f"{prefix}-{uuid.uuid4().hex[:10]}"


def install_totp(email: str) -> str:
    """Give an account a known, ACTIVE authenticator and clear its replay state.

    WHY THE SUITE SEEDS THE FACTOR RATHER THAN ENROLLING THROUGH THE SCREENS.
    Enrolment is a three-request dance, and every one of the ~1,500 tests that
    signs in would pay for it. More importantly the replay guard would make the
    suite non-deterministic: `last_step` is advanced by each successful code, so
    two sign-ins for the same account inside one 30-second window would be
    refused -- correctly, and catastrophically for a test run.

    So this writes an active factor with a fresh secret and `last_step = NULL`
    immediately before each sign-in. The sign-in itself still goes through the
    real challenge: a real password post, a real `/login/mfa` submission, a real
    TOTP verified by the real code. Nothing is bypassed; only the enrolment
    ceremony is skipped, and `test_mfa.py` covers that end to end.
    """
    secret = mfa.new_secret()
    key = secretbox.load_key(settings.security.mfa_key)
    with unscoped_session() as conn:
        user = pstore.user_by_email(conn, email)
        assert user is not None, email
        conn.execute(
            """
            INSERT INTO user_mfa (user_id, status, secret, activated_at, last_step)
            VALUES (%s, 'active', %s, now(), NULL)
            ON CONFLICT (user_id) DO UPDATE
               SET secret = EXCLUDED.secret, status = 'active',
                   activated_at = now(), last_step = NULL
            """,
            (user.id, secretbox.seal(secret.encode(), key)),
        )
    return secret


def sign_in(client: TestClient, email: str) -> None:
    """Password, then the second factor, through the real routes.

    MFA IS MANDATORY, so this is now two posts rather than one. The password
    step yields a challenge and deliberately no session; the session appears
    only after a code is verified.
    """
    secret = install_totp(email)

    response = client.post(
        "/login",
        data={"email": email, "password": TEST_PASSWORD},
        follow_redirects=False,
    )
    assert response.status_code == 303, (
        f"sign-in for {email} returned {response.status_code}: {response.text[:400]}"
    )
    assert response.headers.get("location") == "/login/mfa", (
        f"password step did not route to the second factor: {response.headers}"
    )
    assert not client.cookies.get(settings.security.cookie_name), (
        "the password step issued a session cookie; MFA is not being enforced"
    )

    page = client.get("/login/mfa", follow_redirects=False)
    assert page.status_code == 200, f"mfa screen: {page.status_code} {page.text[:300]}"
    token = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert token, "no CSRF token on the MFA screen"

    done = client.post(
        "/login/mfa",
        data={"code": pyotp.TOTP(secret).now(), "csrf_token": token.group(1)},
        follow_redirects=False,
    )
    assert done.status_code == 303, (
        f"second factor for {email} returned {done.status_code}: {done.text[:400]}"
    )
    assert client.cookies.get(settings.security.cookie_name), "no session cookie set"


@contextmanager
def signed_in(
    email: str = "suite@ramos.test",
    *,
    role: Role | None = None,
    tenant_slug: str = "bootstrap",
    tenant_name: str | None = None,
) -> Iterator[TestClient]:
    """A client that has genuinely signed in, through the real login route.

    `role=None` — the default — leaves an existing membership alone, so a test that
    set somebody up as a viewer still gets a viewer. A brand-new account with no
    membership becomes an owner, which is what the ordinary fixtures want.
    """
    ensure_account(
        email,
        role=role if role is not None else _default_role(email, tenant_slug),
        tenant_slug=tenant_slug,
        tenant_name=tenant_name,
    )
    with TestClient(app) as client:
        sign_in(client, email)
        # A default CSRF header, so the many tests that post JSON do not each have
        # to fetch a token. It is the same token a form would carry and it goes
        # through the same check — this is a convenience, not an exemption, and a
        # test that wants to prove CSRF works overrides or omits it.
        client.headers["x-csrf-token"] = csrf(client)
        yield client


def _default_role(email: str, tenant_slug: str) -> Role:
    """Owner for a new account, unchanged for one that already has a membership."""
    with unscoped_session() as conn:
        tenant = pstore.tenant_by_slug(conn, tenant_slug)
        user = pstore.user_by_email(conn, email)
        if tenant is None or user is None:
            return Role.OWNER
        existing = pstore.membership(conn, user.id, tenant.id)
        return existing.role if existing else Role.OWNER


def csrf(client: TestClient, path: str = "/") -> str:
    """Pull a valid CSRF token out of a rendered page.

    Reads it the way a browser would — from the form the server rendered — rather
    than minting one, so a change that breaks token delivery breaks the tests that
    depend on posting.
    """
    import re

    body = client.get(path).text
    match = re.search(r'name="csrf_token" value="([a-f0-9]+)"', body)
    assert match, f"no CSRF token on {path}"
    return match.group(1)


def post(client: TestClient, path: str, data: dict, *, token_from: str = "/", **kw):
    """POST with a valid CSRF token, for tests about something other than CSRF."""
    payload = dict(data)
    payload.setdefault("csrf_token", csrf(client, token_from))
    return client.post(path, data=payload, follow_redirects=False, **kw)
