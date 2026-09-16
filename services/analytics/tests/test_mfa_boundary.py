"""The MFA challenge boundary, and the races that could cross it.

**What a challenge is worth, stated exactly**: the right to attempt a second
factor for the one account the password step resolved. Nothing else. Not a
session, not a Principal, not read access to anything.

That is enforced server-side and structurally: a challenge is a row in
`mfa_challenge`, `pipeline.auth.resolve_session` reads only `user_session`, and
`api/security.py` obtains its Principal from `resolve_session`. So there is no
code path by which a challenge becomes an identity -- the middleware needed no
change and has no knowledge of MFA at all.

This module attacks that claim rather than restating it. Every test below holds
a *genuine, live, valid* challenge and tries to use it for something.

It also covers the two races that a single-process test suite will not find on
its own, and that production -- two uvicorn workers -- would eventually hit:
two requests spending one TOTP step, and two requests spending one recovery
code.
"""

from __future__ import annotations

import re
import threading
import uuid

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")

import pyotp
from authenticated import (
    TEST_PASSWORD,
    ensure_account,
    install_totp,
    needs_db,
    unique_tenant,
)
from fastapi.testclient import TestClient

from ramos.api.app import app
from ramos.config import settings
from ramos.db import platform as pstore
from ramos.db.engine import unscoped_session
from ramos.pipeline import auth
from ramos.platform import credentials, mfa
from ramos.platform.types import Role

pytestmark = needs_db

COOKIE = settings.security.cookie_name
MFA_COOKIE = "ramos_mfa"


# ================================================================== helpers


@pytest.fixture
def workspace():
    slug = unique_tenant("mfabound")
    ensure_account(
        f"seed-{uuid.uuid4().hex[:8]}@bound.test", role=Role.OWNER, tenant_slug=slug
    )
    return slug


def _advisor(slug: str, role: Role = Role.MEMBER) -> tuple[str, str]:
    email = f"a-{uuid.uuid4().hex[:8]}@bound.test"
    user_id, _ = ensure_account(email, role=role, tenant_slug=slug)
    return email, user_id


def _tenant_id(slug: str) -> str:
    with unscoped_session() as conn:
        return pstore.tenant_by_slug(conn, slug).id


def _challenge_for(client: TestClient, email: str) -> str:
    """Hold a real, live challenge: password posted, nothing else done."""
    response = client.post(
        "/login",
        data={"email": email, "password": TEST_PASSWORD},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/login/mfa"
    token = client.cookies.get(MFA_COOKIE)
    assert token, "no challenge cookie was issued"
    return token


def _token(text: str) -> str:
    found = re.search(r'name="csrf_token" value="([^"]+)"', text)
    assert found, "no CSRF token on the page"
    return found.group(1)


# ==================================== the challenge cannot become a Principal


def test_a_challenge_does_not_resolve_to_a_principal(workspace):
    """DIRECTLY AT THE RESOLVER, below any route or redirect.

    `resolve_session` is what the middleware asks for identity. Handing it a
    perfectly valid challenge token must yield nothing -- and it does, because
    it reads `user_session` and a challenge is not in it.
    """
    email, _user_id = _advisor(workspace)
    with TestClient(app) as client:
        token = _challenge_for(client, email)

    with unscoped_session() as conn:
        resolved = auth.resolve_session(conn, token)
    assert resolved.principal is None, "a challenge resolved to a Principal"
    assert not resolved.ok


def test_the_challenge_token_is_not_a_session_row(workspace):
    """The structural claim, checked in the database."""
    email, _user_id = _advisor(workspace)
    with TestClient(app) as client:
        token = _challenge_for(client, email)

    hashed = credentials.session_token_hash(token)
    with unscoped_session() as conn:
        sessions = conn.execute(
            "SELECT count(*) FROM user_session WHERE token_hash = %s", (hashed,)
        ).fetchone()[0]
        challenges = conn.execute(
            "SELECT count(*) FROM mfa_challenge WHERE token_hash = %s", (hashed,)
        ).fetchone()[0]
    assert sessions == 0, "the challenge was written into user_session"
    assert challenges == 1


@pytest.mark.parametrize(
    "path",
    [
        # HTML
        "/", "/models", "/clients", "/discovery", "/reports", "/settings",
        # admin
        "/admin/users", "/admin/audit", "/admin/keys",
        # API
        "/api/portfolios", "/api/health/detail",
    ],
)
def test_no_route_is_reachable_with_only_a_challenge(workspace, path):
    """HTML, admin and API, each holding a live challenge cookie.

    Asserted on the STATUS, not on the presence of a redirect to /login: a 200
    would be a breach whatever the body said.
    """
    email, _user_id = _advisor(workspace)
    with TestClient(app) as client:
        _challenge_for(client, email)
        response = client.get(path, follow_redirects=False)
    assert response.status_code != 200, f"{path} served content to a challenge holder"
    assert response.status_code in (303, 401, 403, 404), (
        f"{path} answered {response.status_code} to a challenge holder"
    )


def test_the_challenge_cookie_is_not_accepted_as_a_session_cookie(workspace):
    """The cookie NAMES differ, and swapping the value must not work either."""
    email, _user_id = _advisor(workspace)
    with TestClient(app) as client:
        token = _challenge_for(client, email)

    with TestClient(app) as attacker:
        attacker.cookies.set(COOKIE, token)  # the challenge value, session name
        response = attacker.get("/", follow_redirects=False)
    assert response.status_code != 200
    assert response.status_code in (303, 401, 403)


def test_a_challenge_cannot_be_traded_for_a_session_without_a_code(workspace):
    """Every MFA entry point, given the challenge and no valid factor proof."""
    email, _user_id = _advisor(workspace)
    install_totp(email)
    with TestClient(app) as client:
        token = _challenge_for(client, email)
        page = client.get("/login/mfa")
        csrf = _token(page.text)
        for payload in (
            {"code": "", "csrf_token": csrf},
            {"code": "000000", "csrf_token": csrf},
            {"code": "not-a-code", "csrf_token": csrf},
            {"code": "AAAAA-BBBBB-CCCCC-DDDDD-EEEEE", "mode": "recovery",
             "csrf_token": csrf},
        ):
            client.post("/login/mfa", data=payload, follow_redirects=False)
            assert not client.cookies.get(COOKIE), f"{payload} opened a session"

    with unscoped_session() as conn:
        assert auth.resolve_session(conn, token).principal is None


# ================================================== expiry and single use


def test_a_challenge_expires(workspace):
    email, user_id = _advisor(workspace)
    secret = install_totp(email)
    with TestClient(app) as client:
        _challenge_for(client, email)
        page = client.get("/login/mfa")
        csrf = _token(page.text)
        with unscoped_session() as conn:
            conn.execute(
                "UPDATE mfa_challenge SET expires_at = now() - interval '1 second' "
                "WHERE user_id = %s",
                (user_id,),
            )
        response = client.post(
            "/login/mfa",
            data={"code": pyotp.TOTP(secret).now(), "csrf_token": csrf},
            follow_redirects=False,
        )
    assert response.status_code == 303
    assert "/login" in response.headers["location"]
    assert not client.cookies.get(COOKIE), "an expired challenge opened a session"


def test_the_configured_lifetimes_are_short():
    cfg = settings.security
    assert cfg.mfa_challenge_minutes <= 10, cfg.mfa_challenge_minutes
    assert cfg.mfa_enrolment_minutes <= 30, cfg.mfa_enrolment_minutes


def test_a_challenge_is_consumed_by_success_and_cannot_be_reused(workspace):
    email, _user_id = _advisor(workspace)
    secret = install_totp(email)
    with TestClient(app) as client:
        token = _challenge_for(client, email)
        page = client.get("/login/mfa")
        done = client.post(
            "/login/mfa",
            data={"code": pyotp.TOTP(secret).now(), "csrf_token": _token(page.text)},
            follow_redirects=False,
        )
        assert done.status_code == 303

    with unscoped_session() as conn:
        assert pstore.load_mfa_challenge(
            conn, credentials.session_token_hash(token)
        ) is None, "the challenge is still live after being spent"

    # And a second party replaying the same cookie gets nothing.
    with TestClient(app) as replay:
        replay.cookies.set(MFA_COOKIE, token)
        assert replay.get("/login/mfa", follow_redirects=False).status_code == 303
        assert not replay.cookies.get(COOKIE)


def test_an_admin_reset_invalidates_outstanding_challenges(workspace):
    """A challenge minted a moment before the reset must not complete against a
    secret the administrator has just destroyed."""
    email, user_id = _advisor(workspace)
    secret = install_totp(email)
    with TestClient(app) as client:
        _challenge_for(client, email)
        page = client.get("/login/mfa")
        csrf = _token(page.text)

        with unscoped_session() as conn:
            auth.reset_mfa(conn, user_id)

        response = client.post(
            "/login/mfa",
            data={"code": pyotp.TOTP(secret).now(), "csrf_token": csrf},
            follow_redirects=False,
        )
    assert not client.cookies.get(COOKIE), "a challenge survived an MFA reset"
    assert response.status_code in (303, 401)


# ================================================ identity and tenant binding


def test_a_challenge_is_bound_to_one_account(workspace):
    """Somebody else's challenge must not authenticate you, even with YOUR code."""
    email_a, _ua = _advisor(workspace)
    email_b, _ub = _advisor(workspace)
    secret_b = install_totp(email_b)
    install_totp(email_a)

    with TestClient(app) as victim:
        token_a = _challenge_for(victim, email_a)

    with TestClient(app) as attacker:
        attacker.cookies.set(MFA_COOKIE, token_a)
        page = attacker.get("/login/mfa")
        # The challenge names A, so B's code cannot satisfy it.
        response = attacker.post(
            "/login/mfa",
            data={"code": pyotp.TOTP(secret_b).now(), "csrf_token": _token(page.text)},
            follow_redirects=False,
        )
        assert response.status_code == 401
        assert not attacker.cookies.get(COOKIE)


def test_the_session_lands_in_the_workspace_the_password_step_chose(workspace):
    """The tenant comes from the challenge row, not from anything resubmitted."""
    email, user_id = _advisor(workspace)
    secret = install_totp(email)
    tenant = _tenant_id(workspace)

    with TestClient(app) as client:
        _challenge_for(client, email)
        page = client.get("/login/mfa")
        client.post(
            "/login/mfa",
            data={
                "code": pyotp.TOTP(secret).now(),
                "csrf_token": _token(page.text),
                # A resubmitted tenant must be ignored entirely.
                "tenant_id": str(uuid.uuid4()),
            },
            follow_redirects=False,
        )
        token = client.cookies.get(COOKIE)

    assert token
    with unscoped_session() as conn:
        row = conn.execute(
            "SELECT tenant_id, user_id FROM user_session WHERE token_hash = %s",
            (credentials.session_token_hash(token),),
        ).fetchone()
    assert str(row[0]) == tenant, "the session landed in a different workspace"
    assert str(row[1]) == user_id


def test_a_challenge_does_not_survive_losing_the_membership(workspace):
    """Re-resolved at completion, not trusted from the password step."""
    email, user_id = _advisor(workspace)
    secret = install_totp(email)
    tenant = _tenant_id(workspace)

    with TestClient(app) as client:
        _challenge_for(client, email)
        page = client.get("/login/mfa")
        csrf = _token(page.text)

        with unscoped_session() as conn:
            pstore.remove_membership(conn, tenant_id=tenant, user_id=user_id)

        response = client.post(
            "/login/mfa",
            data={"code": pyotp.TOTP(secret).now(), "csrf_token": csrf},
            follow_redirects=False,
        )
    assert not client.cookies.get(COOKIE), (
        "somebody removed from the workspace mid-login still got a session"
    )
    assert response.status_code in (303, 401)


def test_a_challenge_does_not_survive_the_account_being_disabled(workspace):
    email, user_id = _advisor(workspace)
    secret = install_totp(email)

    with TestClient(app) as client:
        _challenge_for(client, email)
        page = client.get("/login/mfa")
        csrf = _token(page.text)
        with unscoped_session() as conn:
            pstore.set_user_enabled(conn, user_id, False)
        client.post(
            "/login/mfa",
            data={"code": pyotp.TOTP(secret).now(), "csrf_token": csrf},
            follow_redirects=False,
        )
    assert not client.cookies.get(COOKIE), "a disabled account completed MFA"


# ========================================================= the races


def _parallel(fn, count: int = 2) -> list:
    """Run `fn` on `count` real threads, each with its own connection.

    Threads rather than a loop because the point is CONCURRENCY: production runs
    two uvicorn workers against one database, and a guard that holds only when
    requests are serialised is not a guard. Each thread opens its own session,
    so they contend in Postgres exactly as two workers would.
    """
    results: list = [None] * count
    barrier = threading.Barrier(count)

    def run(index: int) -> None:
        barrier.wait()  # start together
        try:
            results[index] = fn()
        except Exception as exc:  # noqa: BLE001 - recorded, asserted on below
            results[index] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    return results


def test_two_concurrent_requests_cannot_both_spend_one_totp_step(workspace):
    """THE RACE THE REPLAY GUARD MUST SURVIVE.

    `last_step` is a column rather than a process cache precisely so that two
    workers share it. This proves the sharing actually decides: two genuine
    challenges, one code, submitted simultaneously -- exactly one may win.
    """
    email, user_id = _advisor(workspace)
    secret = install_totp(email)
    code = pyotp.TOTP(secret).now()

    tokens = []
    clients = []
    for _ in range(2):
        client = TestClient(app)
        client.__enter__()
        clients.append(client)
        tokens.append(_challenge_for(client, email))

    def attempt(index: int):
        def go():
            with unscoped_session() as conn:
                return auth.complete_mfa(
                    conn, tokens[index], code, client_ip="1.2.3.4"
                ).ok
        return go

    barrier = threading.Barrier(2)
    outcomes: list = [None, None]

    def run(i: int) -> None:
        barrier.wait()
        try:
            outcomes[i] = attempt(i)()
        except Exception as exc:  # noqa: BLE001 - a serialization error is a refusal
            outcomes[i] = exc

    threads = [threading.Thread(target=run, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    for client in clients:
        client.__exit__(None, None, None)

    wins = sum(1 for o in outcomes if o is True)
    assert wins <= 1, (
        f"both concurrent attempts accepted the same TOTP step: {outcomes}"
    )
    assert wins == 1, f"neither attempt succeeded, so the race proves nothing: {outcomes}"

    with unscoped_session() as conn:
        assert pstore.mfa_factor(conn, user_id).last_step is not None


def test_two_concurrent_requests_cannot_both_spend_one_recovery_code(workspace):
    """Single-use is the UPDATE's own predicate, so the database decides once."""
    email, user_id = _advisor(workspace)
    install_totp(email)
    codes = mfa.new_recovery_codes(4)
    with unscoped_session() as conn:
        pstore.replace_recovery_codes(
            conn,
            user_id=user_id,
            hashes=[mfa.hash_recovery_code(c, salt=user_id) for c in codes],
        )

    digest = mfa.hash_recovery_code(codes[0], salt=user_id)

    def consume():
        with unscoped_session() as conn:
            return pstore.consume_recovery_code(
                conn, user_id=user_id, code_hash=digest
            )

    outcomes = _parallel(consume, count=2)
    wins = sum(1 for o in outcomes if o is True)
    assert wins == 1, f"a recovery code was spent {wins} times: {outcomes}"

    with unscoped_session() as conn:
        assert pstore.unused_recovery_codes(conn, user_id) == 3


def test_replay_state_is_shared_state_not_process_state():
    """Read from the source: no module-level cache backs the guard.

    A `set()` or `lru_cache` here would be per-worker, so the same code would be
    accepted once per worker -- a guard worth 1/N of what it looks like.
    """
    from pathlib import Path

    src = Path(__file__).resolve().parents[1] / "src" / "ramos"
    body = (src / "pipeline" / "auth.py").read_text(encoding="utf-8")
    start = body.index("def complete_mfa(")
    section = body[start : body.index("\ndef ", start + 1)]
    assert "store.record_mfa_step(" in section, (
        "the accepted step is no longer persisted"
    )
    for cache in ("lru_cache", "_seen =", "_used =", "global "):
        assert cache not in section, f"complete_mfa keeps process-local state: {cache}"
