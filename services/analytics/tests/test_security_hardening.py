"""Regressions for the pre-production hardening pass.

One test per control that was added or corrected before this application became
reachable from the Internet. Every one of them fails against the code as it stood
at the start of that pass — which is the only property that makes a security test
worth having, because a test that passes both before and after a fix is testing
something else.

The file is split by what a test needs. The pure half runs with no database and
no network; the authenticated half needs both a database and a real sign-in,
because `tests/authenticated.py` deliberately provides no bypass.
"""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi", reason="fastapi not installed")

from fastapi.testclient import TestClient  # noqa: E402

from ramos.api.app import app  # noqa: E402
from ramos.config import Security  # noqa: E402
from tests.authenticated import csrf, needs_db, signed_in  # noqa: E402


# ============================================================ configuration
#
# No database, no network: these are about what the process refuses to be.


def _cfg(**overrides) -> Security:
    """A Security config with explicit values, bypassing the environment.

    The dataclass reads `os.environ` in its field defaults, which are evaluated
    once at import. Constructing one directly is how a test states the deployment
    it means rather than the one the developer's `.env` happens to describe.
    """
    base = {
        "session_secret": "x" * 32,
        "environment": "production",
        "allowed_hosts": ("ramos.example.com",),
    }
    base.update(overrides)
    return Security(**base)


def test_production_refuses_to_start_without_a_session_secret():
    """§6: the secret that signs every CSRF token is not optional in production.

    It was enforced on first *use*, not at startup, so a misconfigured deployment
    booted green and 500ed on the first page anybody opened.
    """
    with pytest.raises(RuntimeError) as raised:
        _cfg(session_secret="").check_startup()
    assert "RAMOS_SESSION_SECRET" in str(raised.value)


def test_production_refuses_to_start_without_an_allowed_host_list():
    """§62: a process that answers to any Host answers to a name an attacker chose."""
    with pytest.raises(RuntimeError) as raised:
        _cfg(allowed_hosts=()).check_startup()
    assert "RAMOS_ALLOWED_HOSTS" in str(raised.value)


def test_development_is_allowed_to_run_without_either():
    """The strictness is about deployments, not about laptops."""
    _cfg(environment="development", session_secret="", allowed_hosts=()).check_startup()


def test_a_samesite_value_a_browser_would_ignore_is_refused():
    """A misspelt SameSite is not a weaker policy, it is *no* policy — the browser
    discards the attribute silently, so nothing anywhere reports it."""
    problems = _cfg(cookie_samesite="lax; Secure").validate()
    assert any("SAMESITE" in p for p in problems)


def test_samesite_none_without_secure_is_refused():
    """Browsers reject the pair outright, so the session cookie would vanish."""
    problems = _cfg(environment="development", cookie_samesite="none").validate()
    assert any("Secure" in p for p in problems)


def test_hsts_starts_conservative():
    """§23: `includeSubDomains` and `preload` are commitments that outlive the
    deployment that makes them, so neither is on by default."""
    header = _cfg().hsts_header()
    assert "max-age=" in header
    assert "includeSubDomains" not in header
    assert "preload" not in header


def test_hsts_extensions_turn_on_when_asked_for():
    header = _cfg(
        hsts_max_age=31_536_000, hsts_include_subdomains=True, hsts_preload=True
    ).hsts_header()
    assert header == "max-age=31536000; includeSubDomains; preload"


def test_preload_without_subdomains_is_reported():
    """The preload list will not accept that form, so the commitment is made
    without the benefit."""
    problems = _cfg(hsts_preload=True, hsts_include_subdomains=False).validate()
    assert any("PRELOAD" in p for p in problems)


def test_hsts_can_be_switched_off_entirely():
    assert _cfg(hsts_max_age=0).hsts_header() == ""


def test_login_origins_default_to_the_allowed_hosts():
    """One list to configure, so the two cannot drift apart."""
    assert _cfg(allowed_hosts=("a.example.com", "b.example.com")).origins == (
        "https://a.example.com",
        "https://b.example.com",
    )


# ================================================== the forwarded-address rule


def _ip(headers: dict[str, str], **cfg_overrides) -> str:
    from ramos.api import security as sec

    import ramos.config as config_module

    original = config_module.settings.security
    object.__setattr__(config_module.settings, "security", _cfg(**cfg_overrides))
    try:
        from starlette.datastructures import Headers

        scope = {"client": ("10.0.0.9", 51234)}
        return sec._client_ip(scope, Headers(headers))
    finally:
        object.__setattr__(config_module.settings, "security", original)


def test_a_forwarding_header_is_ignored_unless_a_proxy_is_declared():
    """Off by default. Believing it without a proxy in front lets any caller
    choose their apparent address and step around the login throttle entirely."""
    assert _ip({"x-forwarded-for": "1.2.3.4"}) == "10.0.0.9"


def test_the_forged_left_hand_of_x_forwarded_for_is_not_believed():
    """The header is *appended* to, so its leftmost entry is whatever the caller
    sent. With one trusted hop the rightmost is the address that proxy actually
    saw — this is the difference between a throttle and a decoration."""
    got = _ip(
        {"x-forwarded-for": "9.9.9.9, 203.0.113.7"},
        trust_forwarded_for=True,
        trusted_proxy_hops=1,
    )
    assert got == "203.0.113.7"


def test_two_trusted_hops_read_one_further_left():
    got = _ip(
        {"x-forwarded-for": "9.9.9.9, 203.0.113.7, 172.16.0.1"},
        trust_forwarded_for=True,
        trusted_proxy_hops=2,
    )
    assert got == "203.0.113.7"


def test_an_overwritten_edge_header_is_preferred():
    """`cf-connecting-ip` is replaced by the edge on every request, so unlike
    X-Forwarded-For it cannot carry a caller-supplied prefix at all."""
    got = _ip(
        {"cf-connecting-ip": "198.51.100.4", "x-forwarded-for": "9.9.9.9"},
        client_ip_header="cf-connecting-ip",
        trust_forwarded_for=True,
    )
    assert got == "198.51.100.4"


def test_trusting_a_header_with_no_hops_is_reported():
    problems = _cfg(trust_forwarded_for=True, trusted_proxy_hops=0).validate()
    assert any("TRUSTED_PROXY_HOPS" in p for p in problems)


# ================================================================ the headers
#
# Read off a real response, because a header dict that is never attached is not
# a header.


@pytest.fixture(scope="module")
def anonymous() -> TestClient:
    return TestClient(app)


def test_every_response_carries_the_security_headers(anonymous):
    """§21/§60. Asserted on the sign-in page, which is the one screen an
    unauthenticated attacker reaches, and therefore the one that matters."""
    headers = anonymous.get("/login").headers
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["x-frame-options"] == "DENY"
    assert headers["referrer-policy"] == "same-origin"
    assert headers["cross-origin-opener-policy"] == "same-origin"
    assert headers["cross-origin-resource-policy"] == "same-origin"
    assert "permissions-policy" in headers, "the header was missing entirely"


def test_the_permissions_policy_denies_the_powerful_features(anonymous):
    policy = anonymous.get("/login").headers["permissions-policy"]
    for feature in ("camera", "microphone", "geolocation", "payment", "usb"):
        assert f"{feature}=()" in policy, f"{feature} is not denied"


def test_the_csp_forbids_framing_and_inline_script(anonymous):
    """§21: `frame-ancestors 'none'` is the clickjacking control that
    X-Frame-Options only approximates, and `unsafe-inline` would give away most
    of what the policy is for."""
    csp = anonymous.get("/login").headers["content-security-policy"]
    assert "frame-ancestors 'none'" in csp
    assert "base-uri 'none'" in csp
    assert "object-src 'none'" in csp
    assert "form-action 'self'" in csp
    assert "'unsafe-inline'" not in csp.split("style-src")[0], (
        "script-src permits inline script"
    )


def test_no_cors_headers_are_ever_emitted(anonymous):
    """§20. There is no CORSMiddleware, and that is the correct posture rather
    than an omission: with no `Access-Control-Allow-Origin`, a browser refuses to
    let another origin read any response from this application. The test exists
    so that adding one becomes a deliberate act."""
    headers = anonymous.get("/login").headers
    assert not [h for h in headers if h.lower().startswith("access-control-")]


def test_a_cross_origin_request_gets_no_permission_to_read(anonymous):
    response = anonymous.get("/login", headers={"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in response.headers


# ============================================================== the host check


def test_a_foreign_host_header_is_refused():
    """§62: without this the application answers to any name pointed at it."""
    import ramos.config as config_module

    original = config_module.settings.security
    object.__setattr__(config_module.settings, "security", _cfg())
    try:
        client = TestClient(app)
        good = client.get("/login", headers={"Host": "ramos.example.com"})
        bad = client.get("/login", headers={"Host": "attacker.example"})
    finally:
        object.__setattr__(config_module.settings, "security", original)
    assert good.status_code == 200
    assert bad.status_code == 421


def test_the_host_check_ignores_the_port():
    """A host list is a list of names. Making an operator enumerate
    `example.com` and `example.com:443` separately is how one goes missing."""
    from ramos.api.security import _host_allowed
    from starlette.datastructures import Headers
    import ramos.config as config_module

    original = config_module.settings.security
    object.__setattr__(config_module.settings, "security", _cfg())
    try:
        assert _host_allowed(Headers({"host": "ramos.example.com:8443"}))
        assert not _host_allowed(Headers({"host": "other.example.com:8443"}))
    finally:
        object.__setattr__(config_module.settings, "security", original)


# =========================================================== the body-size cap


def test_an_oversized_body_is_refused_before_it_is_read(anonymous):
    """§28: the host is one computer with no worker queue, so an unbounded body
    is an unbounded allocation. Refused on the declared length, so none of it is
    read."""
    from ramos.config import settings

    over = settings.security.max_request_bytes + 1
    response = anonymous.post(
        "/login",
        content=b"x" * 64,
        headers={"Content-Length": str(over), "Content-Type": "application/octet-stream"},
    )
    assert response.status_code == 413


def test_an_ordinary_form_post_is_not_refused(anonymous):
    """The cap must not be so tight that the application stops working. A failed
    sign-in is a 401 — the point is that it reached the handler at all."""
    response = anonymous.post(
        "/login",
        data={"email": "nobody@example.com", "password": "wrong-password-entirely"},
        follow_redirects=False,
    )
    assert response.status_code != 413


# ================================================== the public attack surface


def test_the_health_probe_tells_an_anonymous_caller_nothing_but_liveness(anonymous):
    """§53. It used to return the engine version, whether a vendor key was
    configured, the analytic conventions, and — on a bad day — the driver's own
    connection error, which names the host, the port and the rejected role."""
    body = anonymous.get("/api/health").json()
    assert set(body) == {"status"}
    assert body["status"] in {"ok", "degraded"}


def test_the_detailed_health_view_requires_a_sign_in(anonymous):
    response = anonymous.get("/api/health/detail", follow_redirects=False)
    assert response.status_code in (401, 303, 307)


def test_the_unauthenticated_surface_is_only_what_it_should_be():
    """§77. The list of routes reachable with no credential at all, asserted as a
    set so that adding one is a deliberate act with a test to change."""
    from ramos.platform.routes import ACCESS, Access

    public = {
        (method, path)
        for (method, path), rule in ACCESS.items()
        if rule.access is Access.PUBLIC
    }
    assert public == {
        ("GET", "/login"),
        ("POST", "/login"),
        # The second factor. No SESSION is required because none exists until a
        # code is verified; a live challenge cookie is what actually gates them,
        # and neither can create or modify an account.
        ("GET", "/login/mfa"),
        ("POST", "/login/mfa"),
        ("GET", "/api/health"),
        ("GET", "/api/v1"),
    }


def test_every_route_the_application_serves_is_classified():
    """§10/§77: the inventory is fail-closed, so an unclassified route is refused
    at runtime. This asserts the inventory is actually complete, which is the
    difference between refusing safely and refusing constantly."""
    from ramos.platform.routes import access_for

    missing = []
    for route in app.routes:
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None) or set()
        if not path or path.startswith("/static"):
            continue
        for method in methods - {"HEAD", "OPTIONS"}:
            if access_for(method, path) is None:
                missing.append(f"{method} {path}")
    assert not missing, f"unclassified routes: {missing}"


# ==================================================== escaping, at the sink
#
# The application escapes on the way out of Python. This is about the one place
# a value crossed a second boundary without being escaped again.


def test_the_chart_tooltip_builds_nodes_rather_than_markup():
    """A series label is a model's own name — free text somebody typed.

    The server escapes it into `data-label`, correctly. But `getAttribute`
    returns the value the parser *decoded*, so concatenating that into
    `innerHTML` parsed it a second time, as markup. Hovering the chart on
    `/models/{id}/stats` was enough to fire it.

    Asserted against the source because the sink is what matters: there is no
    escaping helper to check, the fix is that the dangerous sink is gone.
    """
    import re
    from pathlib import Path

    import ramos.api.design as design

    js = (Path(design.STATIC_DIR) / "js" / "chart.js").read_text(encoding="utf-8")
    # Comments stripped first — the fix's own explanation names the sink it
    # removed, and a test that cannot tell code from prose about code would fail
    # on the commit that fixed it.
    code = re.sub(r"/\*.*?\*/", "", js, flags=re.S)
    code = re.sub(r"^\s*//.*$", "", code, flags=re.M)
    assert "innerHTML" not in code, (
        "chart.js writes innerHTML again; the tooltip must be built with "
        "createElement and textContent, because its inputs are decoded "
        "attribute values"
    )
    assert "textContent" in code


def test_the_security_lookup_escapes_what_it_interpolates():
    """The one other place the frontend builds markup from a JSON response
    rather than from the server's own rendered HTML."""
    from pathlib import Path

    import ramos.api.design as design

    js = (Path(design.STATIC_DIR) / "js" / "app.js").read_text(encoding="utf-8")
    assert "${attr(s.name" in js and "${attr(s.ticker)}" in js


# =============================================================== input bounds


@pytest.mark.parametrize(
    "payload, why",
    [
        ({"name": "x", "unexpected_field": 1}, "an undeclared field"),
        ({"name": "x" * 500}, "an over-long name"),
        ({"name": "x", "holdings": [{"ticker": "SPY"}] * 501}, "too many holdings"),
        ({"name": "x", "holdings": [{"ticker": "S" * 40}]}, "an over-long ticker"),
        ({"name": ""}, "an empty name"),
    ],
)
def test_the_portfolio_model_refuses_what_it_should(payload, why):
    """§25/§59. Every one of these was accepted before."""
    from pydantic import ValidationError

    from ramos.api.portfolios import PortfolioIn

    with pytest.raises(ValidationError):
        PortfolioIn(**payload)


def test_an_ordinary_portfolio_still_validates():
    """The bounds must be far enough above a real book to be invisible."""
    from ramos.api.portfolios import PortfolioIn

    model = PortfolioIn(
        name="Model 1",
        description="A real book.",
        holdings=[{"ticker": "SPY", "target_weight": 0.6}] * 19,
    )
    assert len(model.holdings) == 19


def test_a_custom_shock_cannot_name_unlimited_securities():
    """Covariance propagation solves `Σ_US Σ_SS⁻¹ s` jointly, so the elimination
    is cubic in the number named — this bounds the exponent, not the size."""
    from pydantic import ValidationError

    from ramos.api.portfolios import MAX_SHOCKS, ShockIn

    ShockIn(shocks={str(i): 0.1 for i in range(10)})
    with pytest.raises(ValidationError):
        ShockIn(shocks={str(i): 0.1 for i in range(MAX_SHOCKS + 1)})


# ===================================================== authenticated / needs DB


@needs_db
def test_the_public_api_refuses_a_session_cookie():
    """§34/§58: `/api/v1` is a separate surface with a separate credential.

    A cookie used to authenticate it, which was not an authorization hole — the
    permission check and the tenant scope both still ran — but it bypassed
    everything built *around* that surface: `publicapi._guard` returns
    immediately for a non-key caller, so those requests were counted by neither
    rate limit and the per-key audit trail recorded nothing.
    """
    with signed_in() as client:
        response = client.get("/api/v1/portfolios", follow_redirects=False)
    assert response.status_code == 401


@needs_db
def test_the_contract_route_stays_reachable():
    """It is public on purpose — a caller needs to discover the version before
    they have a key. It must not have been caught by the change above."""
    assert TestClient(app).get("/api/v1").status_code == 200


@needs_db
def test_a_correct_password_with_no_workspace_says_nothing_different():
    """§65: this branch is reached only *after* a password verifies, so a distinct
    message here answers "is this password correct?" for an account that cannot
    sign in — which is the question credential-stuffing asks."""
    import uuid

    from ramos.db.engine import unscoped_session
    from ramos.db import platform as pstore
    from ramos.platform.types import MembershipStatus, Role
    from tests.authenticated import TEST_PASSWORD, ensure_account, unique_tenant

    slug = unique_tenant("Orphan")
    email = f"{slug}@ramos.test"
    user_id, tenant_id = ensure_account(email, role=Role.OWNER, tenant_slug=slug)
    with unscoped_session() as conn:
        conn.execute(
            "UPDATE tenant_membership SET status = %s WHERE user_id = %s",
            (MembershipStatus.SUSPENDED.value, user_id),
        )

    client = TestClient(app)
    right_password = client.post(
        "/login", data={"email": email, "password": TEST_PASSWORD}, follow_redirects=False
    )
    wrong_password = client.post(
        "/login",
        data={"email": email, "password": "definitely-not-the-password"},
        follow_redirects=False,
    )
    unknown_account = client.post(
        "/login",
        data={"email": f"{uuid.uuid4()}@ramos.test", "password": "anything-at-all"},
        follow_redirects=False,
    )

    assert right_password.status_code == wrong_password.status_code
    assert wrong_password.status_code == unknown_account.status_code
    assert "not a member" not in right_password.text.lower(), (
        "the response distinguishes a correct password from an incorrect one"
    )
    assert "workspace" not in right_password.text.lower().split("<title>")[0]


@needs_db
def test_the_session_cookie_carries_httponly_and_samesite():
    """§14. Secure is asserted separately, because it is off in development by
    design and this suite runs there."""
    from ramos.config import settings

    with signed_in() as client:
        jar = client.cookies.jar
        cookie = next(
            c for c in jar if c.name == settings.security.cookie_name
        )
    assert cookie.has_nonstandard_attr("HttpOnly")
    assert (cookie.get_nonstandard_attr("SameSite") or "").lower() == "lax"


def test_the_cookie_is_secure_in_every_environment_but_development():
    """The decision is made from configuration, never from what the request
    looked like — that reasoning hands it to whoever controls the request."""
    assert _cfg().cookie_secure is True
    assert _cfg(environment="development").cookie_secure is False


@needs_db
def test_a_state_changing_post_without_a_csrf_token_is_refused():
    """§19.

    `signed_in()` attaches a valid CSRF header by default, so the token has to be
    removed for this to be a test of anything. That convenience is exactly why
    the test is worth writing explicitly: every other authenticated test in the
    suite passes the check without meaning to.
    """
    with signed_in() as client:
        del client.headers["x-csrf-token"]
        body = {
            "name": "csrf probe",
            "holdings": [{"ticker": "SPY", "target_weight": 1.0}],
        }
        without = client.post("/api/portfolios", json=body, follow_redirects=False)
        # And the same request with the token is accepted, so the refusal above is
        # the token's doing rather than something else rejecting the payload.
        client.headers["x-csrf-token"] = csrf(client)
        with_token = client.post("/api/portfolios", json=body, follow_redirects=False)
        # Cleaned up, because the positive half really does create a portfolio.
        # `test_risk_api` and `test_scenario_api` both take `portfolios[0]` as
        # their subject, so a book this module leaves behind is a book those
        # modules may analyse — which is exactly how a stray fixture once broke
        # twenty-five tests in two other files.
        created = with_token.json().get("id") if with_token.status_code < 300 else None
        if created:
            client.delete(f"/api/portfolios/{created}", follow_redirects=False)
    assert without.status_code == 403, "a state change was accepted with no token"
    assert with_token.status_code in (200, 201)


@needs_db
def test_a_sign_in_from_another_origin_is_refused():
    """§19: `POST /login` cannot carry a CSRF token — there is no session yet to
    bind one to — so an origin check is the compensating control. Without it a
    cross-site post signs a victim into the *attacker's* workspace, where the
    work they then do is readable by the attacker."""
    import ramos.config as config_module
    from tests.authenticated import TEST_PASSWORD

    original = config_module.settings.security
    object.__setattr__(config_module.settings, "security", _cfg())
    try:
        client = TestClient(app)
        response = client.post(
            "/login",
            data={"email": "someone@ramos.test", "password": TEST_PASSWORD},
            headers={"Host": "ramos.example.com", "Origin": "https://evil.example"},
            follow_redirects=False,
        )
    finally:
        object.__setattr__(config_module.settings, "security", original)
    assert response.status_code == 403


# ================================================ the Bloomberg master workbook
#
# §30/§66/§76. The one file in this system that must never be reachable.


def test_no_route_serves_a_file_from_a_caller_supplied_path():
    """The two `FileResponse` handlers name their file as a literal. There is no
    path parameter to sanitize, which is a stronger property than sanitizing one
    correctly."""
    import inspect

    from ramos.api import app as app_module

    for name in ("architecture_doc", "findings_doc"):
        handler = getattr(app_module, name)
        assert not inspect.signature(handler).parameters, (
            f"{name} takes a parameter; it used to take none, and a filename "
            "from a caller is how a docs route becomes a file-read primitive"
        )


@pytest.mark.parametrize(
    "path",
    [
        "/data/master_bloomberg_enrichment.xlsx",
        "/static/../../../data/master_bloomberg_enrichment.xlsx",
        "/static/..%2f..%2f..%2fdata%2fmaster_bloomberg_enrichment.xlsx",
        "/files/master.xlsx",
        "/download/master.xlsx",
        "/exports/master.xlsx",
        "/.env",
        "/static/../../../../.env",
        "/.git/config",
    ],
)
def test_the_master_workbook_and_the_secrets_are_not_reachable(anonymous, path):
    """Nothing here should exist. Asserted as "not a 200 carrying a file" rather
    than as a specific status, because the honest answer differs by shape — some
    of these do not route at all, and some are refused by the middleware first."""
    response = anonymous.get(path, follow_redirects=False)
    assert response.status_code != 200, f"{path} was served"
    body = response.content[:4]
    assert body[:2] != b"PK", f"{path} returned a zip — an xlsx is a zip"
    assert b"RAMOS_SESSION_SECRET" not in response.content
    assert b"UW_API_KEY" not in response.content


def test_the_static_mount_cannot_list_a_directory(anonymous):
    """`html=False` on the mount, so a missing asset 404s rather than quietly
    serving an index."""
    assert anonymous.get("/static/").status_code in (404, 405)
    assert anonymous.get("/static/css/").status_code in (404, 405)


def test_the_master_workbook_path_comes_from_the_environment_only():
    """§66/§67: the browser must never be able to name the file this reads.

    Asserted on the signature, because the property is that there is no request
    input in it at all — the only arguments are a tenant id the server resolved
    and an environment variable.
    """
    import inspect

    from ramos.pipeline.enrichment import workbook_path

    params = set(inspect.signature(workbook_path).parameters)
    assert params <= {"tenant_id"}, (
        f"workbook_path grew a parameter: {params}. Every one of them is a value "
        "that must be proved not to come from a request."
    )


def test_a_tenant_id_cannot_escape_the_data_directory():
    """The tenant id is server-resolved, but it does reach a filename. Only the
    first hyphen-delimited segment is used, so even a hostile value cannot
    contain a separator."""
    from pathlib import Path

    from ramos.pipeline.enrichment import workbook_path

    hostile = "../../../../Windows/System32/evil-aaaa-bbbb"
    resolved = Path(workbook_path(hostile)).resolve()
    root = Path(workbook_path(None)).parent.resolve()
    assert resolved.parent == root, f"escaped to {resolved}"


# ==================================================================== the SSRF


def test_no_outbound_request_takes_a_url_from_a_caller():
    """§32. The vendor client's base URL is configuration and every path is a
    literal plus a shape-checked ticker, so there is no user-controlled host
    anywhere. Asserted by requiring the ticker guard to still exist, because it
    is what stops a path from becoming a different endpoint."""
    from ramos.uw.client import _TICKER_SHAPE

    for bad in ("../economy/keys", "a/../../x", "http://169.254.169.254/", "a b", "x" * 40):
        assert not _TICKER_SHAPE.match(bad), f"{bad!r} passed the ticker guard"
    for good in ("SPY", "BRK.B", "^GSPC", "NVDA"):
        assert _TICKER_SHAPE.match(good), f"{good!r} was rejected"


# ================================================================== the tenancy


def test_the_api_key_table_is_covered_by_row_level_security():
    """Migration 011. It was the one tenant-owned table with a `tenant_id` and no
    policy — protected only by every query remembering its own predicate."""
    from ramos.db.engine import unscoped_session

    with unscoped_session() as conn:
        row = conn.execute(
            "SELECT relrowsecurity, relforcerowsecurity "
            "FROM pg_class WHERE relname = 'api_key'"
        ).fetchone()
    assert row == (True, True), (
        "api_key needs RLS *and* FORCE — this application connects as the role "
        "that owns its tables, and an owner is exempt from an unforced policy"
    )


test_the_api_key_table_is_covered_by_row_level_security = needs_db(
    test_the_api_key_table_is_covered_by_row_level_security
)


@needs_db
def test_a_scoped_query_with_no_predicate_sees_one_tenants_keys():
    """The property the migration buys: a future query that forgets its tenant
    predicate is caught by the database rather than by review.

    The subject is found by asking each tenant *in its own scope*, not by an
    unscoped `GROUP BY`. Migration 014 made that unscoped read return nothing, so
    the old form would have found no row and skipped -- passing for ever, on a
    database full of keys, while asserting nothing at all.
    """
    from ramos.db.engine import session, unscoped_session

    with unscoped_session() as conn:
        tenants = [str(t[0]) for t in conn.execute("SELECT id FROM tenant").fetchall()]

    subject = None
    for tenant_id in tenants:
        with session(tenant_id=tenant_id) as conn:
            if conn.execute("SELECT count(*) FROM api_key").fetchone()[0]:
                subject = tenant_id
                break
    if subject is None:
        pytest.skip("no api keys stored in any workspace")

    with session(tenant_id=subject) as conn:
        distinct = conn.execute(
            "SELECT count(DISTINCT tenant_id) FROM api_key"
        ).fetchone()[0]
    assert distinct == 1


@needs_db
def test_the_tenant_scope_survives_a_mid_session_commit():
    """Session-scoped, deliberately, and this test is the reason.

    It briefly became transaction-scoped, to stop a value surviving on a pooled
    socket into the next borrower. Postgres discards a transaction-local setting
    at every commit — so the first mid-session `commit()` unscoped the
    connection, and the next write failed with `new row violates row-level
    security policy`. Fail-closed, and completely opaque: a permissions error in
    a system whose permissions were correct.

    Work here commits part way through in real code and in thirty-five places in
    this suite, so the scope has to outlive a commit. If a connection pool is
    ever added, the scope must be re-established per transaction rather than
    this being reverted again.
    """
    from ramos.db.engine import connect

    scope = "11111111-2222-3333-4444-555555555555"
    conn = connect(tenant_id=scope)
    try:
        during = conn.execute(
            "SELECT current_setting('ramos.tenant_id', true)"
        ).fetchone()[0]
        conn.commit()
        after = conn.execute(
            "SELECT current_setting('ramos.tenant_id', true)"
        ).fetchone()[0]
    finally:
        conn.close()
    assert during == scope
    assert after == scope, "a commit unscoped the connection"


# ================================================================ the secrets


def test_no_secret_is_declared_in_the_example_environment_file():
    """§6: `.env.example` is committed, so every value in it is public."""
    from pathlib import Path

    from ramos.config import REPO_ROOT

    text = Path(REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, _, value = line.partition("=")
        if name.strip() in {"UW_API_KEY", "RAMOS_SESSION_SECRET", "RAMOS_MCP_API_KEY"}:
            assert not value.strip(), f"{name} has a value in .env.example"


def test_every_setting_the_code_reads_is_documented():
    """A setting nobody knows exists is a setting nobody sets, and the ones added
    in this pass are the difference between a hardened deployment and a default
    one."""
    import re
    from pathlib import Path

    from ramos.config import REPO_ROOT

    documented = set(
        re.findall(
            r"^([A-Z_]+)=",
            Path(REPO_ROOT / ".env.example").read_text(encoding="utf-8"),
            re.M,
        )
    )
    for name in (
        "RAMOS_ALLOWED_HOSTS",
        "RAMOS_ALLOWED_ORIGINS",
        "RAMOS_HSTS_MAX_AGE",
        "RAMOS_HSTS_INCLUDE_SUBDOMAINS",
        "RAMOS_HSTS_PRELOAD",
        "RAMOS_MAX_REQUEST_BYTES",
        "RAMOS_TRUSTED_PROXY_HOPS",
        "RAMOS_CLIENT_IP_HEADER",
        "RAMOS_COOKIE_SAMESITE",
        "RAMOS_SESSION_SECRET",
    ):
        assert name in documented, f"{name} is not in .env.example"


def test_password_hashing_is_argon2id_and_is_declared():
    """§12, and the declaration half of it: the module imports `argon2` at import
    scope and the package was in no dependency list, so a clean install produced
    an application that started and then failed the first time anybody signed in."""
    import tomllib
    from pathlib import Path

    from ramos.config import REPO_ROOT
    from ramos.platform import credentials

    hashed = credentials.hash_password("a-perfectly-ordinary-password")
    assert hashed.startswith("$argon2id$")
    assert credentials.verify_password(hashed, "a-perfectly-ordinary-password")
    assert not credentials.verify_password(hashed, "a-perfectly-ordinary-passwore")
    # Salted: the same password twice is never the same hash.
    assert hashed != credentials.hash_password("a-perfectly-ordinary-password")

    pyproject = tomllib.loads(
        Path(REPO_ROOT / "services/analytics/pyproject.toml").read_text(encoding="utf-8")
    )
    declared = " ".join(pyproject["project"]["dependencies"])
    assert "argon2" in declared, "argon2-cffi is imported but not declared"


# ============================================ findings from the review gates
#
# Three bugs in this pass's own changes, each found by a reviewer reading the
# code rather than by a test. Pinned here because each one is a control that
# looked present and was not.


def test_an_opaque_origin_is_refused_rather_than_waved_through():
    """The first version accepted `Origin: null` with no Referer, on the grounds
    that it was an absence of evidence.

    It is the opposite. An attacker's page cannot suppress the Origin header its
    browser adds, but one line — `<meta name="referrer" content="no-referrer">` —
    flattens it to `null` and suppresses Referer with it. So that exact pair is
    what the login-CSRF attack produces, and it was the one shape being allowed.
    """
    from starlette.datastructures import Headers

    import ramos.config as config_module
    from ramos.api.security import _origin_allowed

    original = config_module.settings.security
    object.__setattr__(config_module.settings, "security", _cfg())
    try:
        assert not _origin_allowed(Headers({"origin": "null"}))
        assert not _origin_allowed(Headers({"origin": "NULL"}))
        assert not _origin_allowed(Headers({"origin": "https://evil.example"}))
        assert _origin_allowed(Headers({"origin": "https://ramos.example.com"}))
        # A non-browser client sends no Origin at all, which Fetch says a browser
        # never does on a cross-site POST. Still accepted, or curl breaks.
        assert _origin_allowed(Headers({}))
        # Referer alone still resolves to an origin.
        assert _origin_allowed(Headers({"referer": "https://ramos.example.com/login"}))
        assert not _origin_allowed(Headers({"referer": "https://evil.example/x"}))
    finally:
        object.__setattr__(config_module.settings, "security", original)


def test_a_short_forwarded_chain_falls_back_to_the_socket_not_the_header():
    """The fallback used to return the leftmost entry.

    The only way to reach that branch is for the request not to have traversed
    the configured hops — which is precisely the case where "leftmost is
    untouched by a trusted proxy" is false. So it handed back the attacker's own
    value in the one situation the hop count exists to detect.
    """
    got = _ip(
        {"x-forwarded-for": "1.2.3.4"},
        trust_forwarded_for=True,
        trusted_proxy_hops=2,
    )
    assert got == "10.0.0.9", "a forged single-hop header was believed"


def test_a_chunked_body_is_bounded_even_on_the_anonymous_login_route():
    """The declared-length check reads Content-Length, which a chunked body does
    not carry, and the cap inside the CSRF reader runs only for a
    cookie-authenticated user posting a form to a csrf=True route.

    `POST /login` is none of those — it is anonymous and csrf=False by design —
    so the widest opening was the one in front of authentication. The stream is
    now wrapped for every unsafe method before anything reads it.
    """
    from ramos.config import settings

    limit = settings.security.max_request_bytes

    def chunks():
        sent = 0
        while sent <= limit + 4096:
            block = b"x" * 8192
            sent += len(block)
            yield block

    client = TestClient(app)
    response = client.post(
        "/login",
        content=chunks(),  # no Content-Length: httpx streams this chunked
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    assert response.status_code == 413, (
        f"an unbounded chunked body was accepted pre-authentication "
        f"({response.status_code})"
    )


def test_the_middleware_can_resolve_every_route_it_must_protect():
    """The routers hang off `original_router`, a private FastAPI attribute.

    If a version renames it, the flattening returns the wrappers instead of the
    routes, `_template` answers None for everything beneath them, and each
    request is handed to the real router — which matches it and runs the handler
    with no identity, no permission check, no CSRF and no tenant scope. No
    exception, no failing test.

    This asks the enforcement path itself to resolve every route the inventory
    names, so nothing can break the walk without breaking this too. A test that
    re-implemented the walk would break identically and go on passing.
    """
    from ramos.api.security import SecurityMiddleware

    middleware = SecurityMiddleware(app, routes_owner=app)
    assert len(middleware._routes()) > 100, "the routing table flattened to nothing"
    assert middleware.verify_inventory() == []


def test_a_route_that_cannot_be_matched_is_refused_not_served():
    """`_template` returning None means "no route", which is handed downstream
    for an ordinary 404. A route whose matching *raises* must not share that
    answer — downstream is the real router, which would match and serve it."""
    from ramos.api.security import SecurityMiddleware, _Unclassifiable

    class Exploding:
        path = "/boom"

        def matches(self, scope):
            raise ValueError("cannot match")

    middleware = SecurityMiddleware(app, routes_owner=app)
    middleware._flat = [Exploding()]
    with pytest.raises(_Unclassifiable):
        middleware._template({"type": "http", "method": "GET", "path": "/boom"})


@needs_db
def test_an_oversized_chunked_body_on_a_csrf_route_is_a_413_not_a_bare_500():
    """The other half of the body cap, and the one the first test could not reach.

    `/login` is `csrf=False`, so it never enters `_csrf_token` — and `_csrf_token`
    is precisely where the cap trips *inside* the middleware rather than
    downstream. Starlette nests `ExceptionMiddleware` **inside** the user
    middleware, so an exception raised there never reaches
    `@app.exception_handler(BodyTooLarge)`: it unwound to a bare 500 carrying none
    of this application's security headers, and re-raised so uvicorn logged a
    traceback for every one.

    Any signed-in user could trigger it against any CSRF-guarded form route.
    """
    from ramos.config import settings

    limit = settings.security.max_request_bytes

    def chunks():
        sent = 0
        while sent <= limit + 4096:
            block = b"x" * 8192
            sent += len(block)
            yield block

    with signed_in() as client:
        del client.headers["x-csrf-token"]
        response = client.post(
            "/api/portfolios",
            content=chunks(),  # chunked: no Content-Length to catch it early
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            follow_redirects=False,
        )
    assert response.status_code == 413, (
        f"expected a 413, got {response.status_code}"
    )
    # And it is a real application response, not Starlette's bare error page.
    assert response.headers.get("x-content-type-options") == "nosniff"
    assert "content-security-policy" in response.headers


@needs_db
def test_a_refusal_carries_the_security_headers_too(anonymous):
    """The headers were attached only on the path that reaches a handler.

    Every refusal the middleware issued itself — a CSRF failure, a 401, a rejected
    Host, an oversized body — went out with no CSP, no `nosniff`, no
    `frame-ancestors`. Those are the responses an attacker sees most of, and a
    refusal page is still a page: the sign-in link on it is as worth framing as
    any other.
    """
    with signed_in() as client:
        del client.headers["x-csrf-token"]
        refused = client.post(
            "/api/portfolios",
            json={"name": "header probe", "holdings": []},
            follow_redirects=False,
        )
    assert refused.status_code == 403
    assert refused.headers.get("x-content-type-options") == "nosniff"
    assert "content-security-policy" in refused.headers
    assert refused.headers.get("x-frame-options") == "DENY"
    assert refused.headers.get("x-request-id")


# ========================================= the canary for subject selection
#
# Not a security test, and it lives here because this is the file that runs
# everywhere and is least likely to be skipped itself.


@needs_db
def test_at_least_one_model_in_this_workspace_can_be_analysed():
    """The canary under every `pytest.skip` that says "no model with property X".

    Six test modules now choose their subject by property instead of taking
    `portfolios[0]`, which fixed forty-six failures caused by landing on an
    arbitrary book. It also introduced a blind spot, and this is the guard for
    it: those predicates all filter on the engine having *succeeded*, so a
    regression that broke analysis for **every** portfolio would make every
    predicate find nothing, and four or five modules would skip in unison. A
    total engine failure would read as "not applicable here" — the loudest
    possible red turned into the quietest possible green.

    So one test, in one place, fails rather than skips. If this passes, a skip
    elsewhere genuinely means "no model has that property". If this fails, the
    skips are hiding something and it says so.

    Deliberately weak: one analysable model is enough. Anything stronger would
    be a second assertion about the analytics engine living in the security
    suite, and this is a smoke alarm, not a smoke detector's replacement.
    """
    with signed_in() as client:
        portfolios = client.get("/api/portfolios").json()
        if not portfolios:
            pytest.skip("this workspace has no saved model at all")

        statuses = {}
        for record in portfolios:
            model_id = str(record["id"])
            try:
                statuses[record.get("name") or model_id] = (
                    client.get(f"/api/portfolios/{model_id}/analytics")
                    .json()
                    .get("status")
                )
            except Exception as exc:  # noqa: BLE001
                statuses[record.get("name") or model_id] = f"raised: {exc!r}"

    assert "ok" in statuses.values(), (
        "no model in this workspace can be analysed, so every module that "
        "selects its subject by property will skip rather than run. Statuses: "
        f"{statuses}"
    )


def test_an_unreplaced_hostname_placeholder_refuses_to_start():
    """A staged config must not be able to reach production quietly.

    The hostname was not known when this deployment was prepared, so the
    configuration carries a placeholder. That placeholder passes every other
    check here — it is a non-empty list, so the setting looks configured — and
    produces a deployment that refuses *every* request with 421, because no real
    caller sends `Host: RAMOS_PUBLIC_HOSTNAME`. A total outage that looks like a
    tunnel fault and reads nothing like a forgotten substitution.
    """
    with pytest.raises(RuntimeError) as raised:
        _cfg(allowed_hosts=("RAMOS_PUBLIC_HOSTNAME",)).check_startup()
    assert "placeholder" in str(raised.value)

    # Refused in development too. A placeholder is no more valid on a laptop
    # than in production, and staging one there is exactly how it reaches a
    # deployment unnoticed.
    with pytest.raises(RuntimeError):
        _cfg(environment="development", allowed_hosts=("RAMOS_PUBLIC_HOSTNAME",)).check_startup()

    # A real hostname is accepted, and so is a mixed-case variant of it, so the
    # guard cannot be defeated by a lowercased copy of the template.
    _cfg(allowed_hosts=("ramos.example.com",)).check_startup()
    with pytest.raises(RuntimeError):
        _cfg(allowed_hosts=("ramos_public_hostname",)).check_startup()


def test_the_development_config_leaves_the_host_check_off():
    """`.env` is the development configuration, and a non-empty allowed-hosts
    list turns the Host check on — which refuses `Host: testserver` and every
    other local caller with a 421.

    Setting it there broke the entire suite once. Production requires it and
    `check_startup` refuses to boot without it, so it cannot be forgotten; this
    asserts it has not crept back into the file that development reads.
    """
    import re
    from pathlib import Path

    from ramos.config import REPO_ROOT

    env = Path(REPO_ROOT / ".env")
    if not env.is_file():
        pytest.skip("no .env on this machine")
    for line in env.read_text(encoding="utf-8").splitlines():
        assert not re.match(r"^\s*RAMOS_ALLOWED_HOSTS\s*=\s*\S", line), (
            "RAMOS_ALLOWED_HOSTS is set in .env, which turns the Host check on "
            "for local development and refuses every test-client request"
        )
