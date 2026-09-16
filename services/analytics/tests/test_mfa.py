"""Mandatory TOTP multi-factor authentication.

**The property this whole module exists to defend**, stated once so that every
test below can be read against it:

    An attacker holding a correct password must not receive a Ramos session.

Before this feature that was false by design -- `pipeline.auth.login` verified a
password and created a `user_session` row in the next statement. Now the password
step ends in a CHALLENGE, and the distinction that makes that safe is structural
rather than careful: a challenge lives in `mfa_challenge`, a table
`resolve_session` does not read, so it cannot become a `Principal` and therefore
authorises nothing anywhere in the application. No middleware change was needed
to enforce that, which is the point.

WHAT IS DELIBERATELY NOT TESTED HERE: that `pyotp` implements RFC 6238. It does,
it is the reason a library was used rather than six lines of `hmac`, and a test
of it would be a test of somebody else's code. What IS tested is every decision
this codebase made around it -- the skew window, the replay rule, the encryption
at rest, the pending/active boundary, and who may destroy a factor.
"""

from __future__ import annotations

import base64
import re
import uuid

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")

import pyotp
from authenticated import (
    TEST_PASSWORD,
    ensure_account,
    install_totp,
    needs_db,
    post,
    signed_in,
    unique_tenant,
)
from fastapi.testclient import TestClient

from ramos.api.app import app
from ramos.config import settings
from ramos.db import platform as pstore
from ramos.db.engine import unscoped_session
from ramos.pipeline import auth
from ramos.platform import mfa, secretbox
from ramos.platform.mfa import MfaStatus
from ramos.platform.routes import ACCESS, Access
from ramos.platform.types import Role

pytestmark = needs_db

COOKIE = settings.security.cookie_name
MFA_COOKIE = "ramos_mfa"


# ================================================================== fixtures


@pytest.fixture
def workspace():
    slug = unique_tenant("mfa")
    ensure_account(
        f"seed-{uuid.uuid4().hex[:8]}@mfa.test", role=Role.OWNER, tenant_slug=slug
    )
    return slug


def _advisor(workspace: str, role: Role = Role.MEMBER) -> tuple[str, str]:
    email = f"adv-{uuid.uuid4().hex[:8]}@mfa.test"
    user_id, _ = ensure_account(email, role=role, tenant_slug=workspace)
    return email, user_id


def _status(user_id: str) -> MfaStatus:
    with unscoped_session() as conn:
        return pstore.mfa_status(conn, user_id)


def _password_step(client: TestClient, email: str):
    return client.post(
        "/login",
        data={"email": email, "password": TEST_PASSWORD},
        follow_redirects=False,
    )


def _token(page_text: str) -> str:
    found = re.search(r'name="csrf_token" value="([^"]+)"', page_text)
    assert found, "no CSRF token on the page"
    return found.group(1)


def _setup_key(page_text: str) -> str:
    found = re.search(r"<code>([A-Z2-7 ]+)</code>", page_text)
    assert found, "no setup key on the enrolment page"
    return found.group(1).replace(" ", "")


def _rewind_step(user_id: str) -> None:
    """Pretend one TOTP step has passed.

    The replay guard refuses a step already spent, so two sign-ins inside one
    30-second window are correctly refused -- see
    `test_a_code_cannot_be_used_twice`. Tests that need a SECOND sign-in without
    waiting roll the counter back by one, which is what the clock would have
    done.
    """
    with unscoped_session() as conn:
        conn.execute(
            "UPDATE user_mfa SET last_step = last_step - 1 WHERE user_id = %s",
            (user_id,),
        )


# ======================================================= account provisioning


def test_an_administrator_creates_the_account_and_mfa_is_not_pre_enrolled(workspace):
    """The provisioning model is unchanged: an admin makes the account.

    And the account starts with NO factor, which is the absence of a `user_mfa`
    row rather than a value in one -- which is why the migration needed no
    backfill and why every account that existed before it is already correct.
    """
    _email, user_id = _advisor(workspace)
    assert _status(user_id) is MfaStatus.NOT_ENROLLED


def test_no_public_route_can_create_an_account_or_a_factor():
    """The anonymous surface grew by two routes and by no capability."""
    public = {r for r, rule in ACCESS.items() if rule.access is Access.PUBLIC}
    assert ("POST", "/login/mfa") in public
    assert not {r for r in public if "register" in r[1] or "signup" in r[1]}


# =============================================================== first login


def test_a_correct_password_alone_does_not_open_a_session(workspace):
    """THE HEADLINE PROPERTY."""
    email, _user_id = _advisor(workspace)
    with TestClient(app) as client:
        response = _password_step(client, email)
        assert response.status_code == 303
        assert response.headers["location"] == "/login/mfa"
        assert not client.cookies.get(COOKIE), "a session cookie was issued"


@pytest.mark.parametrize(
    "path", ["/", "/models", "/settings", "/admin/users", "/api/portfolios"]
)
def test_nothing_is_reachable_during_pending_enrolment(workspace, path):
    """The boundary, on the routes an attacker would actually try.

    Not asserted through the redirect the setup page draws -- that is
    presentation. This is the middleware refusing, which it does because no
    session exists, which it does because a challenge is not a session row.
    """
    email, _ = _advisor(workspace)
    with TestClient(app) as client:
        _password_step(client, email)
        response = client.get(path, follow_redirects=False)
        assert response.status_code in (303, 401, 403), (
            f"{path} was reachable with only a password: {response.status_code}"
        )


def test_the_enrolment_screen_offers_no_way_into_the_application(workspace):
    email, _ = _advisor(workspace)
    with TestClient(app) as client:
        _password_step(client, email)
        page = client.get("/login/mfa")
        assert page.status_code == 200
        assert 'href="/models"' not in page.text
        assert 'href="/admin' not in page.text
        # The only link out is back to the start.
        assert 'href="/login"' in page.text


def test_the_qr_is_rendered_locally_and_never_sent_to_a_third_party(workspace):
    """No external QR service, and no raw otpauth URI in the markup."""
    email, _ = _advisor(workspace)
    with TestClient(app) as client:
        _password_step(client, email)
        page = client.get("/login/mfa")
    assert "<svg" in page.text, "the QR is not inline SVG"
    for host in ("qrserver", "chart.googleapis", "quickchart", "http://", "https://api"):
        assert host not in page.text, f"the page reaches out to {host}"
    assert "otpauth://" not in page.text, (
        "the provisioning URI -- which contains the shared secret -- is in the markup"
    )


def test_the_setup_page_explains_the_steps(workspace):
    email, _ = _advisor(workspace)
    with TestClient(app) as client:
        _password_step(client, email)
        text = client.get("/login/mfa").text
    for phrase in ("authenticator app", "Scan", "setup key", "six-digit", "recovery codes"):
        assert phrase.lower() in text.lower(), f"the instructions omit {phrase!r}"


def test_a_generated_secret_is_not_an_enrolled_factor(workspace):
    """PENDING AUTHENTICATES NOTHING. The distinction the whole design rests on."""
    email, user_id = _advisor(workspace)
    with TestClient(app) as client:
        _password_step(client, email)
        client.get("/login/mfa")
        assert _status(user_id) is MfaStatus.PENDING
        # Abandoned here, the account is still setup-required.
        assert not client.cookies.get(COOKIE)
    with TestClient(app) as second:
        _password_step(second, email)
        assert second.get("/login/mfa").status_code == 200
        assert _status(user_id) is MfaStatus.PENDING


def test_refreshing_the_setup_page_keeps_the_same_secret(workspace):
    """Otherwise the QR somebody just scanned stops matching, which is the most
    confusing failure available here: a correct code that the server rejects."""
    email, _ = _advisor(workspace)
    with TestClient(app) as client:
        _password_step(client, email)
        first = _setup_key(client.get("/login/mfa").text)
        second = _setup_key(client.get("/login/mfa").text)
        third = _setup_key(client.get("/login/mfa").text)
    assert first == second == third


def test_an_invalid_enrolment_code_is_rejected_and_nothing_is_activated(workspace):
    email, user_id = _advisor(workspace)
    with TestClient(app) as client:
        _password_step(client, email)
        page = client.get("/login/mfa")
        response = client.post(
            "/login/mfa",
            data={"code": "000000", "csrf_token": _token(page.text)},
            follow_redirects=False,
        )
        assert response.status_code == 401
        assert not client.cookies.get(COOKIE)
    assert _status(user_id) is MfaStatus.PENDING


def test_a_valid_enrolment_code_activates_mfa_and_opens_the_session(workspace):
    email, user_id = _advisor(workspace)
    with TestClient(app) as client:
        _password_step(client, email)
        page = client.get("/login/mfa")
        key = _setup_key(page.text)
        response = client.post(
            "/login/mfa",
            data={"code": pyotp.TOTP(key).now(), "csrf_token": _token(page.text)},
            follow_redirects=False,
        )
        assert response.status_code == 200
        assert "recovery codes" in response.text.lower()
        assert client.cookies.get(COOKIE), "no session after successful enrolment"
    assert _status(user_id) is MfaStatus.ACTIVE


def test_enrolment_shows_recovery_codes_exactly_once(workspace):
    email, user_id = _advisor(workspace)
    with TestClient(app) as client:
        _password_step(client, email)
        page = client.get("/login/mfa")
        key = _setup_key(page.text)
        done = client.post(
            "/login/mfa",
            data={"code": pyotp.TOTP(key).now(), "csrf_token": _token(page.text)},
            follow_redirects=False,
        )
        codes = re.findall(r"<li><code>([A-Z0-9-]{20,})</code></li>", done.text)
        assert len(codes) == mfa.RECOVERY_CODE_COUNT

        # Nowhere else in the application shows them again.
        for path in ("/settings", "/admin/users", "/"):
            page2 = client.get(path, follow_redirects=False)
            for code in codes:
                assert code not in page2.text, f"{path} re-displays a recovery code"
    with unscoped_session() as conn:
        assert pstore.unused_recovery_codes(conn, user_id) == len(codes)


# ============================================================== normal login


def test_an_enrolled_account_is_challenged_not_admitted(workspace):
    email, _user_id = _advisor(workspace)
    install_totp(email)
    with TestClient(app) as client:
        response = _password_step(client, email)
        assert response.headers["location"] == "/login/mfa"
        assert not client.cookies.get(COOKIE)
        page = client.get("/login/mfa")
        assert "<svg" not in page.text, "an enrolled user was shown a QR again"
        assert "Enter your authentication code" in page.text


def test_an_incorrect_code_is_refused(workspace):
    email, _ = _advisor(workspace)
    install_totp(email)
    with TestClient(app) as client:
        _password_step(client, email)
        page = client.get("/login/mfa")
        response = client.post(
            "/login/mfa",
            data={"code": "123456", "csrf_token": _token(page.text)},
            follow_redirects=False,
        )
        assert response.status_code == 401
        assert not client.cookies.get(COOKIE)


def test_a_correct_code_opens_the_session(workspace):
    email, _ = _advisor(workspace)
    secret = install_totp(email)
    with TestClient(app) as client:
        _password_step(client, email)
        page = client.get("/login/mfa")
        response = client.post(
            "/login/mfa",
            data={"code": pyotp.TOTP(secret).now(), "csrf_token": _token(page.text)},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert client.cookies.get(COOKIE)
        assert client.get("/settings").status_code == 200


def test_a_code_cannot_be_used_twice(workspace):
    """THE REPLAY GUARD, and the cost of it, both asserted.

    RAMOS'S CONTRACT: once a time step has been accepted for an account, that
    step and every older one must never authenticate it again. The same code is
    therefore refused on a fresh challenge. The cost -- a second sign-in inside
    the same 30-second step has to wait -- is asserted too, so it is a
    documented trade rather than a surprise.
    """
    email, _user_id = _advisor(workspace)
    secret = install_totp(email)
    code = pyotp.TOTP(secret).now()

    with TestClient(app) as first:
        _password_step(first, email)
        page = first.get("/login/mfa")
        assert first.post(
            "/login/mfa",
            data={"code": code, "csrf_token": _token(page.text)},
            follow_redirects=False,
        ).status_code == 303

    with TestClient(app) as second:
        _password_step(second, email)
        page = second.get("/login/mfa")
        replay = second.post(
            "/login/mfa",
            data={"code": code, "csrf_token": _token(page.text)},
            follow_redirects=False,
        )
        assert replay.status_code == 401, "an accepted code was accepted again"
        assert not second.cookies.get(COOKIE)


def test_the_replay_guard_lives_in_the_database_not_in_process_memory(workspace):
    """MULTIPLE UVICORN WORKERS. A per-process cache would be per-worker, so the
    same code would be accepted once per worker -- a guard worth 1/N of what it
    looks like. The state is a column, which every worker shares."""
    email, user_id = _advisor(workspace)
    secret = install_totp(email)
    with unscoped_session() as conn:
        before = pstore.mfa_factor(conn, user_id).last_step
    assert before is None

    with TestClient(app) as client:
        _password_step(client, email)
        page = client.get("/login/mfa")
        client.post(
            "/login/mfa",
            data={"code": pyotp.TOTP(secret).now(), "csrf_token": _token(page.text)},
            follow_redirects=False,
        )
    with unscoped_session() as conn:
        after = pstore.mfa_factor(conn, user_id).last_step
    assert after is not None, "the accepted step was not persisted"


def test_the_skew_window_is_one_step_either_side():
    """Wide enough for a drifting phone clock, narrow enough that an observed
    code does not stay usable for minutes. RFC 6238 recommends at most one."""
    assert mfa.SKEW_STEPS == 1
    secret = mfa.new_secret()
    now = 1_700_000_000.0
    assert mfa.verify(secret, pyotp.TOTP(secret).at(now - 30), at=now).ok
    assert mfa.verify(secret, pyotp.TOTP(secret).at(now + 30), at=now).ok
    assert not mfa.verify(secret, pyotp.TOTP(secret).at(now - 90), at=now).ok
    assert not mfa.verify(secret, pyotp.TOTP(secret).at(now + 90), at=now).ok


def test_an_expired_challenge_is_refused(workspace):
    email, user_id = _advisor(workspace)
    install_totp(email)
    with TestClient(app) as client:
        _password_step(client, email)
        page = client.get("/login/mfa")
        token = _token(page.text)
        with unscoped_session() as conn:
            conn.execute(
                "UPDATE mfa_challenge SET expires_at = now() - interval '1 minute' "
                "WHERE user_id = %s",
                (user_id,),
            )
        response = client.post(
            "/login/mfa", data={"code": "123456", "csrf_token": token},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert "/login" in response.headers["location"]
        assert not client.cookies.get(COOKIE)


def test_session_fixation_is_prevented(workspace):
    """The session token is minted at completion, never adopted from the browser."""
    email, _ = _advisor(workspace)
    secret = install_totp(email)
    planted = "planted-session-token-aaaaaaaaaaaaaaaaaaaa"
    with TestClient(app) as client:
        client.cookies.set(COOKIE, planted)
        _password_step(client, email)
        page = client.get("/login/mfa")
        done = client.post(
            "/login/mfa",
            data={"code": pyotp.TOTP(secret).now(), "csrf_token": _token(page.text)},
            follow_redirects=False,
        )
    # READ FROM THE RESPONSE, not from the client's cookie jar. The jar can hold
    # the planted cookie and the issued one simultaneously (different paths),
    # and `cookies.get` then raises rather than choosing -- which would make
    # this test fail for a reason that has nothing to do with fixation.
    issued_headers = [
        v for k, v in done.headers.items() if k.lower() == "set-cookie" and COOKIE in v
    ]
    assert issued_headers, "no session cookie was issued on completion"
    issued = issued_headers[0]
    assert planted not in issued, "the planted token survived authentication"
    assert f"{COOKIE}=" in issued


def test_the_challenge_is_consumed_and_cannot_be_reused(workspace):
    email, _ = _advisor(workspace)
    secret = install_totp(email)
    with TestClient(app) as client:
        _password_step(client, email)
        page = client.get("/login/mfa")
        token = _token(page.text)
        challenge_cookie = client.cookies.get(MFA_COOKIE)
        client.post(
            "/login/mfa",
            data={"code": pyotp.TOTP(secret).now(), "csrf_token": token},
            follow_redirects=False,
        )

    with TestClient(app) as attacker:
        attacker.cookies.set(MFA_COOKIE, challenge_cookie)
        response = attacker.get("/login/mfa", follow_redirects=False)
        assert response.status_code == 303, "a spent challenge still renders"
        assert not attacker.cookies.get(COOKIE)


# ================================================================== recovery


def _enrol(workspace: str) -> tuple[str, str, list[str], str]:
    """An enrolled advisor plus their recovery codes. Returns (email, id, codes, key)."""
    email, user_id = _advisor(workspace)
    with TestClient(app) as client:
        _password_step(client, email)
        page = client.get("/login/mfa")
        key = _setup_key(page.text)
        done = client.post(
            "/login/mfa",
            data={"code": pyotp.TOTP(key).now(), "csrf_token": _token(page.text)},
            follow_redirects=False,
        )
        codes = re.findall(r"<li><code>([A-Z0-9-]{20,})</code></li>", done.text)
    assert codes, "enrolment produced no recovery codes"
    return email, user_id, codes, key


def test_a_recovery_code_authenticates(workspace):
    email, _user_id, codes, _key = _enrol(workspace)
    with TestClient(app) as client:
        _password_step(client, email)
        page = client.get("/login/mfa")
        response = client.post(
            "/login/mfa",
            data={"code": codes[0], "mode": "recovery", "csrf_token": _token(page.text)},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert client.cookies.get(COOKIE)


def test_a_recovery_code_is_single_use(workspace):
    email, _user_id, codes, _key = _enrol(workspace)
    for attempt, expected in ((1, 303), (2, 401)):
        with TestClient(app) as client:
            _password_step(client, email)
            page = client.get("/login/mfa")
            response = client.post(
                "/login/mfa",
                data={
                    "code": codes[0],
                    "mode": "recovery",
                    "csrf_token": _token(page.text),
                },
                follow_redirects=False,
            )
            assert response.status_code == expected, f"attempt {attempt}"


def test_a_recovery_code_belongs_only_to_its_own_account(workspace):
    _e1, _u1, codes_a, _k1 = _enrol(workspace)
    email_b, _u2, _codes_b, _k2 = _enrol(workspace)
    with TestClient(app) as client:
        _password_step(client, email_b)
        page = client.get("/login/mfa")
        response = client.post(
            "/login/mfa",
            data={
                "code": codes_a[0],
                "mode": "recovery",
                "csrf_token": _token(page.text),
            },
            follow_redirects=False,
        )
        assert response.status_code == 401, "another account's recovery code worked"
        assert not client.cookies.get(COOKIE)


def test_regenerating_invalidates_every_previous_code(workspace):
    _email, user_id, codes, _key = _enrol(workspace)
    with unscoped_session() as conn:
        fresh = auth.regenerate_recovery_codes(conn, user_id)
    assert len(fresh) == mfa.RECOVERY_CODE_COUNT
    assert not set(fresh) & set(codes)
    with unscoped_session() as conn:
        for old in codes:
            digest = mfa.hash_recovery_code(old, salt=user_id)
            assert not pstore.consume_recovery_code(
                conn, user_id=user_id, code_hash=digest
            ), "an old recovery code survived regeneration"


def test_recovery_codes_are_never_stored_in_plaintext(workspace):
    _email, user_id, codes, _key = _enrol(workspace)
    with unscoped_session() as conn:
        stored = [
            r[0]
            for r in conn.execute(
                "SELECT code_hash FROM mfa_recovery_code WHERE user_id = %s", (user_id,)
            ).fetchall()
        ]
    for code in codes:
        assert code not in stored
        assert mfa.normalize_recovery_code(code) not in stored


# ============================================================== admin reset


def test_an_authorized_admin_can_reset_a_members_mfa(workspace):
    _email, user_id, _codes, _key = _enrol(workspace)
    assert _status(user_id) is MfaStatus.ACTIVE
    with signed_in(
        f"own-{uuid.uuid4().hex[:8]}@mfa.test", role=Role.OWNER, tenant_slug=workspace
    ) as admin:
        response = post(
            admin, "/admin/users/mfa/reset", {"user": user_id},
            token_from="/admin/users",
        )
        assert response.status_code == 303
        assert "error=" not in response.headers["location"]
    assert _status(user_id) is MfaStatus.NOT_ENROLLED


def test_reset_invalidates_the_secret_and_the_recovery_codes(workspace):
    email, user_id, codes, key = _enrol(workspace)
    with signed_in(
        f"own-{uuid.uuid4().hex[:8]}@mfa.test", role=Role.OWNER, tenant_slug=workspace
    ) as admin:
        post(admin, "/admin/users/mfa/reset", {"user": user_id},
             token_from="/admin/users")

    with unscoped_session() as conn:
        assert pstore.mfa_factor(conn, user_id) is None, "the secret survived"
        assert pstore.unused_recovery_codes(conn, user_id) == 0

    # The OLD authenticator no longer works: the next login is an enrolment, and
    # the code from the destroyed secret is not accepted for it.
    with TestClient(app) as client:
        _password_step(client, email)
        page = client.get("/login/mfa")
        assert "<svg" in page.text, "the next login is not an enrolment"
        assert _setup_key(page.text) != key, "the same secret was handed back"
        response = client.post(
            "/login/mfa",
            data={"code": pyotp.TOTP(key).now(), "csrf_token": _token(page.text)},
            follow_redirects=False,
        )
        assert response.status_code == 401, "the old authenticator still works"
    # And an old recovery code is dead too.
    with unscoped_session() as conn:
        assert not pstore.consume_recovery_code(
            conn, user_id=user_id, code_hash=mfa.hash_recovery_code(codes[0], salt=user_id)
        )


def test_reset_revokes_the_targets_sessions(workspace):
    """Otherwise an administrator resetting a compromised account takes away the
    attacker's ability to sign in again while leaving them signed in."""
    email, user_id, _codes, _key = _enrol(workspace)
    tenant = ensure_account(email, role=None, tenant_slug=workspace)[1]
    with unscoped_session() as conn:
        live_before = conn.execute(
            "SELECT count(*) FROM user_session WHERE user_id = %s AND tenant_id = %s"
            " AND revoked_at IS NULL",
            (user_id, tenant),
        ).fetchone()[0]
    assert live_before >= 1, "the fixture has no live session to revoke"

    with signed_in(
        f"own-{uuid.uuid4().hex[:8]}@mfa.test", role=Role.OWNER, tenant_slug=workspace
    ) as admin:
        post(admin, "/admin/users/mfa/reset", {"user": user_id},
             token_from="/admin/users")

    with unscoped_session() as conn:
        live_after = conn.execute(
            "SELECT count(*) FROM user_session WHERE user_id = %s AND tenant_id = %s"
            " AND revoked_at IS NULL",
            (user_id, tenant),
        ).fetchone()[0]
        rows = conn.execute(
            "SELECT count(*) FROM user_session WHERE user_id = %s AND tenant_id = %s",
            (user_id, tenant),
        ).fetchone()[0]
    assert live_after == 0, "a live session survived the reset"
    assert rows >= 1, "session rows were deleted rather than revoked"


@pytest.mark.parametrize("role", [Role.VIEWER, Role.MEMBER])
def test_a_non_administrator_cannot_reset_anybody(workspace, role):
    _email, target, _codes, _key = _enrol(workspace)
    with signed_in(
        f"low-{uuid.uuid4().hex[:8]}@mfa.test", role=role, tenant_slug=workspace
    ) as weak:
        response = weak.post(
            "/admin/users/mfa/reset",
            data={"user": target, "csrf_token": weak.headers.get("x-csrf-token", "")},
            follow_redirects=False,
        )
        assert response.status_code in (303, 403), response.status_code
    assert _status(target) is MfaStatus.ACTIVE, "a non-administrator reset a factor"


def test_an_admin_cannot_reset_an_owner(workspace):
    """ESCALATION BY SUBTRACTION. Destroying an owner's factor is, on their next
    login, the power to make them enrol one the admin controls."""
    owner_email = f"tgt-owner-{uuid.uuid4().hex[:8]}@mfa.test"
    owner_id, _ = ensure_account(owner_email, role=Role.OWNER, tenant_slug=workspace)
    install_totp(owner_email)

    with signed_in(
        f"adm-{uuid.uuid4().hex[:8]}@mfa.test", role=Role.ADMIN, tenant_slug=workspace
    ) as admin:
        response = post(
            admin, "/admin/users/mfa/reset", {"user": owner_id},
            token_from="/admin/users",
        )
        assert "error=" in response.headers["location"]
    assert _status(owner_id) is MfaStatus.ACTIVE


def test_an_admin_of_another_workspace_cannot_reset(workspace):
    """TENANCY. The membership lookup is the boundary, as it is everywhere else."""
    _email, target, _codes, _key = _enrol(workspace)
    other = unique_tenant("mfa-other")
    ensure_account(
        f"seed-{uuid.uuid4().hex[:8]}@mfa.test", role=Role.OWNER, tenant_slug=other
    )
    with signed_in(
        f"out-{uuid.uuid4().hex[:8]}@mfa.test", role=Role.OWNER, tenant_slug=other
    ) as outsider:
        response = post(
            outsider, "/admin/users/mfa/reset", {"user": target},
            token_from="/admin/users",
        )
        assert "error=" in response.headers["location"]
    assert _status(target) is MfaStatus.ACTIVE, "a cross-tenant reset succeeded"


def test_reset_requires_a_csrf_token(workspace):
    _email, target, _codes, _key = _enrol(workspace)
    with signed_in(
        f"own-{uuid.uuid4().hex[:8]}@mfa.test", role=Role.OWNER, tenant_slug=workspace
    ) as admin:
        admin.headers.pop("x-csrf-token", None)
        response = admin.post(
            "/admin/users/mfa/reset", data={"user": target}, follow_redirects=False
        )
        assert response.status_code in (400, 403)
    assert _status(target) is MfaStatus.ACTIVE


def test_the_admin_screen_shows_status_and_never_a_secret(workspace):
    _email, _user_id, codes, key = _enrol(workspace)
    _na_email, _na_id = _advisor(workspace)
    with signed_in(
        f"own-{uuid.uuid4().hex[:8]}@mfa.test", role=Role.OWNER, tenant_slug=workspace
    ) as admin:
        page = admin.get("/admin/users")
    assert page.status_code == 200
    assert "Two-factor" in page.text
    assert "Enabled" in page.text and "Setup required" in page.text
    # The things an administrator must never see.
    assert key not in page.text, "the TOTP secret is on the admin screen"
    assert "otpauth://" not in page.text
    assert "<svg" not in page.text or "qr" not in page.text.lower()
    for code in codes:
        assert code not in page.text, "a recovery code is on the admin screen"


# ================================================================== security


def test_the_stored_secret_is_encrypted_and_versioned(workspace):
    _email, user_id, _codes, key = _enrol(workspace)
    with unscoped_session() as conn:
        row = conn.execute(
            "SELECT secret FROM user_mfa WHERE user_id = %s", (user_id,)
        ).fetchone()
    sealed = row[0]
    assert sealed.startswith("v1."), "the envelope is not versioned"
    assert key not in sealed, "the plaintext secret is in the database"
    # And it really is this secret, under this key.
    opened = secretbox.open_(sealed, secretbox.load_key(settings.security.mfa_key))
    assert opened.decode() == key


def test_a_secret_sealed_under_another_key_fails_closed(workspace):
    """Authentication must deny rather than degrade when the key is wrong."""
    email, user_id, _codes, key = _enrol(workspace)
    other_key = secretbox.load_key(base64.b64encode(bytes(range(32))).decode())
    with unscoped_session() as conn:
        conn.execute(
            "UPDATE user_mfa SET secret = %s WHERE user_id = %s",
            (secretbox.seal(key.encode(), other_key), user_id),
        )
    with TestClient(app) as client:
        _password_step(client, email)
        page = client.get("/login/mfa")
        response = client.post(
            "/login/mfa",
            data={"code": pyotp.TOTP(key).now(), "csrf_token": _token(page.text)},
            follow_redirects=False,
        )
        assert response.status_code == 401, "an undecryptable secret authenticated"
        assert not client.cookies.get(COOKIE)


def test_a_tampered_ciphertext_is_refused():
    key = secretbox.load_key(secretbox.generate_key())
    sealed = secretbox.seal(b"JBSWY3DPEHPK3PXP", key)
    head, nonce, body = sealed.split(".")
    flipped = base64.b64encode(
        bytes([base64.b64decode(body)[0] ^ 0x01]) + base64.b64decode(body)[1:]
    ).decode()
    with pytest.raises(secretbox.SecretBoxError):
        secretbox.open_(f"{head}.{nonce}.{flipped}", key)


def test_a_missing_encryption_key_is_refused_rather_than_defaulted():
    with pytest.raises(secretbox.SecretBoxError):
        secretbox.load_key("")
    with pytest.raises(secretbox.SecretBoxError):
        secretbox.load_key(None)
    with pytest.raises(secretbox.SecretBoxError):
        secretbox.load_key(base64.b64encode(b"tooshort").decode())


def test_the_startup_check_refuses_a_deployment_with_no_mfa_key():
    from ramos.config import Security

    problems = Security(
        environment="production",
        session_secret="x" * 40,
        allowed_hosts=("ramos.example",),
        mfa_key="",
    ).validate()
    assert any("RAMOS_MFA_KEY" in p for p in problems)


@pytest.mark.parametrize("bad", ["", "abc", "12345", "1234567", "abcdef", "12 34 56"])
def test_malformed_codes_are_refused(bad):
    secret = mfa.new_secret()
    assert not mfa.verify(secret, bad).ok


def test_the_mfa_challenge_is_rate_limited(workspace):
    """A six-digit code needs a much tighter ceiling than a password.

    Asserted at the pipeline, because the HTTP path would need the ceiling
    exceeded through the throttle's own window and this is the same decision.
    """
    email, user_id = _advisor(workspace)
    install_totp(email)
    cfg = settings.security
    with unscoped_session() as conn:
        for _ in range(cfg.mfa_max_attempts):
            pstore.record_mfa_attempt(
                conn, user_id=user_id, client_ip="9.9.9.9", succeeded=False
            )
        by_account, _by_source = pstore.recent_mfa_failures(
            conn, user_id=user_id, client_ip="9.9.9.9",
            window_minutes=cfg.mfa_window_minutes,
        )
    assert by_account >= cfg.mfa_max_attempts

    with TestClient(app) as client:
        _password_step(client, email)
        page = client.get("/login/mfa")
        secret = install_totp(email)  # a genuinely correct code
        response = client.post(
            "/login/mfa",
            data={"code": pyotp.TOTP(secret).now(), "csrf_token": _token(page.text)},
            follow_redirects=False,
        )
        assert response.status_code == 401, "the throttle did not bite"
        assert not client.cookies.get(COOKIE)


def test_the_mfa_ceiling_is_tighter_than_the_password_ceiling():
    cfg = settings.security
    assert cfg.mfa_max_attempts < cfg.login_max_attempts, (
        "a six-digit code is far more guessable than a password and must have "
        "the tighter ceiling"
    )


def test_no_secret_reaches_the_audit_trail(workspace):
    _email, _user_id, codes, key = _enrol(workspace)
    tenant = ensure_account(_email, role=None, tenant_slug=workspace)[1]
    with unscoped_session() as conn:
        rows = pstore.read_audit(conn, tenant, limit=200)
    blob = repr(rows)
    assert key not in blob, "the TOTP secret is in the audit trail"
    assert "otpauth://" not in blob
    for code in codes:
        assert code not in blob, "a recovery code is in the audit trail"


def test_enrolment_and_reset_are_audited(workspace):
    _email, user_id, _codes, _key = _enrol(workspace)
    tenant = ensure_account(_email, role=None, tenant_slug=workspace)[1]
    with unscoped_session() as conn:
        actions = {r["action"] for r in pstore.read_audit(conn, tenant, limit=200)}
    assert "auth.mfa.enrolled" in actions

    with signed_in(
        f"own-{uuid.uuid4().hex[:8]}@mfa.test", role=Role.OWNER, tenant_slug=workspace
    ) as admin:
        post(admin, "/admin/users/mfa/reset", {"user": user_id},
             token_from="/admin/users")
    with unscoped_session() as conn:
        actions = {r["action"] for r in pstore.read_audit(conn, tenant, limit=200)}
    assert "user.mfa.reset" in actions


def test_the_challenge_cookie_is_httponly_and_not_the_session_cookie(workspace):
    email, _ = _advisor(workspace)
    with TestClient(app) as client:
        response = _password_step(client, email)
    header = " ".join(
        v for k, v in response.headers.items() if k.lower() == "set-cookie"
    )
    assert MFA_COOKIE in header
    assert MFA_COOKIE != COOKIE, "the challenge shares the session cookie's name"
    assert "httponly" in header.lower()


def test_the_screens_work_without_javascript(workspace):
    """Plain forms, real actions, real submits. Nothing here needs a script."""
    email, _ = _advisor(workspace)
    with TestClient(app) as client:
        _password_step(client, email)
        page = client.get("/login/mfa")
    assert '<form method="post" action="/login/mfa"' in page.text
    assert "onclick" not in page.text.lower()
    assert "onsubmit" not in page.text.lower()
    # The one inline script the CSP admits is the theme bootstrap, which every
    # page carries; nothing MFA-specific adds another.
    assert page.text.count("<script") <= 2


# ================================================================= migration


def test_the_migration_is_idempotent_and_additive():
    """Applied twice is applied once, and it drops nothing.

    Read from the file rather than by running it twice against production: the
    runner keeps no ledger, so every migration is executed on every run and
    re-runnability is a property each file has to have.
    """
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "src" / "ramos" / "db" / "migrations" / "015_mfa_totp.sql"
    )
    sql = path.read_text(encoding="utf-8")
    statements = [
        line.strip()
        for line in sql.splitlines()
        if line.strip() and not line.strip().startswith("--")
    ]
    body = " ".join(statements).upper()

    assert body.count("CREATE TABLE IF NOT EXISTS") == 4
    assert "BEGIN;" in body and "COMMIT;" in body
    for destructive in ("DROP TABLE", "DROP COLUMN", "TRUNCATE", "DELETE FROM", "ALTER COLUMN"):
        assert destructive not in body, f"the migration is not additive: {destructive}"
    # No backfill: "not enrolled" is the absence of a row, which every existing
    # account already satisfies.
    assert "UPDATE APP_USER" not in body
    assert "INSERT INTO USER_MFA" not in body


def test_every_new_table_exists_after_the_migration():
    with unscoped_session() as conn:
        for table in ("user_mfa", "mfa_recovery_code", "mfa_challenge", "mfa_attempt"):
            found = conn.execute(
                "SELECT to_regclass(%s) IS NOT NULL", (table,)
            ).fetchone()[0]
            assert found, f"{table} is missing; migration 015 has not been applied"


def test_an_existing_account_transitions_to_setup_required(workspace):
    """The rollout policy, as behaviour rather than as a claim.

    An account that predates MFA has no `user_mfa` row, which IS the
    not-enrolled state -- so it is sent to enrolment on its next password login
    with no data migration having touched it.
    """
    email, user_id = _advisor(workspace)
    with unscoped_session() as conn:
        conn.execute("DELETE FROM user_mfa WHERE user_id = %s", (user_id,))
    assert _status(user_id) is MfaStatus.NOT_ENROLLED
    with TestClient(app) as client:
        _password_step(client, email)
        assert "<svg" in client.get("/login/mfa").text, "not routed to enrolment"


def test_the_host_side_recovery_actually_recovers(workspace):
    """THE SOLE-ADMINISTRATOR LOCKOUT PATH, walked end to end.

    `jobs.bootstrap` sets a password, and on its own that does NOT recover a
    locked-out administrator under mandatory MFA: they would get a new password
    and then be challenged by an authenticator they no longer hold. The
    documented last resort did not, until this was added, actually resort to
    anything.

    `--reset-mfa` clears the factor so the next sign-in is a fresh ENROLMENT.
    It is not a bypass: no session exists until that enrolment completes, and
    reaching the command needs a shell on the instance.
    """
    email, user_id, _codes, key = _enrol(workspace)
    assert _status(user_id) is MfaStatus.ACTIVE

    # The lockout: the authenticator is gone. Password reset alone is not enough.
    with unscoped_session() as conn:
        auth.bootstrap_user(conn, email=email, password="a new password 9!")
    assert _status(user_id) is MfaStatus.ACTIVE, (
        "password reset alone should NOT clear the factor"
    )

    # The recovery.
    with unscoped_session() as conn:
        auth.reset_mfa(conn, user_id)
    assert _status(user_id) is MfaStatus.NOT_ENROLLED

    with TestClient(app) as client:
        response = client.post(
            "/login",
            data={"email": email, "password": "a new password 9!"},
            follow_redirects=False,
        )
        assert response.headers["location"] == "/login/mfa"
        assert not client.cookies.get(COOKIE), "recovery handed out a session"
        page = client.get("/login/mfa")
        assert "<svg" in page.text, "recovery did not lead to a fresh enrolment"
        fresh = _setup_key(page.text)
        assert fresh != key, "the old secret came back"
        # The OLD authenticator is dead.
        assert client.post(
            "/login/mfa",
            data={"code": pyotp.TOTP(key).now(), "csrf_token": _token(page.text)},
            follow_redirects=False,
        ).status_code == 401
        # The new one completes.
        done = client.post(
            "/login/mfa",
            data={"code": pyotp.TOTP(fresh).now(), "csrf_token": _token(page.text)},
            follow_redirects=False,
        )
        assert done.status_code == 200
        assert client.cookies.get(COOKIE), "the administrator could not get back in"


def test_the_recovery_flag_is_opt_in_not_the_default():
    """Resetting a password must not silently destroy a working second factor."""
    from pathlib import Path

    src = (
        Path(__file__).resolve().parents[1]
        / "src" / "ramos" / "jobs" / "bootstrap.py"
    ).read_text(encoding="utf-8")
    assert '"--reset-mfa"' in src
    assert 'action="store_true"' in src
    assert "if args.reset_mfa:" in src, "the flag is declared but not honoured"
    # And `bootstrap_user` itself must not clear MFA.
    pipeline = (
        Path(__file__).resolve().parents[1]
        / "src" / "ramos" / "pipeline" / "auth.py"
    ).read_text(encoding="utf-8")
    start = pipeline.index("def bootstrap_user(")
    body = pipeline[start : pipeline.index(chr(10) + "def ", start + 1)]
    assert "reset_mfa" not in body, (
        "bootstrap_user clears MFA unconditionally; the flag must be opt-in"
    )


def test_administrators_get_no_bypass(workspace):
    """MANDATORY MEANS MANDATORY. There is no grace period and no role exemption
    -- a bypass branch that ships to production is a bypass that stays."""
    for role in (Role.OWNER, Role.ADMIN):
        email = f"norole-{uuid.uuid4().hex[:8]}@mfa.test"
        ensure_account(email, role=role, tenant_slug=workspace)
        with TestClient(app) as client:
            response = _password_step(client, email)
            assert response.headers["location"] == "/login/mfa", (
                f"{role.value} skipped the second factor"
            )
            assert not client.cookies.get(COOKIE)

    source = (
        __import__("pathlib").Path(__file__).resolve().parents[1]
        / "src" / "ramos" / "pipeline" / "auth.py"
    ).read_text(encoding="utf-8")
    start = source.index("def login(")
    body = source[start : source.index("\ndef ", start + 1)]
    lowered = "\n".join(
        line for line in body.splitlines() if not line.strip().startswith("#")
    ).lower()
    for bypass in ("grace", "mfa_optional", "skip_mfa", "bypass"):
        assert bypass not in lowered, f"login() contains a {bypass!r} branch"
