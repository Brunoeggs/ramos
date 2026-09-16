"""There is no way into Ramos except an account an administrator created.

The deployment puts Microsoft Entra ID and Cloudflare Access in front of this
application, and the thing most likely to be got wrong later is the relationship
between that gate and this one:

    Passing Entra means a person may **reach** Ramos.
    It does not mean they **have** a Ramos account, and it never creates one.

Those are separate systems answering separate questions, and every convenience
that blurs them -- just-in-time provisioning, a domain-matching auto-role, a
"first sign-in creates your account" branch, a Register link on the door -- turns
"holds a company mailbox" into "holds a role in a client workspace". None of them
exists today. This module is what stops one arriving as an obvious improvement.

WHAT IS ASSERTED, AND WHY EACH ONE RATHER THAN A COMMENT

Every check below is written against a *mechanism* rather than an intention, and
several deliberately assert an absence, because an absence is exactly what a
future edit removes without noticing:

* The set of routes reachable with no credential is closed and enumerated. A new
  public route is a failure here whatever it does, which is the only formulation
  that catches the one nobody described as registration.
* User creation goes through one database function with two callers, one of them
  a CLI. A third caller has to be argued for.
* No code path reads an identity assertion from a header. That is what makes the
  Entra integration structurally absent rather than merely unconfigured -- there
  is no setting to leave switched off.

`test_security_tenancy.py` covers who may act once signed in, and
`test_firm_roles.py` covers what the firm's two job titles map to. This module
covers the door.

Pure. No database, no HTTP. ~30 ms, most of it reading source.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from ramos.platform.routes import ACCESS, Access
from ramos.platform.types import ROLE_PERMISSIONS, Permission as P, Role

SRC = Path(__file__).resolve().parents[1] / "src" / "ramos"

#: Every route an unauthenticated caller may reach, with what it is for.
#:
#: Enumerated rather than counted, so the failure message names the route that
#: was added. `/api/v1` is public only in the sense that it advertises the
#: contract version; it still carries `api_key=True`, so it is a key-only
#: surface and not a browser-reachable one.
EXPECTED_PUBLIC = {
    ("GET", "/login"): "the sign-in form",
    ("POST", "/login"): "verifying a credential that already exists",
    # THE SECOND FACTOR. Public in the same sense /login is -- no SESSION is
    # required, because by construction none exists until the factor is
    # verified. Reaching either of these usefully still requires a live
    # challenge cookie, which is minted only by a correct password.
    #
    # NEITHER CAN CREATE, MODIFY OR ENABLE AN ACCOUNT, which is the property
    # this whole module exists to protect. They resolve an existing challenge to
    # an existing account and either verify a code against it or refuse. The one
    # row they can write is this account's own `user_mfa` factor, and only while
    # it is pending and only for the account the challenge already named.
    ("GET", "/login/mfa"): "the second-factor screen, gated on a challenge cookie",
    ("POST", "/login/mfa"): "verifying a code for an account the password step named",
    ("GET", "/api/health"): "the uptime probe, which answers {status} and nothing else",
    ("GET", "/api/v1"): "contract discovery, key-only",
}


# ------------------------------------------------------- the anonymous surface


def test_the_anonymous_surface_is_exactly_these_routes():
    """The check that catches a registration endpoint nobody called one.

    Stated as an equality rather than as "no route named /register", because the
    name is the least reliable part: a self-service enrolment reachable at
    `/welcome`, `/invite/{token}` or `/api/accounts` is the same hole under a
    word this test would not have thought of.
    """
    public = {
        route for route, rule in ACCESS.items() if rule.access is Access.PUBLIC
    }
    assert public == set(EXPECTED_PUBLIC), (
        "the set of routes reachable with no credential changed. Anything added "
        "here is reachable by anyone who passes Cloudflare Access, which is "
        "every holder of a company mailbox -- so it must never be able to "
        "create, modify or enable a Ramos account."
    )


def test_no_public_route_accepts_a_write_that_could_create_an_account():
    """Both anonymous writes VERIFY something that already exists.

    Neither creates an identity, a membership or an entitlement:

      * `POST /login` checks a password against an account an administrator
        made, and now cannot even open a session on its own.
      * `POST /login/mfa` checks a code against a challenge that the password
        step minted for an account it had already resolved. It can write a
        pending `user_mfa` row and activate it -- a second factor ON an existing
        account -- and it cannot reach `app_user` or `tenant_membership` at all.

    Asserted as an equality so a third anonymous write has to be argued for
    here, in this docstring, rather than merely appearing.
    """
    writes = {
        route
        for route, rule in ACCESS.items()
        if rule.access is Access.PUBLIC and route[0] != "GET"
    }
    assert writes == {("POST", "/login"), ("POST", "/login/mfa")}

    # And the claim about what they cannot touch, read from the handlers rather
    # than asserted. `create_user` is the only way an identity comes into being,
    # and `upsert_membership` the only way access to a workspace does.
    src = (SRC / "api" / "auth.py").read_text(encoding="utf-8")
    assert "create_user" not in src, "the anonymous auth surface can create an identity"
    assert "upsert_membership" not in src, (
        "the anonymous auth surface can grant a membership"
    )


def test_the_route_inventory_is_still_fail_closed():
    """The property the two tests above rest on.

    If an unclassified route were *allowed* rather than refused, a new handler
    would be anonymous by omission and `ACCESS` would say nothing about it.
    """
    from ramos.platform import routes

    assert routes.access_for("POST", "/register") is None, (
        "an unknown route resolved to a rule, so the inventory is no longer the "
        "complete statement of what is reachable"
    )


# ------------------------------------------------------------ who may create


@pytest.mark.parametrize("role", [Role.VIEWER, Role.MEMBER])
def test_neither_job_title_may_create_a_user(role):
    """Advisor and Portfolio Manager, in the firm's words.

    Requirement 6 of the brief allows a Portfolio Manager to create users *only*
    if explicitly granted administrative permission -- which in this system
    means being made an ADMIN. The role itself carries nothing.
    """
    assert P.USER_MANAGE not in ROLE_PERMISSIONS[role]


@pytest.mark.parametrize("role", [Role.ADMIN, Role.OWNER])
def test_only_administrators_carry_user_management(role):
    assert P.USER_MANAGE in ROLE_PERMISSIONS[role]


def test_every_account_route_requires_that_one_permission():
    """Including the two that modify an existing account.

    Creation is the headline, but an unguarded role change is the same
    escalation arrived at from the other side, and an unguarded suspend is a
    denial of service against a colleague.
    """
    account_routes = {
        route for route in ACCESS if route[1].startswith("/admin/users")
    }
    assert account_routes, "the administration screen's routes vanished"
    for route in sorted(account_routes):
        rule = ACCESS[route]
        assert rule.access is Access.PERMISSION, f"{route} is not permission-gated"
        assert rule.permission is P.USER_MANAGE, f"{route} requires {rule.permission}"
        if route[0] != "GET":
            assert rule.csrf, f"{route} writes and does not require a CSRF token"


def test_user_creation_has_one_implementation_and_two_callers():
    """`db.platform.create_user`, called from the admin screen and the CLI.

    Asserted by finding call sites in the source rather than by reasoning about
    the ones known today, so a third path -- a JIT provisioner, an invite
    redeemer, a seed job -- fails this rather than being noticed in review.

    Keyed by FILE and count, never by line number. The first version pinned
    `api/admin.py:379`, which broke the moment an unrelated form was added ten
    lines above it -- a test that fails for a reason it does not describe
    teaches people to re-pin it without reading, which is how a real third
    caller would eventually be waved through.
    """
    callers: dict[str, int] = {}
    for path in sorted(SRC.rglob("*.py")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.lstrip().startswith("#"):
                continue
            if re.search(r"\bcreate_user\s*\(", line) and "def create_user" not in line:
                where = path.relative_to(SRC).as_posix()
                callers[where] = callers.get(where, 0) + 1

    assert callers == {
        # The administrator's own screen, behind USER_MANAGE and CSRF.
        "api/admin.py": 1,
        # `jobs.bootstrap`, which requires a shell on the host. This is the
        # deliberate absence of a self-service recovery flow: first-run and
        # last-resort recovery are an operational dependency rather than an
        # emailed link. Routine password recovery is NOT this -- it is
        # `POST /admin/users/password`, which creates nobody.
        "pipeline/auth.py": 1,
    }, f"user-creation call sites changed: {callers}"


# --------------------------------------- the outer gate provisions nothing


IDENTITY_HEADERS = re.compile(
    r"""cf[-_]access|cf[-_]authorization|jwt[-_]assertion|x[-_]forwarded[-_](email|user)"""
    r"""|x[-_]auth[-_]request|remote[-_]user|\boidc\b|\bsaml\b|id[-_]token""",
    re.IGNORECASE,
)

#: The agent's outbound client, which *sends* Cloudflare service-auth headers to
#: get through Access. Sending a credential outward is the opposite of trusting
#: an identity inward, and it is the only file allowed to mention them.
SENDS_SERVICE_AUTH = {Path("agent/credentials.py")}


def test_nothing_in_ramos_reads_an_identity_from_a_header():
    """Requirement 3, and the reason it needs no configuration to be safe.

    Cloudflare Access adds `CF_Authorization` and `Cf-Access-Jwt-Assertion` to
    every request that reaches this application. No code reads either, so there
    is no SSO integration to disable, no header-trust setting to leave on, and
    no arrangement in which a Ramos session exists without
    `pipeline.auth.login` having verified an Argon2id hash.
    """
    offenders = []
    for path in sorted(SRC.rglob("*.py")):
        relative = path.relative_to(SRC)
        if relative in SENDS_SERVICE_AUTH:
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith("#") or line.lstrip().startswith("*"):
                continue
            # `.headers.get(...)` / `headers["..."]` -- reading, not sending.
            if "headers" not in line:
                continue
            if IDENTITY_HEADERS.search(line):
                offenders.append(f"{relative}:{number}: {line.strip()}")

    assert offenders == [], (
        "Ramos appears to read an identity assertion from a request header. "
        "Entra and Cloudflare Access are the OUTER gate; they authorise reaching "
        f"the application, never being someone in it: {offenders}"
    )


# ------------------------------------------------ nothing on screen offers one


INVITES_REGISTRATION = re.compile(
    r"(create[ -]an?[ -]account|create[ -]your[ -]account|sign[ -]?up|"
    r"\bregister\b|request[ -]access|join[ -]now)",
    re.IGNORECASE,
)

#: What makes an occurrence a *link or a button* rather than a sentence.
#:
#: The requirement is about controls a visitor can press, so the scan is scoped
#: to markup that emits one. Without this it fires on ordinary prose: the
#: Accounts screen legitimately describes a brokerage "Registration type", and
#: half the CSS talks about a press "registering".
CONTROL = re.compile(r"<a\s|<button|href=|type=[\"']submit")


def test_no_screen_offers_to_create_an_account_except_the_admin_form():
    """Requirement: audit the markup for a Create account / Register / Sign up
    link or button.

    Reads the Python that generates the HTML, plus the static CSS and JS, since
    there are no templates -- every screen is an f-string. The administration
    screen's own submit button is the one legitimate occurrence, and it is
    behind `USER_MANAGE` and a CSRF token.
    """
    offenders = []
    for path in sorted([*SRC.rglob("*.py"), *SRC.rglob("*.js"), *SRC.rglob("*.css")]):
        relative = path.relative_to(SRC).as_posix()
        if relative == "api/admin.py":
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for number, line in enumerate(text.splitlines(), 1):
            stripped = line.lstrip()
            if stripped.startswith(("#", "*", "//")):
                continue
            if INVITES_REGISTRATION.search(line) and CONTROL.search(line):
                offenders.append(f"{relative}:{number}: {stripped[:120]}")

    assert offenders == [], (
        "a control offering account creation appeared outside the "
        f"administrator's own form: {offenders}"
    )


def test_the_admin_form_is_the_only_create_account_control():
    """The other half: it still exists, and it is still the admin screen's.

    An audit that only asserts absence passes just as well on an application
    with no way to create a user at all.
    """
    admin = (SRC / "api" / "admin.py").read_text(encoding="utf-8")
    assert "Create account" in admin
    assert 'action="/admin/users"' in admin


def test_the_sign_in_page_says_accounts_come_from_an_administrator():
    """The positive half. A door with no Register link and no explanation sends
    somebody to the wrong support queue; this is the sentence that does not."""
    source = (SRC / "api" / "auth.py").read_text(encoding="utf-8")
    assert "Accounts are created by an administrator" in source


# ------------------------------------------------------- the door tells nothing


def test_every_refusal_at_the_door_is_the_same_sentence():
    """Requirement 8, asserted at the source of the messages.

    `login()` refuses for four reasons -- no such address, wrong password, a
    disabled account, and a real credential with no active membership -- and the
    last is the subtle one: it is reached only *after* a password verifies, so a
    distinct message there answers "is this password correct?" for an account
    that cannot sign in. That is precisely what credential stuffing asks, and
    what a departed employee's old password answers.

    Throttling is the one deliberate exception. It describes the caller's own
    recent behaviour rather than any account's existence, and a person locked
    out needs to know to wait rather than to keep trying.
    """
    from ramos.pipeline import auth as pipeline_auth

    source = (SRC / "pipeline" / "auth.py").read_text(encoding="utf-8")
    # SLICED TO `login` ITSELF. The MFA completion functions now sit between
    # `login` and `resolve_session`, so a slice that ran to the latter would
    # sweep them in and this assertion would be about four functions rather than
    # the one it names. Ending at the next top-level `def` keeps it exact.
    start = source.index("def login(")
    body = source[start : source.index("\ndef ", start + 1)]

    messages = set(re.findall(r"LoginResult\(\s*False,\s*message=(\w+)", body))
    assert messages == {"GENERIC_LOGIN_FAILURE", "THROTTLED"}, (
        f"login() refuses with a message outside the two allowed: {messages}"
    )
    assert pipeline_auth.GENERIC_LOGIN_FAILURE != pipeline_auth.THROTTLED


def test_the_second_factor_refuses_with_generic_messages_too():
    """The same non-enumeration rule, one step further in.

    The MFA paths must not distinguish "no such challenge" from "wrong code":
    the pair would tell a caller whether a given account has MFA and whether a
    challenge is live, which is exactly the kind of oracle the password step is
    careful not to be.
    """
    from ramos.pipeline import auth as pipeline_auth

    source = (SRC / "pipeline" / "auth.py").read_text(encoding="utf-8")
    start = source.index("def complete_mfa(")
    body = source[start : source.index("\ndef ", start + 1)]

    messages = set(re.findall(r"LoginResult\(\s*False,\s*message=(\w+)", body))
    assert messages <= {"GENERIC_MFA_FAILURE", "MFA_EXPIRED"}, (
        f"complete_mfa refuses with a message outside the two allowed: {messages}"
    )
    # Neither names an account, a reason, or a state.
    for text in (pipeline_auth.GENERIC_MFA_FAILURE, pipeline_auth.MFA_EXPIRED):
        lowered = text.lower()
        for leak in ("enrol", "not found", "no such", "unknown", "disabled", "expired secret"):
            assert leak not in lowered, f"{text!r} leaks {leak!r}"

    # It names BOTH inputs, which is how a message declines to name one. A
    # refusal reading "no such account" or "that password is wrong" would be
    # the same code path carrying an oracle.
    generic = pipeline_auth.GENERIC_LOGIN_FAILURE.lower()
    assert "email" in generic and "password" in generic
    for giveaway in ("no such", "not found", "does not exist", "unknown account",
                     "disabled", "suspended", "no access", "not a member"):
        assert giveaway not in generic, (
            f"the generic refusal distinguishes a cause: {giveaway!r}"
        )
