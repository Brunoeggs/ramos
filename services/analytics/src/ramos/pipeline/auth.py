"""Authentication: sign in, sign out, and resolving who is asking.

Orchestration only. The deciding is in `ramos.platform.policy`, the hashing in
`ramos.platform.credentials`, the storage in `ramos.db.platform`; this module is
what joins them and owns the transaction boundaries.

The one flow worth reading in full is `login`. Everything in it that looks like
extra work is defending against a specific, well-known failure:

* the same message for every kind of failure, so the form cannot be used to
  discover which addresses have accounts;
* the same *time* for every kind of failure, so timing cannot be used for the same
  purpose — a missing user still costs one Argon2 verification;
* a brand-new session identifier on success, never a pre-authentication one, which
  is what session fixation exploits;
* an audit row for the failure as well as the success, because a hundred failures
  is the interesting event and it is invisible if only successes are recorded.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from ramos.config import settings
from ramos.db import platform as store
from ramos.platform import credentials
from ramos.platform.policy import Decision, DenialCode, membership_decision
from ramos.platform.types import (
    ActorKind,
    Membership,
    MembershipStatus,
    Principal,
    Role,
    Tenant,
    User,
    principal_for_key,
    principal_for_session,
)

log = logging.getLogger(__name__)

#: What a failed sign-in says, whatever actually went wrong. One string for a
#: wrong password, an unknown address, and a disabled account (§12).
GENERIC_LOGIN_FAILURE = "Email or password is incorrect."

#: What a throttled sign-in says. Distinguishable from a wrong password on
#: purpose — the person being throttled is usually the legitimate owner mistyping,
#: and telling them to wait is more useful than telling them they are wrong again.
THROTTLED = (
    "Too many sign-in attempts. Wait a few minutes and try again."
)


@dataclass(frozen=True, slots=True)
class LoginResult:
    ok: bool
    token: str | None = None
    principal: Principal | None = None
    message: str = ""


def _security():
    return settings.security


# ------------------------------------------------------------------ signing in


def login(
    conn: Any,
    *,
    email: str,
    password: str,
    user_agent: str | None = None,
    client_ip: str = "",
) -> LoginResult:
    """Verify a credential and open a session.

    Returns the session token exactly once, to the caller that will set the
    cookie. Nothing stores it: only its SHA-256 is written.
    """
    cfg = _security()
    email = (email or "").strip()

    by_account, by_source = store.recent_failures(
        conn,
        email=email,
        client_ip=client_ip,
        window_minutes=cfg.login_window_minutes,
    )
    # Two ceilings, because they defend against two different attacks. The source
    # ceiling is a multiple of the account one so that a shared address — an
    # office, a VPN, a test suite — is not throttled by one person's typos.
    if (
        by_account >= cfg.login_max_attempts
        or by_source >= cfg.login_max_attempts * cfg.login_source_multiplier
    ):
        store.record_audit(
            conn,
            action="auth.login.throttled",
            result="denied",
            client_ip=client_ip,
            user_agent=user_agent,
            detail={
                "email": email,
                "by_account": by_account,
                "by_source": by_source,
            },
        )
        return LoginResult(False, message=THROTTLED)

    user = store.user_by_email(conn, email)

    # The password is verified even when there is no user, against a fixed dummy
    # hash, so that "no such account" and "wrong password" take the same ~40 ms.
    # Returning early here would make account enumeration a stopwatch exercise.
    stored = store.password_hash_for(conn, user.id) if user else None
    verified = credentials.verify_password(stored, password or "")

    if user is None or not verified or not user.is_enabled:
        store.record_attempt(conn, email=email, client_ip=client_ip, succeeded=False)
        why = (
            "unknown_email"
            if user is None
            else "disabled"
            if not user.is_enabled
            else "bad_password"
        )
        store.record_audit(
            conn,
            action="auth.login",
            result="denied",
            user_id=user.id if user else None,
            client_ip=client_ip,
            user_agent=user_agent,
            detail={"email": email, "why": why},
        )
        return LoginResult(False, message=GENERIC_LOGIN_FAILURE)

    memberships = [m for m in store.memberships_for(conn, user.id) if m.is_active]
    if not memberships:
        # A real credential with nowhere to go. Refused, and told apart from a bad
        # password in the audit trail but not on the screen.
        #
        # That last clause is why the message is the generic one. This branch is
        # reached *only after a password has verified*, so a distinct message here
        # is an oracle: it answers "is this password correct?" for an account that
        # cannot sign in, which is exactly the question credential-stuffing asks
        # and exactly the one a departed employee's old password answers. The
        # operator still gets the real reason — `why: no_active_membership` — in
        # the audit row above, which is where a reason belongs (§65).
        store.record_attempt(conn, email=email, client_ip=client_ip, succeeded=False)
        store.record_audit(
            conn,
            action="auth.login",
            result="denied",
            user_id=user.id,
            client_ip=client_ip,
            user_agent=user_agent,
            detail={"email": email, "why": "no_active_membership"},
        )
        return LoginResult(False, message=GENERIC_LOGIN_FAILURE)

    chosen = memberships[0]
    issued = credentials.issue_session_token()
    session_id = store.create_session(
        conn,
        token_hash=issued.hashed,
        user_id=user.id,
        tenant_id=chosen.tenant.id,
        lifetime_hours=cfg.session_lifetime_hours,
        user_agent=user_agent,
        client_ip=client_ip,
    )

    store.touch_login(conn, user.id)
    store.record_attempt(conn, email=email, client_ip=client_ip, succeeded=True)
    store.clear_attempts(conn, email=email)

    if credentials.needs_rehash(stored or ""):
        # The cost parameters were raised since this password was set. Upgrading
        # here is the only moment the plaintext is available to do it with.
        try:
            store.set_password(conn, user.id, credentials.hash_password(password))
        except Exception:  # noqa: BLE001 - never fail a good login over this
            log.exception("password rehash failed for %s", user.id)

    store.record_audit(
        conn,
        action="auth.login",
        result="allowed",
        tenant_id=chosen.tenant.id,
        user_id=user.id,
        client_ip=client_ip,
        user_agent=user_agent,
        detail={"email": user.email, "tenant": chosen.tenant.slug},
    )

    return LoginResult(
        True,
        token=issued.secret,
        principal=principal_for_session(
            user, chosen.tenant, chosen.role, session_id=session_id
        ),
    )


def logout(conn: Any, token: str | None, *, client_ip: str = "") -> None:
    """Invalidate the session server-side.

    Deleting the cookie is the caller's job and is not sufficient on its own: a
    copy of the token taken beforehand would keep working. This is what makes the
    token dead.
    """
    if not token:
        return
    resolved = store.load_session(
        conn,
        credentials.session_token_hash(token),
        idle_minutes=_security().session_idle_minutes,
    )
    if not resolved:
        return
    store.revoke_session(conn, resolved["id"])
    store.record_audit(
        conn,
        action="auth.logout",
        result="allowed",
        tenant_id=resolved["tenant_id"],
        user_id=resolved["user_id"],
        client_ip=client_ip,
    )


# --------------------------------------------------------- resolving a request


@dataclass(frozen=True, slots=True)
class Resolved:
    """The outcome of identifying a caller. Either a principal or a reason."""

    principal: Principal | None = None
    session_secret: str | None = None
    decision: Decision | None = None

    @property
    def ok(self) -> bool:
        return self.principal is not None


def resolve_session(conn: Any, token: str | None) -> Resolved:
    """Turn a cookie into a principal, re-checking everything each time.

    Nothing is taken from the session row except *which* user and *which* tenant.
    Whether that user is still enabled, whether the membership still exists, and
    what role it now carries are all read fresh — so a suspension or a demotion
    binds on the next request rather than at the next sign-in (§87).
    """
    cfg = _security()
    if not token:
        return Resolved(decision=None)

    row = store.load_session(
        conn, credentials.session_token_hash(token), idle_minutes=cfg.session_idle_minutes
    )
    if row is None:
        return Resolved(decision=None)

    user = store.user_by_id(conn, row["user_id"])
    if user is None or not user.is_enabled:
        # Disabling an account must not wait for its sessions to lapse.
        store.revoke_session(conn, row["id"])
        return Resolved(
            decision=Decision(False, DenialCode.ACCOUNT_DISABLED, "user disabled")
        )

    tenant_id = row["tenant_id"]
    if not tenant_id:
        return Resolved(decision=Decision(False, DenialCode.NO_MEMBERSHIP, "no tenant"))

    member = store.membership(conn, user.id, tenant_id)
    verdict = membership_decision(member)
    if not verdict.allowed:
        return Resolved(decision=verdict)
    assert member is not None

    store.touch_session(conn, row["id"])
    return Resolved(
        principal=principal_for_session(
            user, member.tenant, member.role, session_id=row["id"]
        ),
        session_secret=token,
    )


def resolve_api_key(conn: Any, presented: str | None) -> Resolved:
    """Turn a bearer credential into a principal.

    The tenant comes from the key. It is never read from a header, a query
    parameter or a body, which is the whole of §40: a caller who supplies another
    workspace's id supplies a value nothing consults.
    """
    if not presented or not credentials.looks_like_api_key(presented):
        return Resolved(decision=None)

    key_hash = credentials.api_key_hash(presented)

    # TWO READS, AND THE FIRST GOES THROUGH A ONE-ROW WINDOW. Migration 014 made
    # the api_key policy strict equality, so this connection -- opened unscoped,
    # because nothing yet knows which workspace the caller belongs to -- can see
    # no api_key row at all. `locate_api_key_tenant` installs the presented hash
    # in `ramos.authn_probe` for exactly one statement, which 014's SELECT-only
    # probe policy answers with the single live row carrying that hash, and
    # clears it again in a `finally` before returning. No privileged role and no
    # SECURITY DEFINER function is involved; the connection is the same
    # NOBYPASSRLS role it always was.
    tenant_id = store.locate_api_key_tenant(conn, key_hash)
    if tenant_id is None:
        # No live key hashes to this. Indistinguishable from "not a key at all",
        # which is the same answer the previous single lookup gave.
        return Resolved(decision=None)

    # From here this is an ordinary tenant-scoped connection and every read below
    # goes through FORCE RLS like any other one. The tenant came from possession
    # of the key -- never from a header, a query parameter or a body.
    #
    # `store.scope_connection` already existed and had no caller; this is it. It
    # sets `ramos.tenant_id` session-scoped, the same statement `db.engine`
    # applies when it opens a connection, so the scope survives the commits that
    # happen part way through a unit of work. Every other connection in this
    # application is born with its scope; this is the one that cannot be, because
    # the tenant is not known until the key has been resolved.
    store.scope_connection(conn, tenant_id)

    # The real row, read back through the ordinary tenant policy -- the probe is
    # already cleared by the time the locator returns, so this read has no window
    # of its own and sees this workspace's keys like any other request would. Not
    # an optimisation to skip: the locator returns a uuid, so the id, the owning
    # user and the scopes are still unknown, and reading them through RLS is what
    # proves the scope just established actually admits this row.
    row = store.load_api_key(conn, key_hash)
    if row is None:
        return Resolved(decision=None)

    user = store.user_by_id(conn, row["user_id"])
    if user is None or not user.is_enabled:
        return Resolved(
            decision=Decision(False, DenialCode.ACCOUNT_DISABLED, "key owner disabled")
        )

    member = store.membership(conn, user.id, row["tenant_id"])
    verdict = membership_decision(member)
    if not verdict.allowed:
        # A key outlives its owner's membership unless this is checked. Removing
        # somebody from a workspace has to remove the keys they left behind.
        return Resolved(decision=verdict)
    assert member is not None

    store.touch_api_key(conn, row["id"])
    return Resolved(
        principal=principal_for_key(
            user, member.tenant, member.role, row["scopes"], api_key_id=row["id"]
        )
    )


# -------------------------------------------------------------- tenant switching


def switch_tenant(conn: Any, principal: Principal, tenant_id: str) -> Decision:
    """Move a session to another workspace the same person belongs to.

    Explicit, and authorization-checked against a membership rather than against
    whatever the caller last touched (§32). A session carries exactly one active
    tenant at a time; there is no request in the application whose scope is "all of
    them".
    """
    if principal.session_id is None:
        return Decision(False, DenialCode.NOT_AUTHENTICATED, "no session to move")
    member = store.membership(conn, principal.user_id, tenant_id)
    verdict = membership_decision(member)
    if not verdict.allowed:
        return verdict
    store.set_session_tenant(conn, principal.session_id, tenant_id)
    store.record_audit(
        conn,
        action="auth.tenant.switch",
        result="allowed",
        tenant_id=tenant_id,
        user_id=principal.user_id,
        detail={"from": principal.tenant_id, "to": tenant_id},
    )
    return Decision(True)


# ------------------------------------------------------------- password change


def change_password(
    conn: Any, principal: Principal, *, current: str, replacement: str
) -> tuple[bool, str]:
    """Change one's own password, proving the old one first.

    Every other session for the account is revoked on success. A password is
    usually changed because it may be known to somebody else, and leaving that
    person's session alive answers the wrong half of the problem.
    """
    stored = store.password_hash_for(conn, principal.user_id)
    if not credentials.verify_password(stored, current):
        store.record_audit(
            conn,
            action="auth.password.change",
            result="denied",
            tenant_id=principal.tenant_id,
            user_id=principal.user_id,
            detail={"why": "current_password_wrong"},
        )
        return False, "That is not the current password."
    try:
        hashed = credentials.hash_password(replacement)
    except credentials.WeakPassword as exc:
        return False, str(exc)

    store.set_password(conn, principal.user_id, hashed)
    revoked = store.revoke_user_sessions(conn, principal.user_id, keep=principal.session_id)
    store.record_audit(
        conn,
        action="auth.password.change",
        result="allowed",
        tenant_id=principal.tenant_id,
        user_id=principal.user_id,
        detail={"other_sessions_revoked": revoked},
    )
    return True, (
        "Password changed."
        + (f" {revoked} other session(s) signed out." if revoked else "")
    )


# ------------------------------------------------------------------- bootstrap


def bootstrap_user(
    conn: Any, *, email: str, password: str, name: str | None = None
) -> tuple[User, Tenant, Role]:
    """Create or claim the first account, for the CLI in `jobs.bootstrap`.

    Deliberately not a route and deliberately not automatic. A default credential
    compiled into source is a published credential, so the only way to obtain the
    first sign-in is for somebody at the machine to run a command and choose a
    password (§6).

    Idempotent in the sense that matters: run against an address that already
    exists, it sets that account's password rather than failing or creating a
    second one. That is what makes it a recovery path as well as a first-run path.
    """
    hashed = credentials.hash_password(password)

    tenant = store.bootstrap_tenant(conn)
    if tenant is None:
        tenant = store.create_tenant(conn, slug="bootstrap", name="Bootstrap workspace")

    user = store.user_by_email(conn, email)
    if user is None:
        user = store.create_user(conn, email=email, name=name, password_hash=hashed)
        action = "auth.bootstrap.create"
    else:
        store.set_password(conn, user.id, hashed)
        if not user.is_enabled:
            store.set_user_enabled(conn, user.id, True)
        user = store.user_by_id(conn, user.id) or user
        action = "auth.bootstrap.reset"

    store.upsert_membership(
        conn,
        tenant_id=tenant.id,
        user_id=user.id,
        role=Role.OWNER,
        status=MembershipStatus.ACTIVE,
    )
    # Any session that existed before the password changed is no longer trustworthy.
    store.revoke_user_sessions(conn, user.id)
    store.record_audit(
        conn,
        action=action,
        result="allowed",
        tenant_id=tenant.id,
        user_id=user.id,
        actor=ActorKind.SYSTEM,
        detail={"email": user.email},
    )
    return user, tenant, Role.OWNER


def active_membership(conn: Any, user_id: str, tenant_id: str) -> Membership | None:
    member = store.membership(conn, user_id, tenant_id)
    return member if member and member.is_active else None
