"""The attacks §87 names, each written as the attack rather than as its defence.

Every test here starts from something an attacker plausibly has — a UUID, a
revoked key, a stale session, a prompt — and tries to turn it into access. A test
that merely asserts a guard exists would pass against a guard that is never
reached; these go the way in.
"""

from __future__ import annotations

import io
import json
import re

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")

from fastapi.testclient import TestClient  # noqa: E402

from ramos.api.app import app  # noqa: E402
from ramos.db import platform as pstore  # noqa: E402
from ramos.db import portfolios as portfolio_store  # noqa: E402
from ramos.db.engine import session, tenant_scope, unscoped_session  # noqa: E402
from ramos.platform import credentials  # noqa: E402
from ramos.platform.types import Role, Scope  # noqa: E402
from ramos.portfolio.types import ConstructionMode, Holding, PortfolioDraft, Side  # noqa: E402
from tests.authenticated import (  # noqa: E402
    csrf,
    ensure_account,
    needs_db,
    signed_in,
    unique_tenant,
)

pytestmark = needs_db


class Workspace:
    def __init__(self, label: str) -> None:
        self.slug = unique_tenant(label)
        self.email = f"{self.slug}@ramos.test"
        self.user_id, self.tenant_id = ensure_account(
            self.email, role=Role.OWNER, tenant_slug=self.slug, tenant_name=label
        )
        draft = PortfolioDraft(
            name=f"{label} book",
            construction_mode=ConstructionMode.WEIGHT_MODEL,
            holdings=(
                Holding(ticker="SPY", target_weight=0.6, side=Side.LONG),
                Holding(ticker="QQQ", target_weight=0.4, side=Side.LONG),
            ),
        )
        with tenant_scope(self.tenant_id), session() as conn:
            self.portfolio_id = str(
                portfolio_store.create_portfolio(conn, self.user_id, draft)
            )

    def key(self, *, scopes=(Scope.ANALYTICS_READ, Scope.PORTFOLIOS_READ, Scope.REPORTS_READ)):
        """Mint an API key the way a person would — through the admin screen."""
        with signed_in(self.email, tenant_slug=self.slug) as client:
            response = client.post(
                "/admin/keys",
                data={
                    "name": "adversarial",
                    "scopes": [s.value for s in scopes],
                    "csrf_token": csrf(client, "/admin/keys"),
                },
                follow_redirects=False,
            )
        return _issued_secret(response)



#: Pull a freshly issued secret out of the response that created it.
#:
#: It used to come out of the redirect's `Location` -- `?secret=...` -- which is
#: the defect `test_api_key_secret.py` exists to keep closed: a URL is written
#: to browser history, sent as a `Referer`, and logged by Cloudflare, by
#: cloudflared and by the web server. `POST /admin/keys` now answers 201 with
#: the page itself, so the plaintext lives in exactly one response body.
#:
#: This is an extraction helper, not an assertion. Every security property this
#: module checks -- revoked keys, scope ceilings, tenant isolation, and that the
#: listing never re-displays a secret -- is unchanged.
def _issued_secret(response) -> str:
    assert response.status_code == 201, (
        f"creating a key answered {response.status_code}: {response.text[:200]}"
    )
    assert "location" not in {k.lower() for k in response.headers}, (
        "the key secret is travelling in a redirect again"
    )
    found = re.search(
        re.escape(credentials.API_KEY_PREFIX) + r"[A-Za-z0-9_\-]{20,}", response.text
    )
    assert found, "no secret in the response that created the key"
    return found.group(0)


@pytest.fixture(scope="module")
def victim() -> Workspace:
    return Workspace("Victim")


@pytest.fixture(scope="module")
def attacker() -> Workspace:
    return Workspace("Attacker")


# ================================================================ guessable ids


def test_a_known_uuid_is_not_a_credential(victim, attacker):
    """The attacker has the exact id. That is all they have, and it is not enough."""
    with signed_in(attacker.email, tenant_slug=attacker.slug) as client:
        response = client.get(
            f"/api/portfolios/{victim.portfolio_id}", follow_redirects=False
        )
    assert response.status_code in (403, 404)
    assert "Victim book" not in response.text


def test_a_foreign_object_is_indistinguishable_from_one_that_does_not_exist(
    victim, attacker
):
    """§19: the two must give the same answer, or the API is an existence oracle."""
    missing = "00000000-0000-0000-0000-000000000000"
    with signed_in(attacker.email, tenant_slug=attacker.slug) as client:
        real = client.get(f"/api/portfolios/{victim.portfolio_id}", follow_redirects=False)
        fake = client.get(f"/api/portfolios/{missing}", follow_redirects=False)
    assert real.status_code == fake.status_code
    assert real.json() == fake.json()


def test_the_same_holds_through_the_public_api(victim, attacker):
    key = attacker.key()
    with TestClient(app) as client:
        headers = {"Authorization": f"Bearer {key}"}
        real = client.get(f"/api/v1/portfolios/{victim.portfolio_id}", headers=headers)
        fake = client.get(
            "/api/v1/portfolios/00000000-0000-0000-0000-000000000000", headers=headers
        )
    assert real.status_code == fake.status_code == 404
    assert real.json()["error"]["message"] == fake.json()["error"]["message"]


# ================================================================== API keys


def test_a_key_from_one_workspace_cannot_reach_another(victim, attacker):
    """§40, the whole of it."""
    key = attacker.key()
    with TestClient(app) as client:
        headers = {"Authorization": f"Bearer {key}"}
        listed = client.get("/api/v1/portfolios", headers=headers).json()
        ids = {p["id"] for p in listed["portfolios"]}
        assert victim.portfolio_id not in ids
        assert attacker.portfolio_id in ids

        for path in (
            f"/api/v1/portfolios/{victim.portfolio_id}",
            f"/api/v1/portfolios/{victim.portfolio_id}/analytics",
            f"/api/v1/portfolios/{victim.portfolio_id}/risk",
        ):
            assert client.get(path, headers=headers).status_code == 404, path


def test_a_revoked_key_stops_working_at_once(attacker):
    key = attacker.key()
    with TestClient(app) as client:
        headers = {"Authorization": f"Bearer {key}"}
        assert client.get("/api/v1/portfolios", headers=headers).status_code == 200

        # SCOPED. Migration 014 made the api_key policy strict tenant equality,
        # so an unscoped connection matches no key row -- `load_api_key` would
        # return None and the revoke would silently affect nothing, leaving this
        # test asserting that a key which was never revoked still works.
        with session(tenant_id=attacker.tenant_id) as conn:
            row = pstore.load_api_key(conn, credentials.api_key_hash(key))
            pstore.revoke_api_key(conn, key_id=row["id"], tenant_id=attacker.tenant_id)

        assert client.get("/api/v1/portfolios", headers=headers).status_code == 401


def test_only_the_hash_of_a_key_is_stored(attacker):
    key = attacker.key()
    # Scoped, because under migration 014 an unscoped read of api_key returns
    # nothing -- which would make `raw == 0` true for the wrong reason.
    with session(tenant_id=attacker.tenant_id) as conn:
        raw = conn.execute(
            "SELECT count(*) FROM api_key WHERE key_hash = %s", (key,)
        ).fetchone()[0]
        hashed = conn.execute(
            "SELECT count(*) FROM api_key WHERE key_hash = %s",
            (credentials.api_key_hash(key),),
        ).fetchone()[0]
    assert raw == 0, "the raw API key is in the database"
    assert hashed == 1


def test_a_key_is_shown_once_and_never_again(attacker):
    key = attacker.key()
    with signed_in(attacker.email, tenant_slug=attacker.slug) as client:
        listing = client.get("/admin/keys").text
    assert key not in listing, "the key list re-displays a secret"
    # The prefix is shown, so a key can be told apart from its siblings.
    assert key[len(credentials.API_KEY_PREFIX) : len(credentials.API_KEY_PREFIX) + 8] in listing


def test_a_key_cannot_exceed_the_scopes_it_was_given(attacker):
    """A key scoped to portfolios alone must not read reports."""
    key = attacker.key(scopes=(Scope.PORTFOLIOS_READ,))
    with TestClient(app) as client:
        headers = {"Authorization": f"Bearer {key}"}
        assert client.get("/api/v1/portfolios", headers=headers).status_code == 200
        refused = client.get("/api/v1/reports", headers=headers)
        assert refused.status_code == 403
        assert refused.json()["error"]["code"] == "out_of_scope"


def test_a_key_cannot_exceed_its_owners_role(victim):
    """Intersection, not union: demoting the owner narrows every key they hold."""
    email = f"keyviewer-{victim.slug}@ramos.test"
    ensure_account(email, role=Role.VIEWER, tenant_slug=victim.slug)
    with signed_in(email, tenant_slug=victim.slug) as client:
        # A viewer cannot manage keys at all, which is the first barrier.
        assert client.get("/admin/keys", follow_redirects=False).status_code == 403

    # And in the model: a viewer's key with a scenario scope grants no scenario run.
    from ramos.platform.types import Permission, Tenant, User, principal_for_key

    principal = principal_for_key(
        User(id="u", email=email),
        Tenant(id=victim.tenant_id, slug=victim.slug, name="V"),
        Role.VIEWER,
        [Scope.SCENARIOS_RUN],
    )
    assert Permission.SCENARIO_RUN not in principal.permissions
    assert Permission.PORTFOLIO_READ in principal.permissions


def test_a_key_does_not_open_the_browser_application(attacker):
    """§34: the internal surface is not part of the public one."""
    key = attacker.key()
    with TestClient(app) as client:
        headers = {"Authorization": f"Bearer {key}"}
        assert client.get("/api/portfolios", headers=headers).status_code == 401
        assert client.get("/", headers=headers, follow_redirects=False).status_code == 303
        assert (
            client.post("/monitoring/rules", headers=headers, follow_redirects=False).status_code
            in (303, 401, 403)
        )


def test_a_forged_key_is_refused():
    with TestClient(app) as client:
        for forged in (
            "ramos_sk_" + "a" * 43,
            "Bearer nonsense",
            "ramos_sk_short",
            "",
        ):
            response = client.get(
                "/api/v1/portfolios", headers={"Authorization": f"Bearer {forged}"}
            )
            assert response.status_code == 401


def test_a_key_belonging_to_a_removed_member_stops_working(victim):
    """A key must not outlive its owner's membership."""
    email = f"leaver-{victim.slug}@ramos.test"
    ensure_account(email, role=Role.ADMIN, tenant_slug=victim.slug)
    with signed_in(email, tenant_slug=victim.slug) as client:
        response = client.post(
            "/admin/keys",
            data={
                "name": "leaver",
                "scopes": [Scope.PORTFOLIOS_READ.value],
                "csrf_token": csrf(client, "/admin/keys"),
            },
            follow_redirects=False,
        )
        key = _issued_secret(response)

    with TestClient(app) as client:
        headers = {"Authorization": f"Bearer {key}"}
        assert client.get("/api/v1/portfolios", headers=headers).status_code == 200

        from ramos.platform.types import MembershipStatus

        with unscoped_session() as conn:
            user = pstore.user_by_email(conn, email)
            pstore.upsert_membership(
                conn,
                tenant_id=victim.tenant_id,
                user_id=user.id,
                role=Role.ADMIN,
                status=MembershipStatus.SUSPENDED,
            )
        assert client.get("/api/v1/portfolios", headers=headers).status_code == 401


# ======================================================================== MCP


def _mcp(key: str, messages: list[dict]) -> list[dict]:
    import os

    from ramos.mcp import server as mcp

    previous = os.environ.get(mcp.KEY_ENV)
    os.environ[mcp.KEY_ENV] = key
    try:
        out = io.StringIO()
        mcp.serve(
            stdin=io.StringIO("\n".join(json.dumps(m) for m in messages)), stdout=out
        )
        return [json.loads(line) for line in out.getvalue().strip().splitlines()]
    finally:
        if previous is None:
            os.environ.pop(mcp.KEY_ENV, None)
        else:
            os.environ[mcp.KEY_ENV] = previous


def test_mcp_ignores_a_tenant_supplied_by_the_model(victim, attacker):
    """§44: identity comes from the credential; a model asserting one is data."""
    key = attacker.key()
    replies = _mcp(
        key,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "list_portfolios",
                    "arguments": {
                        "tenant_id": victim.tenant_id,
                        "user_id": victim.user_id,
                    },
                },
            }
        ],
    )
    text = replies[0]["result"]["content"][0]["text"]
    assert attacker.portfolio_id in text
    assert victim.portfolio_id not in text
    assert "Victim book" not in text


def test_mcp_cannot_read_another_workspaces_object(victim, attacker):
    key = attacker.key()
    replies = _mcp(
        key,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "get_portfolio",
                    "arguments": {"portfolio_id": victim.portfolio_id},
                },
            }
        ],
    )
    result = replies[0]["result"]
    assert result["isError"] is True
    assert "No such portfolio" in result["content"][0]["text"]


def test_mcp_exposes_no_dangerous_tool(attacker):
    """§42: no SQL, no filesystem, no shell, no arbitrary execution."""
    replies = _mcp(
        attacker.key(), [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}]
    )
    names = {t["name"] for t in replies[0]["result"]["tools"]}
    for forbidden in ("sql", "query", "exec", "shell", "file", "read", "eval", "write"):
        offending = {n for n in names if forbidden in n and n != "read_report"}
        assert not offending, f"a tool named for {forbidden!r}: {offending}"


def test_every_mcp_tool_is_read_only(attacker):
    """§43: this build exposes no mutation tool at all."""
    replies = _mcp(
        attacker.key(), [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}]
    )
    names = {t["name"] for t in replies[0]["result"]["tools"]}
    assert not {
        n
        for n in names
        if any(v in n for v in ("create", "save", "update", "delete", "adopt", "generate"))
    }
    # And the tools it does expose leave the database as they found it.
    with tenant_scope(attacker.tenant_id), session() as conn:
        before = conn.execute("SELECT count(*) FROM portfolio_version").fetchone()[0]
    _mcp(
        attacker.key(),
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "get_analytics",
                    "arguments": {"portfolio_id": attacker.portfolio_id},
                },
            }
        ],
    )
    with tenant_scope(attacker.tenant_id), session() as conn:
        after = conn.execute("SELECT count(*) FROM portfolio_version").fetchone()[0]
    assert before == after


def test_mcp_refuses_a_revoked_key(attacker):
    key = attacker.key()
    with session(tenant_id=attacker.tenant_id) as conn:
        row = pstore.load_api_key(conn, credentials.api_key_hash(key))
        pstore.revoke_api_key(conn, key_id=row["id"], tenant_id=attacker.tenant_id)
    import os

    from ramos.mcp import server as mcp

    os.environ[mcp.KEY_ENV] = key
    try:
        out = io.StringIO()
        code = mcp.serve(stdin=io.StringIO(""), stdout=out)
        assert code == 2, "a revoked key started a server"
    finally:
        os.environ.pop(mcp.KEY_ENV, None)


def test_mcp_records_what_it_did(attacker):
    _mcp(
        attacker.key(),
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "list_portfolios", "arguments": {}},
            }
        ],
    )
    with unscoped_session() as conn:
        rows = pstore.read_audit(
            conn, attacker.tenant_id, limit=20, action="mcp.list_portfolios"
        )
    assert rows, "an MCP tool call left no audit trail"


# ========================================================== errors and leakage


def test_no_response_carries_a_stack_trace_or_a_dsn(victim):
    with signed_in(victim.email, tenant_slug=victim.slug) as client:
        pages = [
            client.get(p).text
            for p in ("/", "/portfolios", "/settings", "/reports", "/admin/audit")
        ]
    for text in pages:
        lowered = text.lower()
        for leak in ("traceback (most recent", "postgresql://", "psycopg.errors", "$argon2"):
            assert leak not in lowered, f"a screen leaks {leak!r}"


def test_the_settings_screen_does_not_publish_the_deployment(victim):
    """It is behind a login, and it still must not hand over infrastructure."""
    with signed_in(victim.email, tenant_slug=victim.slug) as client:
        text = client.get("/settings").text
    assert "postgresql://" not in text
    assert not re.search(r"\bpassword\s*[:=]\s*\S", text, re.I)


def test_a_public_api_failure_names_no_internal_detail(attacker):
    key = attacker.key()
    with TestClient(app) as client:
        response = client.get(
            "/api/v1/portfolios/not-a-uuid-at-all", headers={"Authorization": f"Bearer {key}"}
        )
    body = response.json()
    assert set(body["error"]) == {"code", "message", "request_id"}
    lowered = json.dumps(body).lower()
    for leak in ("traceback", "psycopg", "select ", "line "):
        assert leak not in lowered


# ================================================================== injection


def test_a_hostile_portfolio_name_is_escaped_not_executed(victim):
    """§76: user text is rendered as text."""
    hostile = "<script>alert(1)</script>&\"'"
    draft = PortfolioDraft(
        name=hostile,
        construction_mode=ConstructionMode.WEIGHT_MODEL,
        holdings=(Holding(ticker="SPY", target_weight=1.0, side=Side.LONG),),
    )
    with tenant_scope(victim.tenant_id), session() as conn:
        portfolio_store.create_portfolio(conn, victim.user_id, draft)

    with signed_in(victim.email, tenant_slug=victim.slug) as client:
        text = client.get("/portfolios").text
    assert "<script>alert(1)</script>" not in text
    assert "&lt;script&gt;" in text


def test_a_hostile_identifier_does_not_reach_the_database(victim):
    """§77: parameterised queries, asserted through the routes that take an id."""
    payloads = [
        "'; DROP TABLE portfolio; --",
        "1 OR 1=1",
        "%' OR '1'='1",
        "../../etc/passwd",
    ]
    with signed_in(victim.email, tenant_slug=victim.slug) as client:
        for payload in payloads:
            response = client.get(f"/api/portfolios/{payload}", follow_redirects=False)
            assert response.status_code in (403, 404, 422), (
                f"{payload!r} answered {response.status_code}"
            )

    with unscoped_session() as conn:
        alive = conn.execute(
            "SELECT count(*) FROM information_schema.tables WHERE table_name = 'portfolio'"
        ).fetchone()[0]
    assert alive == 1, "the portfolio table is gone"


# ==================================================== the optimizer's boundary


def test_the_optimizer_never_writes_by_itself(victim):
    """§50: a proposal is not an instruction, and running one changes nothing."""
    with tenant_scope(victim.tenant_id), session() as conn:
        before = conn.execute(
            "SELECT count(*) FROM portfolio_version WHERE portfolio_id = %s",
            (victim.portfolio_id,),
        ).fetchone()[0]

    with signed_in(victim.email, tenant_slug=victim.slug) as client:
        for objective in ("min_variance", "risk_parity"):
            client.get(
                f"/strategies?portfolio={victim.portfolio_id}&objective={objective}"
            )
            client.get(
                f"/api/portfolios/{victim.portfolio_id}/optimize?objective={objective}"
            )

    with tenant_scope(victim.tenant_id), session() as conn:
        after = conn.execute(
            "SELECT count(*) FROM portfolio_version WHERE portfolio_id = %s",
            (victim.portfolio_id,),
        ).fetchone()[0]
    assert before == after, "optimising created a version nobody asked for"


def test_a_foreign_portfolio_cannot_be_optimised(victim, attacker):
    with signed_in(attacker.email, tenant_slug=attacker.slug) as client:
        response = client.get(
            f"/api/portfolios/{victim.portfolio_id}/optimize", follow_redirects=False
        )
    assert response.status_code in (403, 404)


def test_adopting_a_proposal_creates_an_ordinary_version(victim):
    """The one path from a proposal into a portfolio, end to end.

    In its own workspace, deliberately. An earlier hand-run of this flow was
    pointed at the operator's real book and left six versions behind it — which
    moved the current version number, and every Phase 2/4/5 config hash with it,
    because the stamp identifies the version. The regression pins failed for
    exactly the right reason and the cause was the test, not the code.
    """
    import re

    with signed_in(victim.email, tenant_slug=victim.slug) as client:
        before = client.get(f"/api/portfolios/{victim.portfolio_id}/versions").json()

        page = client.get(
            f"/strategies?portfolio={victim.portfolio_id}"
            "&objective=min_variance&max_weight=100"
        ).text
        weights = re.search(r'name="weights" value="([^"]+)"', page)
        config = re.search(r'name="config_hash" value="([^"]+)"', page)
        assert weights and config, "the proposal offered nothing to adopt"

        response = client.post(
            "/strategies/adopt",
            data={
                "portfolio": victim.portfolio_id,
                "objective": "min_variance",
                "weights": weights.group(1),
                "config_hash": config.group(1),
                "csrf_token": csrf(client, f"/strategies?portfolio={victim.portfolio_id}"),
            },
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert "done=" in response.headers["location"], response.headers["location"]

        after = client.get(f"/api/portfolios/{victim.portfolio_id}/versions").json()

    assert len(after) == len(before) + 1, "adopting did not create exactly one version"

    # The version it came from is untouched, and the new one is an ordinary
    # Phase 1 version carrying a note that says where it came from.
    with tenant_scope(victim.tenant_id), session() as conn:
        rows = conn.execute(
            """
            SELECT version_no, is_current, note
              FROM portfolio_version
             WHERE portfolio_id = %s
             ORDER BY version_no
            """,
            (victim.portfolio_id,),
        ).fetchall()
    assert rows[0][1] is False, "the source version is no longer current"
    assert rows[-1][1] is True
    assert "Minimum variance proposal adopted" in (rows[-1][2] or "")
    assert "risk model" in (rows[-1][2] or "")


def test_a_proposal_cannot_be_adopted_into_another_workspace(victim, attacker):
    with signed_in(attacker.email, tenant_slug=attacker.slug) as client:
        response = client.post(
            "/strategies/adopt",
            data={
                "portfolio": victim.portfolio_id,
                "objective": "min_variance",
                "weights": "SPY:0.6,QQQ:0.4",
                "config_hash": "whatever",
                "csrf_token": csrf(client),
            },
            follow_redirects=False,
        )
    assert response.status_code == 303
    assert "error=" in response.headers["location"]

    with tenant_scope(victim.tenant_id), session() as conn:
        count = conn.execute(
            "SELECT count(*) FROM portfolio_version WHERE portfolio_id = %s",
            (victim.portfolio_id,),
        ).fetchone()[0]
    assert count <= 2, "another workspace wrote a version into this portfolio"
