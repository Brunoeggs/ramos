"""A newly issued API key is shown once, and never through a URL.

THE DEFECT THIS CLOSES was defended by an argument that was true and beside the
point. `create_key` redirected to `/admin/keys?secret=ramos_sk_...`, and the
comment reasoned that the secret rode the query string exactly once and was
stored nowhere retrievable -- only a SHA-256 reaches the database. Both halves
are correct. The conclusion is not, because **a URL is not a private channel**:

    browser history          kept until somebody clears it, and synced
    the `Referer` header     sent on every subsequent request the page makes
    Cloudflare's logs        this deployment sits behind Cloudflare
    a reverse proxy's log    cloudflared, and anything in front of it
    the web server's log     uvicorn's own access line

None of those is a place a credential is ever deleted from, and the deployment
this ships into passes through at least three of them.

WHAT REPLACED IT, and why not the other option. The POST now answers with the
page itself, so the plaintext exists in exactly one HTTP response body. The
brief also allowed a short-lived server-side flash keyed by session -- rejected
because it needs somewhere to hold the value between two requests, and the only
process-local place is module state. This package deliberately has none, and the
multi-worker safety claim in `docs/deployment-aws.md` rests on that: a flash
dict would silently lose the credential whenever the POST and the GET landed on
different uvicorn workers.

The cost, stated rather than hidden: this breaks POST-redirect-GET, so a browser
reload re-submits the form and creates a *second* key -- visible in the list,
individually revocable -- rather than re-revealing the first one's secret. That
is the property that matters and it is asserted below.

Needs a database and signs in for real. ~35 s.
"""

from __future__ import annotations

import re
import uuid

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")

from ramos.db import platform as pstore  # noqa: E402
from ramos.db.engine import session, unscoped_session  # noqa: E402
from ramos.platform import credentials as pcreds  # noqa: E402
from ramos.platform.types import Role, Scope  # noqa: E402

from authenticated import (  # noqa: E402
    csrf,
    ensure_account,
    needs_db,
    signed_in,
    unique_tenant,
)

pytestmark = needs_db

#: What an issued secret looks like, so a test can find one in a haystack.
SECRET_SHAPE = re.compile(re.escape(pcreds.API_KEY_PREFIX) + r"[A-Za-z0-9_\-]{20,}")


@pytest.fixture
def workspace():
    return unique_tenant("apikey")


def _create(client, name: str, scopes=(Scope.PORTFOLIOS_READ.value,)):
    """Create a key through the real form. Returns the response."""
    # `scopes` is a repeated field. httpx expresses that as a list VALUE; a
    # list of 2-tuples is not form-encoded by this version and arrives empty,
    # which the handler correctly reports as "a key needs a name".
    return client.post(
        "/admin/keys",
        data={
            "name": name,
            "csrf_token": csrf(client, "/admin/keys"),
            "scopes": list(scopes),
        },
        follow_redirects=False,
    )


def _secret_in(text: str) -> str | None:
    found = SECRET_SHAPE.search(text or "")
    return found.group(0) if found else None


# ============================================== 1, 2. it works, and shows once


def test_creating_a_key_succeeds_and_shows_the_secret_once(workspace):
    """Requirements 1 and 2."""
    with signed_in(f"owner-{uuid.uuid4().hex[:8]}@apikey.test",
                   role=Role.OWNER, tenant_slug=workspace) as admin:
        response = _create(admin, "Nightly export")
        assert response.status_code == 201, response.text[:400]

        secret = _secret_in(response.text)
        assert secret, "the secret was not shown to the person who created it"
        assert response.text.count(secret) == 1, (
            "the secret appears more than once in the page, so a copy of it is "
            "somewhere the reader was not told about"
        )
        assert "not shown again" in response.text


# ================================== 3, 4. never in a Location, never in a URL


def test_the_response_carries_no_redirect_at_all(workspace):
    """Requirement 3, at its root: there is no Location to inspect.

    Asserted as an absence rather than as "Location has no secret", because the
    latter would still pass on a redirect that carried the value under a name
    this test did not think of.
    """
    with signed_in(f"owner-{uuid.uuid4().hex[:8]}@apikey.test",
                   role=Role.OWNER, tenant_slug=workspace) as admin:
        response = _create(admin, "No redirect")
        assert response.status_code == 201
        assert "location" not in {k.lower() for k in response.headers}, (
            f"the POST still redirects: {response.headers.get('location')}"
        )


def test_no_url_anywhere_in_the_response_carries_the_secret(workspace):
    """Requirement 4, swept rather than spot-checked.

    Covers the `Location` header, every `href`/`action`/`src` the page emits,
    and any `Refresh` header -- because a secret in a form's `action` reaches
    the same logs as one in a redirect.
    """
    with signed_in(f"owner-{uuid.uuid4().hex[:8]}@apikey.test",
                   role=Role.OWNER, tenant_slug=workspace) as admin:
        response = _create(admin, "URL sweep")
        secret = _secret_in(response.text)
        assert secret

        for header, value in response.headers.items():
            assert secret not in value, f"the secret is in the {header} header"

        urls = re.findall(r'(?:href|action|src)="([^"]*)"', response.text)
        assert urls, "the page emitted no URLs at all; the regex has drifted"
        for url in urls:
            assert secret not in url, f"the secret is in a URL on the page: {url}"
            assert "secret=" not in url


def test_the_screen_no_longer_accepts_a_secret_parameter(workspace):
    """The half that stops it coming back.

    Removing the parameter from the handler signature, rather than merely not
    linking to it, is what makes a future `_back("/admin/keys", secret=x)` fail
    instead of silently working.
    """
    import inspect

    from ramos.api.admin import keys_screen

    assert "secret" not in inspect.signature(keys_screen).parameters

    planted = "ramos_sk_" + "P" * 40
    with signed_in(f"owner-{uuid.uuid4().hex[:8]}@apikey.test",
                   role=Role.OWNER, tenant_slug=workspace) as admin:
        page = admin.get(f"/admin/keys?secret={planted}").text
        assert planted not in page, "a caller-supplied secret was rendered"


# ==================================== 5, 6. not in the audit row, not in the DB


def test_no_secret_reaches_the_audit_trail_or_the_database(workspace):
    """Requirements 5 and 6, checked against the stored rows.

    Against the rows rather than against the code that writes them, because the
    failure this guards is a future `detail={"secret": ...}` added for support,
    and the row is where that shows up.
    """
    with signed_in(f"owner-{uuid.uuid4().hex[:8]}@apikey.test",
                   role=Role.OWNER, tenant_slug=workspace) as admin:
        response = _create(admin, "Audit check")
        secret = _secret_in(response.text)
        assert secret

    # `audit_event` carries no row-level policy -- it is read in order to work
    # out who is asking -- so the audit half stays unscoped.
    with unscoped_session() as conn:
        details = conn.execute(
            "SELECT detail::text FROM audit_event WHERE action = 'apikey.create'"
        ).fetchall()
        assert details, "creating a key wrote no audit row"
        for (detail,) in details:
            assert secret not in detail
            assert pcreds.API_KEY_PREFIX not in detail, (
                "something key-shaped is in the audit detail"
            )
        tenant = pstore.tenant_by_slug(conn, workspace)
        assert tenant is not None

    # The api_key half must be SCOPED. Migration 014 made the policy strict
    # equality, so an unscoped connection reads no key rows at all -- and the
    # `assert rows` below would then fail for a reason that has nothing to do
    # with what this test is about.
    with session(tenant_id=tenant.id) as conn:
        # The whole api_key row, every column, as text.
        rows = conn.execute(
            "SELECT to_jsonb(k)::text FROM api_key k"
        ).fetchall()
        assert rows, "no key row was stored"
        for (row,) in rows:
            assert secret not in row, "the plaintext secret is in the database"

        # And the stored hash is a hash of it, not it.
        stored = conn.execute(
            "SELECT key_hash FROM api_key ORDER BY created_at DESC LIMIT 1"
        ).fetchone()[0]
        assert stored != secret
        assert len(stored) == 64, "key_hash is not a SHA-256 hex digest"


# ============================================== 7. a reload cannot get it back


def test_reloading_the_screen_cannot_reveal_it_again(workspace):
    """Requirement 7. The GET has nowhere to get it from."""
    with signed_in(f"owner-{uuid.uuid4().hex[:8]}@apikey.test",
                   role=Role.OWNER, tenant_slug=workspace) as admin:
        secret = _secret_in(_create(admin, "Reload check").text)
        assert secret

        for _ in range(3):
            page = admin.get("/admin/keys").text
            assert secret not in page, "a revisit showed the secret again"
        # It is still listed -- by prefix, which is not the credential.
        assert "Reload check" in page


def test_a_second_session_never_sees_it(workspace):
    """Not even the same person in a new browser."""
    email = f"owner-{uuid.uuid4().hex[:8]}@apikey.test"
    with signed_in(email, role=Role.OWNER, tenant_slug=workspace) as admin:
        secret = _secret_in(_create(admin, "Second session").text)
        assert secret

    with signed_in(email, tenant_slug=workspace) as again:
        assert secret not in again.get("/admin/keys").text


# =========================================== 8. who may create one is unchanged


@pytest.mark.parametrize("role", [Role.VIEWER, Role.MEMBER])
def test_neither_job_title_can_create_a_key(workspace, role):
    """Requirement 8. `APIKEY_MANAGE` is ADMIN and OWNER only, unchanged."""
    email = f"{role.value}-{uuid.uuid4().hex[:8]}@apikey.test"
    ensure_account(email, role=role, tenant_slug=workspace)
    with signed_in(email, tenant_slug=workspace) as client:
        response = client.post(
            "/admin/keys",
            data={
                "name": "nope",
                "scopes": [Scope.PORTFOLIOS_READ.value],
                "csrf_token": client.headers.get("x-csrf-token", ""),
            },
            follow_redirects=False,
        )
        assert response.status_code in (303, 403, 404), response.status_code
        assert _secret_in(response.text) is None


def test_an_anonymous_caller_cannot_create_a_key():
    from fastapi.testclient import TestClient

    from ramos.api.app import app

    with TestClient(app) as client:
        response = client.post(
            "/admin/keys",
            data={"name": "nope", "scopes": [Scope.PORTFOLIOS_READ.value]},
            follow_redirects=False,
        )
        assert response.status_code in (303, 401, 403)
        assert _secret_in(response.text) is None


def test_the_route_classification_is_unchanged():
    from ramos.platform.routes import ACCESS, Access
    from ramos.platform.types import Permission

    rule = ACCESS[("POST", "/admin/keys")]
    assert rule.access is Access.PERMISSION
    assert rule.permission is Permission.APIKEY_MANAGE
    assert rule.csrf
    assert not rule.api_key


# ============================= 9, 10. the keys still work, and the agent scope


def test_a_key_created_this_way_still_authenticates(workspace):
    """Requirement 9. The point of the whole feature, end to end.

    A secret that is displayed correctly and does not work is not a fix.
    """
    from fastapi.testclient import TestClient

    from ramos.api.app import app

    with signed_in(f"owner-{uuid.uuid4().hex[:8]}@apikey.test",
                   role=Role.OWNER, tenant_slug=workspace) as admin:
        secret = _secret_in(_create(admin, "Working key").text)
        assert secret

    with TestClient(app) as client:
        response = client.get(
            "/api/v1/portfolios", headers={"Authorization": f"Bearer {secret}"}
        )
        assert response.status_code == 200, response.text[:300]


def test_a_tampered_secret_does_not_authenticate(workspace):
    """The other half: the hash is doing real work."""
    from fastapi.testclient import TestClient

    from ramos.api.app import app

    with signed_in(f"owner-{uuid.uuid4().hex[:8]}@apikey.test",
                   role=Role.OWNER, tenant_slug=workspace) as admin:
        secret = _secret_in(_create(admin, "Tamper key").text)

    forged = secret[:-1] + ("A" if secret[-1] != "A" else "B")
    with TestClient(app) as client:
        response = client.get(
            "/api/v1/portfolios", headers={"Authorization": f"Bearer {forged}"}
        )
        assert response.status_code in (401, 403)


def test_the_enrichment_sync_scope_is_unchanged(workspace):
    """Requirement 10. The agent's scope must behave exactly as before.

    Two properties, both pre-existing and neither touched by this patch: the
    scope exists and is offered on the form, and a key carrying it reaches the
    agent routes and nothing else.
    """
    from ramos.platform.types import ROLE_PERMISSIONS, Permission, SCOPE_PERMISSIONS

    assert Scope.ENRICHMENT_SYNC in SCOPE_PERMISSIONS
    assert SCOPE_PERMISSIONS[Scope.ENRICHMENT_SYNC] == frozenset(
        {Permission.ENRICHMENT_SYNC}
    ), "the agent scope grants something other than exactly its own permission"

    # Owner and only owner, because a key's authority is its scopes intersected
    # with its owner's role -- so a key an admin mints with it is inert.
    carriers = {
        role for role, perms in ROLE_PERMISSIONS.items()
        if Permission.ENRICHMENT_SYNC in perms
    }
    assert carriers == {Role.OWNER}

    with signed_in(f"owner-{uuid.uuid4().hex[:8]}@apikey.test",
                   role=Role.OWNER, tenant_slug=workspace) as admin:
        response = _create(admin, "Agent key", scopes=(Scope.ENRICHMENT_SYNC.value,))
        assert response.status_code == 201
        secret = _secret_in(response.text)
        assert secret, "an enrichment:sync key could not be created"

    from fastapi.testclient import TestClient

    from ramos.api.app import app

    with TestClient(app) as client:
        head = client.get(
            "/api/agent/universe/head", headers={"Authorization": f"Bearer {secret}"}
        )
        assert head.status_code == 200, head.text[:300]
        # And nothing else.
        elsewhere = client.get(
            "/api/v1/portfolios", headers={"Authorization": f"Bearer {secret}"}
        )
        assert elsewhere.status_code in (401, 403), (
            "the agent scope reached the public API"
        )


# ================== the sweep: no other flow puts a credential in a URL


CREDENTIAL_SHAPED = re.compile(
    r"secret|passwd|pwd|\btoken\b|api_?key|credential|password", re.I
)
#: Names that are credential-*shaped* and are not credentials.
NOT_A_CREDENTIAL = {"csrf_token", "next", "request_id"}


def test_no_get_handler_anywhere_accepts_a_credential_shaped_parameter():
    """The general form of this defect, across all 286 routes.

    A query parameter is the only way a credential reaches a URL by the
    application's own doing, so this is where a second instance would appear.
    Form fields on POSTs are fine -- a request body is not logged, not in
    history, and not in a `Referer`.
    """
    import importlib
    import inspect
    import pkgutil

    from fastapi import APIRouter
    from fastapi.routing import APIRoute

    import ramos.api as api_pkg

    offenders = []
    checked = 0
    for module in pkgutil.iter_modules(api_pkg.__path__):
        loaded = importlib.import_module(f"ramos.api.{module.name}")
        for value in vars(loaded).values():
            if not isinstance(value, APIRouter):
                continue
            for route in value.routes:
                if not isinstance(route, APIRoute):
                    continue
                for name, parameter in inspect.signature(
                    route.endpoint
                ).parameters.items():
                    checked += 1
                    if name in NOT_A_CREDENTIAL or not CREDENTIAL_SHAPED.search(name):
                        continue
                    # A `Form(...)` default means a request body, which is fine.
                    if type(parameter.default).__name__ == "Form":
                        continue
                    offenders.append(f"{sorted(route.methods)} {route.path} :: {name}")

    assert checked > 500, f"only {checked} parameters inspected; the sweep is broken"
    assert offenders == [], (
        "these handlers take a credential outside a request body, which means it "
        f"can reach a URL: {offenders}"
    )


def test_nothing_builds_a_redirect_carrying_a_credential():
    """Read off the source, because a redirect built in a branch nothing
    exercises would not show up in the route sweep above."""
    from pathlib import Path

    src = Path(__file__).resolve().parents[1] / "src" / "ramos"
    offenders = []
    for path in sorted(src.rglob("*.py")):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("#") or "?" not in stripped:
                continue
            if not re.search(r"RedirectResponse|Location|redirect_to", stripped):
                continue
            if CREDENTIAL_SHAPED.search(stripped) and "csrf" not in stripped.lower():
                offenders.append(f"{path.relative_to(src).as_posix()}:{number}")
    assert offenders == [], f"a redirect may carry a credential: {offenders}"
