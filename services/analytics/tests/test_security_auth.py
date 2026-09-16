"""Authentication, sessions, CSRF and the route inventory.

The first of three security suites. This one covers what §86 calls the
authentication block plus §28's inventory requirement; `test_security_tenancy.py`
covers isolation and roles, and `test_security_adversarial.py` covers §87.

Every test here goes through the real HTTP stack — the real middleware, the real
login route, the real cookie. There is deliberately no way to install a principal
directly, because a test-only path into the application is a second authentication
mechanism, and a second one gets secured once.
"""

from __future__ import annotations

import re
import time

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")

from fastapi.testclient import TestClient  # noqa: E402

from ramos.api.app import app  # noqa: E402
from ramos.config import settings  # noqa: E402
from ramos.db import platform as pstore  # noqa: E402
from ramos.db.engine import unscoped_session  # noqa: E402
from ramos.platform import credentials  # noqa: E402
from ramos.platform.routes import ACCESS, Access, access_for  # noqa: E402
from ramos.platform.types import MembershipStatus, Role  # noqa: E402
from tests.authenticated import (  # noqa: E402
    TEST_PASSWORD,
    csrf,
    ensure_account,
    needs_db,
    sign_in,
    signed_in,
    unique_tenant,
)

pytestmark = needs_db

OWNER = "sec-owner@ramos.test"


@pytest.fixture(scope="module")
def owner():
    ensure_account(OWNER, role=Role.OWNER)
    return OWNER


@pytest.fixture(autouse=True)
def _clean_throttle():
    """Start each test with no failure history.

    Several tests here deliberately fail to sign in, and the throttle is real —
    so without this the suite throttles itself and every later test reads as a
    broken login. Clearing the record is the same operation a successful sign-in
    performs.
    """
    with unscoped_session() as conn:
        conn.execute("DELETE FROM login_attempt WHERE succeeded = false")
    yield


# ============================================================ the route inventory


def _served_routes() -> set[tuple[str, str]]:
    """Every (method, path template) the application actually serves."""
    served: set[tuple[str, str]] = set()

    def walk(routes) -> None:
        for route in routes:
            inner = getattr(route, "original_router", None)
            if inner is not None:
                walk(inner.routes)
                continue
            methods = getattr(route, "methods", None)
            path = getattr(route, "path", None)
            if not methods or path is None:
                continue
            for method in set(methods) - {"HEAD", "OPTIONS"}:
                served.add((method, path))

    walk(app.routes)
    return served


def test_every_route_the_application_serves_is_classified():
    """The §28 requirement, as a failing test rather than a convention.

    A route added without a decision about who may reach it fails here. The
    middleware also refuses it at runtime — it is classified `None` and `None`
    means deny — but a 500 in production is a worse way to find out than a red
    test.
    """
    unclassified = sorted(
        f"{method} {path}"
        for method, path in _served_routes()
        if access_for(method, path) is None
    )
    assert not unclassified, (
        "these routes are not in platform.routes.ACCESS:\n  "
        + "\n  ".join(unclassified)
    )


def test_the_inventory_describes_no_route_that_does_not_exist():
    """The other direction: an entry left behind after a route was removed.

    A stale entry is not a vulnerability, but it is a security document that has
    stopped describing the system, which is how a review comes to the wrong
    conclusion.
    """
    served = _served_routes()
    # The OpenAPI explorer's routes exist only when `RAMOS_EXPOSE_DOCS` is on.
    # Their entries stay in the inventory either way, because they describe what
    # those routes require *if* a deployment publishes them — which is exactly
    # the question the inventory exists to answer.
    optional = {
        ("GET", "/docs"),
        ("GET", "/docs/oauth2-redirect"),
        ("GET", "/redoc"),
        ("GET", "/openapi.json"),
    }
    stale = sorted(
        f"{m} {p}"
        for (m, p) in ACCESS
        if (m, p) not in served and (m, p) not in optional
    )
    assert not stale, "these entries no longer match a route:\n  " + "\n  ".join(stale)


def test_almost_nothing_is_public():
    """Anonymous access is a short, deliberate list."""
    public = sorted(
        f"{m} {p}" for (m, p), rule in ACCESS.items() if rule.access is Access.PUBLIC
    )
    assert public == [
        "GET /api/health",
        "GET /api/v1",
        "GET /login",
        # THE SECOND-FACTOR SCREENS ARE PUBLIC FOR THE SAME REASON /login IS:
        # there is no session yet. What stands in for one is the challenge
        # cookie, and `resolve_session` cannot promote a challenge to a
        # Principal because it does not read that table -- so "public" here
        # means "no session required", not "no proof required".
        "GET /login/mfa",
        "POST /login",
        "POST /login/mfa",
    ], f"the anonymous surface changed: {public}"


# The "which routes may skip CSRF" check lives in `test_security_review.py`, as an
# explicit allowlist. The version that used to be here accepted any route carrying
# a `note`, and a route whose note merely described its side effects — the security
# onboarding endpoint — passed it with no token at all. A test that can be satisfied
# by writing a sentence is not a test.


# ==================================================================== anonymous


def test_an_anonymous_browser_is_sent_to_sign_in():
    with TestClient(app) as client:
        for path in ("/", "/portfolios", "/analytics", "/reports", "/admin/users"):
            response = client.get(path, follow_redirects=False)
            assert response.status_code == 303, path
            assert response.headers["location"].startswith("/login?next=")


def test_an_anonymous_api_call_is_401_not_a_redirect():
    with TestClient(app) as client:
        for path in ("/api/portfolios", "/api/snapshots", "/api/v1/portfolios"):
            response = client.get(path, follow_redirects=False)
            assert response.status_code == 401, path


def test_the_public_surfaces_answer_without_a_session():
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/login").status_code == 200
        assert client.get("/static/css/base.css").status_code == 200
        assert client.get("/api/v1").status_code == 200


def test_the_health_probe_reveals_no_infrastructure():
    """A liveness endpoint is anonymous, so it must not describe the deployment."""
    with TestClient(app) as client:
        body = client.get("/api/health").json()
    text = str(body).lower()
    for leak in ("password", "postgresql://", "localhost", "5432", "traceback"):
        assert leak not in text, f"/api/health leaks {leak!r}"


def test_the_api_explorer_is_not_anonymous():
    with TestClient(app) as client:
        for path in ("/docs", "/redoc", "/openapi.json"):
            response = client.get(path, follow_redirects=False)
            assert response.status_code in (303, 404), path


# ================================================================= signing in


def test_a_valid_credential_alone_does_NOT_open_a_session(owner):
    """THE CONTRACT THIS TEST USED TO ASSERT IS NOW DELIBERATELY FALSE.

    It read "a valid credential opens a session", and until multi-factor
    authentication became mandatory that was the whole of signing in. An
    attacker holding a stolen password got a complete, fully authorised
    session.

    Now a correct password produces a CHALLENGE and nothing else: no session
    cookie, and every route still refused. The test is inverted rather than
    deleted, because the old sentence is exactly the property somebody might
    reintroduce by accident.
    """
    with TestClient(app) as client:
        response = client.post(
            "/login",
            data={"email": owner, "password": TEST_PASSWORD},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/login/mfa"
        assert not client.cookies.get(settings.security.cookie_name), (
            "the password step issued a session cookie"
        )
        # And the application is still shut.
        assert client.get("/portfolios", follow_redirects=False).status_code == 303


def test_a_valid_credential_AND_a_code_opens_a_session(owner):
    """The other half: the second factor completes what the password started."""
    with TestClient(app) as client:
        sign_in(client, owner)
        assert client.cookies.get(settings.security.cookie_name)
        assert client.get("/portfolios").status_code == 200


def test_a_wrong_password_and_an_unknown_address_are_indistinguishable(owner):
    """The account-enumeration defence, in both channels a caller can observe."""
    with TestClient(app) as client:
        wrong = client.post(
            "/login", data={"email": owner, "password": "not-the-password"}
        )
        unknown = client.post(
            "/login",
            data={"email": "nobody-at-all@ramos.test", "password": "not-the-password"},
        )
    assert wrong.status_code == unknown.status_code == 401
    assert "incorrect" in wrong.text.lower()
    assert "incorrect" in unknown.text.lower()
    # And neither says which half was wrong.
    for text in (wrong.text.lower(), unknown.text.lower()):
        assert "no such" not in text
        assert "not found" not in text


def test_an_unknown_address_costs_the_same_time_as_a_wrong_password(owner):
    """Timing, not only wording.

    An early return for a missing account makes the login form a stopwatch oracle:
    the attacker learns which addresses exist without ever seeing a different
    message. `verify_password` burns an equivalent Argon2 verification against a
    dummy hash, and this is what proves it still does.
    """

    def elapsed(email: str) -> float:
        with TestClient(app) as client:
            start = time.perf_counter()
            client.post("/login", data={"email": email, "password": "wrong-password-x"})
            return time.perf_counter() - start

    known = min(elapsed(owner) for _ in range(3))
    unknown = min(elapsed("definitely-not-here@ramos.test") for _ in range(3))
    # Generous: the assertion that matters is that the unknown address is not an
    # order of magnitude faster, which is what an early return looks like.
    assert unknown > known * 0.4, (
        f"unknown address answered in {unknown * 1000:.0f} ms against "
        f"{known * 1000:.0f} ms for a known one — an enumeration oracle"
    )


def test_a_disabled_account_cannot_sign_in():
    email = "sec-disabled@ramos.test"
    ensure_account(email, role=Role.MEMBER)
    with unscoped_session() as conn:
        user = pstore.user_by_email(conn, email)
        pstore.set_user_enabled(conn, user.id, False)
    try:
        with TestClient(app) as client:
            response = client.post(
                "/login", data={"email": email, "password": TEST_PASSWORD}
            )
            assert response.status_code == 401
            assert "incorrect" in response.text.lower()
    finally:
        with unscoped_session() as conn:
            pstore.set_user_enabled(conn, user.id, True)


def test_disabling_an_account_ends_its_live_session():
    """Revocation binds now, not whenever the session happens to lapse."""
    email = "sec-revoked@ramos.test"
    ensure_account(email, role=Role.MEMBER)
    with TestClient(app) as client:
        client.post("/login", data={"email": email, "password": TEST_PASSWORD})
        assert client.get("/portfolios").status_code == 200

        with unscoped_session() as conn:
            user = pstore.user_by_email(conn, email)
            pstore.set_user_enabled(conn, user.id, False)
        try:
            response = client.get("/portfolios", follow_redirects=False)
            assert response.status_code == 303, "a disabled account kept working"
        finally:
            with unscoped_session() as conn:
                pstore.set_user_enabled(conn, user.id, True)


def test_an_account_with_no_password_cannot_sign_in():
    """A credential-less row is an ownership anchor, not a login."""
    email = "sec-nopassword@ramos.test"
    with unscoped_session() as conn:
        existing = pstore.user_by_email(conn, email)
        if existing is None:
            pstore.create_user(conn, email=email, name="No password", password_hash=None)
    with TestClient(app) as client:
        response = client.post("/login", data={"email": email, "password": "anything-at-all"})
        assert response.status_code == 401


# ================================================================== sessions


def test_the_session_identifier_is_new_after_signing_in(owner):
    """Session fixation: a token held before authentication is not the one after.

    Asserted on the `Set-Cookie` the server sent rather than on the client's cookie
    jar. Whether a jar replaces a value that was set by hand is the client
    library's business; what the server issues is this application's.
    """
    with TestClient(app) as client:
        client.get("/login")
        planted = "attacker-chosen-session-value"
        client.cookies.set(settings.security.cookie_name, planted)
        response = client.post(
            "/login",
            data={"email": owner, "password": TEST_PASSWORD},
            follow_redirects=False,
        )
        header = response.headers.get("set-cookie", "")
        assert settings.security.cookie_name in header, "no new session was issued"
        assert planted not in header, "the pre-authentication value was adopted"

    # And the planted value authenticates nobody afterwards.
    with TestClient(app) as replay:
        replay.cookies.set(settings.security.cookie_name, planted)
        assert replay.get("/", follow_redirects=False).status_code == 303


def test_a_planted_session_value_authenticates_nobody(owner):
    with TestClient(app) as client:
        client.cookies.set(settings.security.cookie_name, "not-a-real-token")
        assert client.get("/", follow_redirects=False).status_code == 303


def test_logout_invalidates_the_session_on_the_server(owner):
    """Not merely the cookie: a copy of the token taken beforehand must also die."""
    with TestClient(app) as client:
        sign_in(client, owner)
        stolen = client.cookies.get(settings.security.cookie_name)
        client.post("/logout", data={"csrf_token": csrf(client)}, follow_redirects=False)

    with TestClient(app) as replay:
        replay.cookies.set(settings.security.cookie_name, stolen)
        assert replay.get("/", follow_redirects=False).status_code == 303


def test_an_expired_session_is_refused(owner):
    with TestClient(app) as client:
        sign_in(client, owner)
        token = client.cookies.get(settings.security.cookie_name)
        with unscoped_session() as conn:
            conn.execute(
                "UPDATE user_session SET expires_at = now() - interval '1 hour' "
                "WHERE token_hash = %s",
                (credentials.session_token_hash(token),),
            )
        assert client.get("/", follow_redirects=False).status_code == 303


def test_an_idle_session_is_refused(owner):
    """The other half of expiry: used recently enough, not merely young enough."""
    with TestClient(app) as client:
        sign_in(client, owner)
        token = client.cookies.get(settings.security.cookie_name)
        with unscoped_session() as conn:
            conn.execute(
                "UPDATE user_session SET last_seen_at = now() - interval '400 minutes' "
                "WHERE token_hash = %s",
                (credentials.session_token_hash(token),),
            )
        assert client.get("/", follow_redirects=False).status_code == 303


def test_the_session_cookie_is_configured_defensively(owner):
    with TestClient(app) as client:
        response = client.post(
            "/login",
            data={"email": owner, "password": TEST_PASSWORD},
            follow_redirects=False,
        )
    header = response.headers.get("set-cookie", "")
    assert "HttpOnly" in header, "the session cookie is readable by scripts"
    assert "SameSite" in header
    assert "Path=/" in header
    if settings.security.cookie_secure:
        assert "Secure" in header


def test_only_the_hash_of_a_session_token_is_stored(owner):
    with TestClient(app) as client:
        sign_in(client, owner)
        token = client.cookies.get(settings.security.cookie_name)
    with unscoped_session() as conn:
        found = conn.execute(
            "SELECT count(*) FROM user_session WHERE token_hash = %s", (token,)
        ).fetchone()[0]
        hashed = conn.execute(
            "SELECT count(*) FROM user_session WHERE token_hash = %s",
            (credentials.session_token_hash(token),),
        ).fetchone()[0]
    assert found == 0, "the raw session token is in the database"
    assert hashed == 1


# ====================================================================== CSRF


def test_a_state_change_without_a_token_is_refused(owner):
    with signed_in(owner) as client:
        del client.headers["x-csrf-token"]
        response = client.post("/monitoring/rules", data={"portfolio": "x"})
        assert response.status_code == 403
        assert "csrf" in response.text.lower()


def test_a_state_change_with_a_wrong_token_is_refused(owner):
    with signed_in(owner) as client:
        del client.headers["x-csrf-token"]
        response = client.post(
            "/monitoring/rules", data={"portfolio": "x", "csrf_token": "0" * 64}
        )
        assert response.status_code == 403


def test_a_token_from_another_session_is_refused(owner):
    """The token is bound to one session, so it cannot be lifted into another."""
    ensure_account("sec-other@ramos.test", role=Role.OWNER)
    with signed_in(owner) as first, signed_in("sec-other@ramos.test") as second:
        borrowed = csrf(second)
        del first.headers["x-csrf-token"]
        response = first.post(
            "/monitoring/rules", data={"portfolio": "x", "csrf_token": borrowed}
        )
        assert response.status_code == 403


def test_a_valid_token_passes(owner):
    with signed_in(owner) as client:
        response = client.post(
            "/monitoring/rules",
            data={"portfolio": "x", "csrf_token": csrf(client)},
            follow_redirects=False,
        )
        assert response.status_code != 403


def test_every_rendered_form_carries_a_token(owner):
    """The injection in `design.page` covers every form on the page, chrome included.

    The twelve legacy paths below are screens written before Phase 8, and they were
    the whole of this sweep for a while. That made it a test of the screen *body*
    rather than of the page: the topbar's data-refresh control renders only inside
    a model workspace, so no path here could contain it, and it shipped with no
    token and was refused. The workspace path is appended for exactly that reason —
    a form in the shell is the one whose author is least likely to have read
    `with_csrf`.
    """
    with signed_in(owner) as client:
        paths = [
            "/portfolios/new",
            "/import",
            "/reports",
            "/monitoring",
            "/transition",
            "/alignment",
            "/settings",
            "/admin/users",
            "/admin/keys",
            "/options",
            "/strategies",
        ]
        # And one workspace path, which is the only place the chrome renders a
        # posting form. Skipped rather than failed when the database holds no
        # model, so this stays runnable on an empty one.
        models = client.get("/api/portfolios")
        if models.status_code == 200 and models.json():
            paths.append(f"/models/{models.json()[0]['id']}")
            paths.append(f"/models/{models.json()[0]['id']}/stats")

        for path in paths:
            body = client.get(path).text
            forms = re.findall(
                r'<form[^>]*method="post"[^>]*>(.*?)</form>', body, re.S | re.I
            )
            missing = [f for f in forms if "csrf_token" not in f]
            assert not missing, f"{path} renders {len(missing)} form(s) with no token"


def test_the_sign_in_form_needs_no_token():
    """There is no session yet for a token to be bound to, and the inventory says so."""
    rule = access_for("POST", "/login")
    assert rule is not None and rule.csrf is False
    assert rule.note, "an exception to CSRF must be justified in the inventory"


# ============================================================= security headers


def test_every_response_carries_the_security_headers(owner):
    with signed_in(owner) as client:
        response = client.get("/")
    for header in (
        "content-security-policy",
        "x-content-type-options",
        "referrer-policy",
        "x-frame-options",
    ):
        assert response.headers.get(header), f"{header} is missing"
    csp = response.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in csp
    assert "object-src 'none'" in csp
    assert "script-src 'self'" in csp, "the CSP permits inline script"


def test_a_request_carries_an_identifier_for_the_log(owner):
    with signed_in(owner) as client:
        response = client.get("/")
    assert re.fullmatch(r"[0-9a-f]{16}", response.headers.get("x-request-id", ""))


# =============================================================== the credential


def test_a_password_is_stored_only_as_an_argon2_hash():
    email = "sec-hash@ramos.test"
    ensure_account(email, role=Role.VIEWER)
    with unscoped_session() as conn:
        user = pstore.user_by_email(conn, email)
        stored = pstore.password_hash_for(conn, user.id)
    assert stored.startswith("$argon2id$"), stored[:20]
    assert TEST_PASSWORD not in stored
    assert credentials.verify_password(stored, TEST_PASSWORD)
    assert not credentials.verify_password(stored, TEST_PASSWORD + "x")


def test_two_identical_passwords_hash_differently():
    """Per-hash salting, which the library does and this asserts it still does."""
    first = credentials.hash_password("the same password twice")
    second = credentials.hash_password("the same password twice")
    assert first != second
    assert credentials.verify_password(first, "the same password twice")
    assert credentials.verify_password(second, "the same password twice")


def test_a_short_password_is_refused_before_it_is_hashed():
    with pytest.raises(credentials.WeakPassword):
        credentials.hash_password("short")


def test_no_screen_ever_renders_a_hash(owner):
    with signed_in(owner) as client:
        for path in ("/admin/users", "/settings", "/admin/keys"):
            assert "$argon2" not in client.get(path).text, path


# =============================================================== the login throttle


def test_repeated_failures_are_throttled_then_recover():
    """Bounded backoff, not a lockout an attacker can weaponise (§12)."""
    email = "sec-throttle@ramos.test"
    ensure_account(email, role=Role.VIEWER)
    with unscoped_session() as conn:
        pstore.clear_attempts(conn, email=email)

    limit = settings.security.login_max_attempts
    with TestClient(app) as client:
        for _ in range(limit + 1):
            client.post("/login", data={"email": email, "password": "wrong"})
        throttled = client.post("/login", data={"email": email, "password": TEST_PASSWORD})
        assert throttled.status_code == 401
        assert "too many" in throttled.text.lower()

    # The correct password works again once the record is cleared, which is what
    # makes this backoff rather than a permanent lock.
    with unscoped_session() as conn:
        pstore.clear_attempts(conn, email=email)
    with TestClient(app) as client:
        response = client.post(
            "/login",
            data={"email": email, "password": TEST_PASSWORD},
            follow_redirects=False,
        )
        assert response.status_code == 303


# ============================================================ changing a password


def test_changing_a_password_requires_the_old_one_and_ends_other_sessions():
    email = "sec-change@ramos.test"
    ensure_account(email, role=Role.MEMBER)

    with signed_in(email) as elsewhere, signed_in(email) as here:
        assert elsewhere.get("/portfolios").status_code == 200

        refused = here.post(
            "/account/password",
            data={
                "current_password": "wrong",
                "new_password": "a-brand-new-password-1",
                "confirm_password": "a-brand-new-password-1",
                "csrf_token": csrf(here),
            },
            follow_redirects=False,
        )
        assert "pw=" in refused.headers["location"]

        changed = here.post(
            "/account/password",
            data={
                "current_password": TEST_PASSWORD,
                "new_password": "a-brand-new-password-1",
                "confirm_password": "a-brand-new-password-1",
                "csrf_token": csrf(here),
            },
            follow_redirects=False,
        )
        assert "pwok=" in changed.headers["location"]
        assert here.get("/portfolios").status_code == 200, "the changer was signed out"
        assert (
            elsewhere.get("/portfolios", follow_redirects=False).status_code == 303
        ), "another session survived a password change"

    ensure_account(email, role=Role.MEMBER)  # restore the suite password


# ==================================================================== bootstrap


def test_the_bootstrap_command_takes_no_password_on_the_command_line():
    """A password in argv is in the process list and the shell history."""
    from ramos.jobs import bootstrap

    source = __import__("inspect").getsource(bootstrap)
    assert "--password" not in source
    assert "getpass" in source


def test_no_default_credential_exists_in_the_source():
    """§6: nothing ships knowing a password."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1] / "src" / "ramos"
    offenders: list[str] = []
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8", errors="ignore").lower()
        for pattern in ('password="admin', "password='admin", 'password="changeme'):
            if pattern in text:
                offenders.append(str(path))
    assert not offenders, offenders
