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
from ramos.platform import credentials, mfa, secretbox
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
    """What one authentication step produced.

    `ok` MEANS A SESSION EXISTS, and since MFA is mandatory `login()` can no
    longer return it -- the password step now ends in `mfa_required`, and only
    `complete_mfa`/`complete_enrolment` produce `ok=True`. Keeping the field
    honest that way is deliberate: a caller that still reads `result.ok` gets
    False and renders the login page, which is a safe wrong answer rather than a
    dangerous one.
    """

    ok: bool
    token: str | None = None
    principal: Principal | None = None
    message: str = ""
    #: The password verified, but authentication is NOT complete. Carries a
    #: challenge token that grants nothing except the right to attempt the
    #: second factor.
    mfa_required: bool = False
    #: The plaintext challenge token. Stored only as a hash, like a session.
    challenge: str | None = None
    #: True when the account has no factor yet, so the challenge leads to setup
    #: rather than to a code prompt.
    enrol: bool = False


def _security():
    return settings.security


def _open_session(
    conn: Any,
    *,
    user,
    tenant_id: str,
    role,
    tenant,
    user_agent: str | None,
    client_ip: str,
) -> LoginResult:
    """Mint a brand-new session. THE ONLY PLACE ONE IS CREATED.

    Extracted from `login` so that the password path and the two MFA completion
    paths cannot drift: session fixation is prevented by
    `issue_session_token()` minting a fresh secret here, never by adopting
    anything the browser arrived holding, and having one implementation is what
    makes that true of every route rather than of the one somebody remembered.

    `touch_login` MOVED HERE from the password step, and that is a small
    correction the feature forced: `last_login_at` now means "last completed
    sign-in" rather than "last correct password", which is what an administrator
    reading the member list assumes it means.
    """
    issued = credentials.issue_session_token()
    session_id = store.create_session(
        conn,
        token_hash=issued.hashed,
        user_id=user.id,
        tenant_id=tenant_id,
        lifetime_hours=_security().session_lifetime_hours,
        user_agent=user_agent,
        client_ip=client_ip,
    )
    store.touch_login(conn, user.id)
    return LoginResult(
        True,
        token=issued.secret,
        principal=principal_for_session(user, tenant, role, session_id=session_id),
    )


def _open_challenge(
    conn: Any,
    *,
    user_id: str,
    tenant_id: str | None,
    purpose: str,
    user_agent: str | None,
    client_ip: str,
) -> str:
    """Open a challenge and return its plaintext token, once.

    Uses the SAME token primitive as a session -- 256 bits, stored as a SHA-256
    hash -- because a challenge token is a bearer credential too, even though it
    bears very much less. What it is not is a session row; see migration 015.
    """
    cfg = _security()
    issued = credentials.issue_session_token()
    store.create_mfa_challenge(
        conn,
        token_hash=issued.hashed,
        user_id=user_id,
        tenant_id=tenant_id,
        purpose=purpose,
        lifetime_minutes=(
            cfg.mfa_enrolment_minutes if purpose == "enroll" else cfg.mfa_challenge_minutes
        ),
        client_ip=client_ip,
        user_agent=user_agent,
    )
    return issued.secret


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

    # ===================================================================
    # THE PASSWORD NO LONGER OPENS A SESSION.
    #
    # This is the whole of the change, and everything else in the feature is
    # machinery around it. Previously the next three statements created a
    # `user_session` row and the caller set a cookie for it; an attacker holding
    # only a stolen password got a complete, fully authorised session.
    #
    # Now the password step ends in a CHALLENGE -- a row in a table
    # `resolve_session` does not read, which therefore cannot become a
    # Principal, which therefore authorises nothing anywhere in the
    # application. The middleware needed no change to make that true: it asks
    # `resolve_session`, and `resolve_session` only ever sees `user_session`.
    #
    # MANDATORY, WITH NO ROLE EXEMPTION. An account with no factor is sent to
    # enrolment rather than waved through, and that applies to owners and
    # administrators exactly as it does to advisors. There is deliberately no
    # bypass branch here to find: a grace period would have been one `if` and a
    # date, and it would have outlived everybody's memory of why it was added.
    # ===================================================================
    factor = store.mfa_factor(conn, user.id)
    purpose = "verify" if (factor and factor.is_active) else "enroll"
    challenge = _open_challenge(
        conn,
        user_id=user.id,
        tenant_id=chosen.tenant.id,
        purpose=purpose,
        user_agent=user_agent,
        client_ip=client_ip,
    )

    # The password attempt genuinely succeeded, so the PASSWORD throttle is
    # cleared. The second factor has its own ledger and its own much tighter
    # ceiling (`mfa_attempt`), so clearing this one does not hand an attacker a
    # way to reset the guard that is actually standing in their way.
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
        action="auth.login.password",
        result="allowed",
        tenant_id=chosen.tenant.id,
        user_id=user.id,
        client_ip=client_ip,
        user_agent=user_agent,
        detail={"email": user.email, "tenant": chosen.tenant.slug},
    )

    return LoginResult(
        False,
        mfa_required=True,
        challenge=challenge,
        enrol=(purpose == "enroll"),
    )


# ============================================================================
# THE SECOND FACTOR
#
# Everything below runs AFTER a password has verified and BEFORE any session
# exists. The only thing the caller holds at this point is a challenge token,
# which grants exactly one right: to attempt the second factor for the account
# the challenge names. It cannot read a portfolio, call the API, or be resolved
# into a Principal, because `resolve_session` does not read `mfa_challenge`.
#
# FAIL CLOSED IS THE RULE, NOT AN ASPIRATION. Every path below returns a generic
# refusal on anything unexpected -- an expired challenge, a missing factor, a
# secret that will not decrypt, a membership revoked since the password step.
# None of them falls through to a session.
# ============================================================================

#: What the browser is told, whatever actually went wrong. A caller learns that
#: the attempt failed and nothing about which of the several reasons applied --
#: "no such challenge" and "wrong code" must not be distinguishable, or the pair
#: becomes an oracle for which accounts have MFA and which challenges are live.
GENERIC_MFA_FAILURE = "That code is not valid. Check your authenticator and try again."
MFA_EXPIRED = "That sign-in attempt has expired. Please sign in again."


@dataclass(frozen=True, slots=True)
class Enrolment:
    """What the setup screen needs, and nothing more.

    `secret` and `uri` ARE the shared key. They exist on this object for exactly
    one render and must never be logged, audited, or persisted anywhere but the
    encrypted column.
    """

    secret: str
    uri: str
    account: str


@dataclass(frozen=True, slots=True)
class _Context:
    challenge: Any
    user: Any
    membership: Any


def _mfa_key() -> bytes:
    """The encryption key, or a refusal.

    Raised rather than returned-as-None so that no caller can reach a branch
    that stores or compares a secret without one.
    """
    return secretbox.load_key(settings.security.mfa_key)


def _context(conn: Any, challenge_token: str | None) -> _Context | None:
    """Resolve a challenge into the account and membership it names.

    RE-RESOLVED, NOT TRUSTED. The membership is looked up again here rather than
    carried from the password step: an administrator may have suspended the
    account or removed the membership in the seconds since, and a challenge is
    not a licence to ignore that. The tenant comes from the challenge row so the
    session lands in the workspace the password step chose, rather than being
    re-picked from a list that may have reordered.
    """
    if not challenge_token:
        return None
    challenge = store.load_mfa_challenge(
        conn, credentials.session_token_hash(challenge_token)
    )
    if challenge is None:
        return None
    user = store.user_by_id(conn, challenge.user_id)
    if user is None or not user.is_enabled:
        return None
    if not challenge.tenant_id:
        return None
    membership = active_membership(conn, challenge.user_id, challenge.tenant_id)
    if membership is None:
        return None
    return _Context(challenge=challenge, user=user, membership=membership)


def _throttled(conn: Any, user_id: str, client_ip: str) -> bool:
    """The second-factor ceiling, checked before any code is compared."""
    cfg = settings.security
    by_account, by_source = store.recent_mfa_failures(
        conn,
        user_id=user_id,
        client_ip=client_ip,
        window_minutes=cfg.mfa_window_minutes,
    )
    return (
        by_account >= cfg.mfa_max_attempts
        or by_source >= cfg.mfa_max_attempts * cfg.mfa_source_multiplier
    )


def mfa_state(conn: Any, challenge_token: str | None) -> tuple[str, str] | None:
    """(purpose, display email) for a live challenge, for the screen to render.

    Returns None for anything not live, so a handler can send the caller back to
    the login page without having to interpret several failure shapes.
    """
    ctx = _context(conn, challenge_token)
    if ctx is None:
        return None
    return (ctx.challenge.purpose, ctx.user.email)


def begin_enrolment(conn: Any, challenge_token: str | None) -> Enrolment | None:
    """Generate (or re-show) the pending secret for an enrolment challenge.

    IDEMPOTENT ACROSS REFRESHES, and that is a requirement rather than a
    nicety. The advisor may reload this page, open it in a second tab, or come
    back after a failed code. Each call re-uses the pending secret if one is
    already stored, so the QR they scanned a minute ago still matches the code
    the server expects. A fresh secret per render would produce the single most
    confusing failure available here: a correct code from a correctly scanned QR
    that the server rejects.

    Only an `enroll` challenge reaches this, and `begin_mfa_enrolment` refuses to
    overwrite an ACTIVE factor, so this cannot be used to replace a working
    authenticator without an administrator's reset.
    """
    ctx = _context(conn, challenge_token)
    if ctx is None or not ctx.challenge.is_enrolment:
        return None
    key = _mfa_key()

    existing = store.mfa_factor(conn, ctx.user.id)
    if existing is not None and existing.status is mfa.MfaStatus.PENDING:
        try:
            secret = secretbox.open_(existing.sealed_secret, key).decode("ascii")
        except secretbox.SecretBoxError:
            # Unreadable pending secret: replace it rather than refuse. Nothing
            # has been proved against it, so nothing is lost -- and leaving the
            # advisor stuck on an undecryptable row would need an administrator
            # for a state that authenticates nobody.
            secret = mfa.new_secret()
            store.begin_mfa_enrolment(
                conn, user_id=ctx.user.id, sealed_secret=secretbox.seal(secret.encode(), key)
            )
    elif existing is not None and existing.is_active:
        return None
    else:
        secret = mfa.new_secret()
        store.begin_mfa_enrolment(
            conn, user_id=ctx.user.id, sealed_secret=secretbox.seal(secret.encode(), key)
        )

    return Enrolment(
        secret=secret,
        uri=mfa.provisioning_uri(secret, account=ctx.user.email),
        account=ctx.user.email,
    )


def complete_enrolment(
    conn: Any,
    challenge_token: str | None,
    code: str,
    *,
    user_agent: str | None = None,
    client_ip: str = "",
) -> tuple[LoginResult, list[str]]:
    """Prove possession, activate the factor, and only then open a session.

    Returns the session result and the plaintext recovery codes, which are the
    one and only time those exist outside the advisor's hands.
    """
    ctx = _context(conn, challenge_token)
    if ctx is None or not ctx.challenge.is_enrolment:
        return LoginResult(False, message=MFA_EXPIRED), []

    if _throttled(conn, ctx.user.id, client_ip):
        store.record_audit(
            conn, action="auth.mfa.enrol", result="denied",
            tenant_id=ctx.challenge.tenant_id, user_id=ctx.user.id,
            client_ip=client_ip, detail={"why": "throttled"},
        )
        return LoginResult(False, message=GENERIC_MFA_FAILURE), []

    factor = store.mfa_factor(conn, ctx.user.id)
    if factor is None or factor.status is not mfa.MfaStatus.PENDING:
        return LoginResult(False, message=MFA_EXPIRED), []

    try:
        secret = secretbox.open_(factor.sealed_secret, _mfa_key()).decode("ascii")
    except secretbox.SecretBoxError:
        # FAIL CLOSED. A secret that will not decrypt is a configuration fault
        # (wrong key) or corruption, and either way nobody can prove possession
        # of it. Deny; do not regenerate silently mid-verification.
        log.error("MFA secret could not be opened for user %s", ctx.user.id)
        return LoginResult(False, message=GENERIC_MFA_FAILURE), []

    verdict = mfa.verify(secret, code, last_step=factor.last_step)
    if not verdict.ok or verdict.step is None:
        store.record_mfa_attempt(
            conn, user_id=ctx.user.id, client_ip=client_ip, succeeded=False
        )
        store.record_audit(
            conn, action="auth.mfa.enrol", result="denied",
            tenant_id=ctx.challenge.tenant_id, user_id=ctx.user.id,
            client_ip=client_ip, detail={"why": verdict.reason},
        )
        return LoginResult(False, message=GENERIC_MFA_FAILURE), []

    if not store.activate_mfa(conn, user_id=ctx.user.id, step=verdict.step):
        # Another tab got there first. Treat as already enrolled rather than as
        # an error: the advisor's authenticator works, which is what they were
        # trying to establish.
        return LoginResult(False, message=MFA_EXPIRED), []

    codes = mfa.new_recovery_codes()
    store.replace_recovery_codes(
        conn,
        user_id=ctx.user.id,
        hashes=[mfa.hash_recovery_code(c, salt=ctx.user.id) for c in codes],
    )
    store.consume_mfa_challenge(conn, ctx.challenge.id)
    store.clear_mfa_attempts(conn, ctx.user.id)
    store.record_mfa_attempt(
        conn, user_id=ctx.user.id, client_ip=client_ip, succeeded=True
    )
    store.record_audit(
        conn, action="auth.mfa.enrolled", result="allowed",
        tenant_id=ctx.challenge.tenant_id, user_id=ctx.user.id,
        client_ip=client_ip, detail={"recovery_codes": len(codes)},
    )
    result = _open_session(
        conn,
        user=ctx.user,
        tenant_id=ctx.challenge.tenant_id,
        role=ctx.membership.role,
        tenant=ctx.membership.tenant,
        user_agent=user_agent,
        client_ip=client_ip,
    )
    return result, codes


def complete_mfa(
    conn: Any,
    challenge_token: str | None,
    code: str,
    *,
    user_agent: str | None = None,
    client_ip: str = "",
) -> LoginResult:
    """Verify a code against an enrolled factor and open the session."""
    ctx = _context(conn, challenge_token)
    if ctx is None or ctx.challenge.is_enrolment:
        return LoginResult(False, message=MFA_EXPIRED)

    if _throttled(conn, ctx.user.id, client_ip):
        store.record_audit(
            conn, action="auth.mfa", result="denied",
            tenant_id=ctx.challenge.tenant_id, user_id=ctx.user.id,
            client_ip=client_ip, detail={"why": "throttled"},
        )
        return LoginResult(False, message=GENERIC_MFA_FAILURE)

    factor = store.mfa_factor(conn, ctx.user.id)
    if factor is None or not factor.is_active:
        return LoginResult(False, message=MFA_EXPIRED)

    try:
        secret = secretbox.open_(factor.sealed_secret, _mfa_key()).decode("ascii")
    except secretbox.SecretBoxError:
        log.error("MFA secret could not be opened for user %s", ctx.user.id)
        return LoginResult(False, message=GENERIC_MFA_FAILURE)

    verdict = mfa.verify(secret, code, last_step=factor.last_step)
    if not verdict.ok or verdict.step is None:
        store.record_mfa_attempt(
            conn, user_id=ctx.user.id, client_ip=client_ip, succeeded=False
        )
        store.record_audit(
            conn, action="auth.mfa", result="denied",
            tenant_id=ctx.challenge.tenant_id, user_id=ctx.user.id,
            client_ip=client_ip, detail={"why": verdict.reason},
        )
        return LoginResult(False, message=GENERIC_MFA_FAILURE)

    # The replay guard is advanced BEFORE the session is opened, so a crash
    # between the two cannot leave a spent code usable.
    store.record_mfa_step(conn, user_id=ctx.user.id, step=verdict.step)
    store.consume_mfa_challenge(conn, ctx.challenge.id)
    store.clear_mfa_attempts(conn, ctx.user.id)
    store.record_mfa_attempt(
        conn, user_id=ctx.user.id, client_ip=client_ip, succeeded=True
    )
    store.record_audit(
        conn, action="auth.mfa", result="allowed",
        tenant_id=ctx.challenge.tenant_id, user_id=ctx.user.id, client_ip=client_ip,
    )
    return _open_session(
        conn,
        user=ctx.user,
        tenant_id=ctx.challenge.tenant_id,
        role=ctx.membership.role,
        tenant=ctx.membership.tenant,
        user_agent=user_agent,
        client_ip=client_ip,
    )


def complete_with_recovery(
    conn: Any,
    challenge_token: str | None,
    code: str,
    *,
    user_agent: str | None = None,
    client_ip: str = "",
) -> LoginResult:
    """Spend a single-use recovery code instead of a TOTP.

    The code is consumed by a conditional UPDATE, so it is spent exactly once
    even if two requests present it together -- and if the consumption cannot be
    committed, no session is opened, because the session is created after it in
    the same transaction.
    """
    ctx = _context(conn, challenge_token)
    if ctx is None or ctx.challenge.is_enrolment:
        return LoginResult(False, message=MFA_EXPIRED)

    if _throttled(conn, ctx.user.id, client_ip):
        return LoginResult(False, message=GENERIC_MFA_FAILURE)

    digest = mfa.hash_recovery_code(code, salt=ctx.user.id)
    if not digest or not store.consume_recovery_code(
        conn, user_id=ctx.user.id, code_hash=digest
    ):
        store.record_mfa_attempt(
            conn, user_id=ctx.user.id, client_ip=client_ip, succeeded=False
        )
        store.record_audit(
            conn, action="auth.mfa.recovery", result="denied",
            tenant_id=ctx.challenge.tenant_id, user_id=ctx.user.id,
            client_ip=client_ip, detail={"why": "invalid"},
        )
        return LoginResult(False, message=GENERIC_MFA_FAILURE)

    store.consume_mfa_challenge(conn, ctx.challenge.id)
    store.clear_mfa_attempts(conn, ctx.user.id)
    remaining = store.unused_recovery_codes(conn, ctx.user.id)
    store.record_audit(
        conn, action="auth.mfa.recovery", result="allowed",
        tenant_id=ctx.challenge.tenant_id, user_id=ctx.user.id,
        client_ip=client_ip, detail={"remaining": remaining},
    )
    return _open_session(
        conn,
        user=ctx.user,
        tenant_id=ctx.challenge.tenant_id,
        role=ctx.membership.role,
        tenant=ctx.membership.tenant,
        user_agent=user_agent,
        client_ip=client_ip,
    )


def regenerate_recovery_codes(conn: Any, user_id: str) -> list[str]:
    """A fresh set for an already-authenticated, MFA-verified caller.

    Every previous code stops working in the same statement that writes the new
    ones, so there is no window in which two sets are live.
    """
    factor = store.mfa_factor(conn, user_id)
    if factor is None or not factor.is_active:
        return []
    codes = mfa.new_recovery_codes()
    store.replace_recovery_codes(
        conn,
        user_id=user_id,
        hashes=[mfa.hash_recovery_code(c, salt=user_id) for c in codes],
    )
    return codes


def reset_mfa(conn: Any, user_id: str) -> None:
    """Destroy an account's factor. Used by the administrator's reset.

    FIVE EFFECTS, AND ALL FIVE MATTER. Dropping any one leaves a way back in
    with the old authenticator:

      * the encrypted secret is deleted, so the old app's codes match nothing;
      * every recovery code is deleted, so none of them survives the reset;
      * `last_step` goes with the row, so the replay state cannot carry over
        into the next enrolment;
      * open challenges are consumed, so one minted a second before the reset
        cannot complete against the secret just destroyed;
      * the caller revokes sessions -- done at the call site, because it is the
        only effect that is about the administrator's workspace rather than
        about the identity.
    """
    store.revoke_mfa_challenges(conn, user_id)
    conn.execute("DELETE FROM mfa_recovery_code WHERE user_id = %s", (user_id,))
    store.clear_mfa(conn, user_id)
    store.clear_mfa_attempts(conn, user_id)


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
