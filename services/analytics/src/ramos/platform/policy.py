"""The one place an authorization question is answered.

Every route, every service and every tool asks here. The alternative — an
`if obj.owner_id != user.id` at each of the roughly ninety route handlers — is
not a policy, it is ninety opportunities to write a policy slightly differently,
and the one that is wrong looks exactly like the eighty-nine that are right.

Three rules shape everything below.

**Deny is the default.** `decide` has no branch that falls through to allowed.
Every `Allow` is returned by a named check that had to succeed.

**A denial says why, to the log, and not to the caller.** `Decision.reason` is
written for an audit reader; `Decision.public` is what a browser or an API client
is told. They differ deliberately: "portfolio 8f3c… belongs to tenant b12a…" is
exactly what an audit trail needs and exactly what an attacker enumerating UUIDs
would like to have confirmed.

**Authorization is not row filtering, and neither replaces the other.** This module
answers "may this principal do this"; the database's row-level policies answer
"which rows exist for this principal". A viewer denied `portfolio.write` here is a
different protection from a member of another tenant seeing no rows there, and
removing either one leaves a hole the other does not cover.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from ramos.platform.types import (
    ROLE_RANK,
    ActorKind,
    Membership,
    Permission,
    Principal,
    Role,
)


class DenialCode(str, Enum):
    """Why something was refused. Stable strings — audit rows keep them forever."""

    NOT_AUTHENTICATED = "not_authenticated"
    ACCOUNT_DISABLED = "account_disabled"
    NO_MEMBERSHIP = "no_membership"
    MEMBERSHIP_SUSPENDED = "membership_suspended"
    TENANT_INACTIVE = "tenant_inactive"
    MISSING_PERMISSION = "missing_permission"
    WRONG_TENANT = "wrong_tenant"
    OUT_OF_SCOPE = "out_of_scope"
    ROLE_ESCALATION = "role_escalation"
    SELF_DEMOTION = "self_demotion"
    LAST_OWNER = "last_owner"


#: What a refused caller is told. Deliberately coarse: the map is many-to-few, so
#: that "this object belongs to somebody else" and "this object does not exist"
#: are indistinguishable from outside (§19).
_PUBLIC: dict[DenialCode, str] = {
    DenialCode.NOT_AUTHENTICATED: "Sign in to continue.",
    DenialCode.ACCOUNT_DISABLED: "This account cannot sign in.",
    DenialCode.NO_MEMBERSHIP: "Not found.",
    DenialCode.MEMBERSHIP_SUSPENDED: "Your access to this workspace is suspended.",
    DenialCode.TENANT_INACTIVE: "This workspace is not active.",
    DenialCode.MISSING_PERMISSION: "Your role does not allow that.",
    DenialCode.WRONG_TENANT: "Not found.",
    DenialCode.OUT_OF_SCOPE: "This key's scopes do not allow that.",
    DenialCode.ROLE_ESCALATION: "You cannot grant a role above your own.",
    DenialCode.SELF_DEMOTION: "You cannot change your own role.",
    DenialCode.LAST_OWNER: "A workspace must keep at least one owner.",
}


@dataclass(frozen=True, slots=True)
class Decision:
    """Allowed or not, with two explanations for two audiences."""

    allowed: bool
    code: DenialCode | None = None
    reason: str = ""

    @property
    def public(self) -> str:
        """What the caller sees. Never the resource id, never the owning tenant."""
        if self.allowed:
            return ""
        return _PUBLIC.get(self.code or DenialCode.MISSING_PERMISSION, "Not found.")

    def __bool__(self) -> bool:
        return self.allowed


ALLOW = Decision(True)


def _deny(code: DenialCode, reason: str) -> Decision:
    return Decision(False, code, reason)


class Unauthorized(Exception):
    """Raised by `require`. Carries the decision so the caller can audit it."""

    def __init__(self, decision: Decision) -> None:
        super().__init__(decision.reason or decision.public)
        self.decision = decision


def decide(
    principal: Principal | None,
    permission: Permission,
    *,
    tenant_id: str | None = None,
) -> Decision:
    """May this principal exercise this permission, on an object in this tenant?

    `tenant_id` is the tenant of the *object* being acted on, when there is one.
    Passing it is what turns "may a member write portfolios" into "may this member
    write *this* portfolio", and it is the check that a caller who has looked up an
    object by a bare id must not skip. The database will also refuse to return that
    object, which is the belt; this is the braces, and it produces an auditable
    denial rather than a puzzling empty result.
    """
    if principal is None:
        return _deny(DenialCode.NOT_AUTHENTICATED, "no principal on the request")

    if not principal.user.is_enabled:
        return _deny(
            DenialCode.ACCOUNT_DISABLED, f"user {principal.user_id} is disabled"
        )

    if not principal.tenant.is_active:
        return _deny(
            DenialCode.TENANT_INACTIVE, f"tenant {principal.tenant_id} is inactive"
        )

    if tenant_id is not None and tenant_id != principal.tenant_id:
        return _deny(
            DenialCode.WRONG_TENANT,
            f"object in tenant {tenant_id}, principal in {principal.tenant_id}",
        )

    if permission not in principal.permissions:
        # A key that was scoped too narrowly and a role that is too junior are
        # different problems for whoever has to fix them, so they are told apart
        # here rather than both surfacing as "not allowed".
        if principal.actor is ActorKind.API_KEY:
            from ramos.platform.types import permissions_for

            if permission in permissions_for(principal.role):
                return _deny(
                    DenialCode.OUT_OF_SCOPE,
                    f"key {principal.api_key_id} lacks a scope granting {permission.value}",
                )
        return _deny(
            DenialCode.MISSING_PERMISSION,
            f"role {principal.role.value} lacks {permission.value}",
        )

    return ALLOW


def require(
    principal: Principal | None,
    permission: Permission,
    *,
    tenant_id: str | None = None,
) -> None:
    """`decide`, but raising. For call sites that have nothing useful to do on a no."""
    decision = decide(principal, permission, tenant_id=tenant_id)
    if not decision.allowed:
        raise Unauthorized(decision)


def membership_decision(membership: Membership | None) -> Decision:
    """Is this membership one a session may currently act through?

    Called on every request rather than at login. A membership suspended at
    11:00 must stop working at 11:00, not whenever the session happens to expire —
    which is the difference between revoking access and scheduling it.
    """
    if membership is None:
        return _deny(DenialCode.NO_MEMBERSHIP, "no membership in the requested tenant")
    if not membership.tenant.is_active:
        return _deny(
            DenialCode.TENANT_INACTIVE, f"tenant {membership.tenant.id} is inactive"
        )
    if not membership.is_active:
        return _deny(
            DenialCode.MEMBERSHIP_SUSPENDED,
            f"membership in {membership.tenant.id} is {membership.status.value}",
        )
    return ALLOW


def can_grant_role(actor: Principal, role: Role) -> Decision:
    """May this person hand out that role?

    Never a role above their own. An admin who can mint owners is an owner with
    an extra step, and the extra step is not a security boundary.
    """
    if not actor.can(Permission.USER_MANAGE):
        return _deny(
            DenialCode.MISSING_PERMISSION,
            f"role {actor.role.value} lacks {Permission.USER_MANAGE.value}",
        )
    if ROLE_RANK[role] > ROLE_RANK[actor.role]:
        return _deny(
            DenialCode.ROLE_ESCALATION,
            f"{actor.role.value} attempted to grant {role.value}",
        )
    return ALLOW


def outranks(actor: Principal, current_role: Role) -> Decision:
    """May this person act on somebody currently holding that role?

    **The half `can_grant_role` does not cover.** That function asks whether the
    role being handed out is above the actor's; this asks whether the person being
    acted on is. Without it an admin could set an owner to viewer — escalation by
    subtraction, which arrives at the same place as escalation by addition and was
    unguarded while the addition was not. Repeated against every owner but one, it
    leaves the admin the effective top of a workspace they do not own.

    Strictly greater, so peers may manage peers: an admin may suspend another
    admin, which is ordinary workspace administration. What is refused is reaching
    *upward*.
    """
    if ROLE_RANK[current_role] > ROLE_RANK[actor.role]:
        return _deny(
            DenialCode.ROLE_ESCALATION,
            f"{actor.role.value} attempted to act on a {current_role.value}",
        )
    return ALLOW


def can_change_membership(
    actor: Principal,
    target_user_id: str,
    new_role: Role,
    *,
    current_role: Role,
    owners_remaining: int,
) -> Decision:
    """May this person change that person's membership?

    Four guards, and each closes a different door.

    * The role being granted may not be above the actor's — no minting owners.
    * The role being *taken away* may not be above the actor's either, which is
      what `outranks` is for and what the first version missed.
    * Nobody changes their own role: it is either a no-op or a self-promotion.
    * The last owner cannot be demoted, because a workspace with no owner has
      nobody who can appoint one — an unrecoverable state reachable by one
      ordinary click.
    """
    grant = can_grant_role(actor, new_role)
    if not grant.allowed:
        return grant
    reach = outranks(actor, current_role)
    if not reach.allowed:
        return reach
    if target_user_id == actor.user_id:
        return _deny(
            DenialCode.SELF_DEMOTION, f"user {actor.user_id} attempted to set own role"
        )
    if owners_remaining <= 0:
        return _deny(
            DenialCode.LAST_OWNER, "change would leave the workspace with no owner"
        )
    return ALLOW


def can_change_status(
    actor: Principal,
    target_user_id: str,
    *,
    current_role: Role,
    suspending: bool,
    owners_remaining: int,
) -> Decision:
    """May this person suspend or restore that person's access?

    Suspending revokes every session the target holds, so it is at least as
    powerful as a demotion and was previously guarded by less: the first version
    checked only "not yourself" and "not the last owner", which let an admin lock
    an owner out of their own workspace.
    """
    if not actor.can(Permission.USER_MANAGE):
        return _deny(
            DenialCode.MISSING_PERMISSION,
            f"role {actor.role.value} lacks {Permission.USER_MANAGE.value}",
        )
    reach = outranks(actor, current_role)
    if not reach.allowed:
        return reach
    if target_user_id == actor.user_id:
        return _deny(
            DenialCode.SELF_DEMOTION, f"user {actor.user_id} attempted to suspend self"
        )
    if suspending and current_role is Role.OWNER and owners_remaining <= 0:
        return _deny(
            DenialCode.LAST_OWNER, "suspension would leave the workspace with no owner"
        )
    return ALLOW


def can_reset_password(
    actor: Principal, target_user_id: str, *, current_role: Role
) -> Decision:
    """May this person set a replacement password for that person?

    The same three guards as every other membership action, and one deliberate
    refusal that is easy to read as an oversight.

    **Nobody resets their own password here.** The self-service path at
    `/account/password` requires the *current* password, and that requirement is
    the only thing standing between a stolen session cookie and a permanent
    takeover: an attacker riding a live session cannot change the password
    without knowing it, so the real owner can still sign in and revoke. An
    administrator's own session reaching a no-old-password reset would delete
    that protection for exactly the accounts worth stealing. An owner who has
    genuinely forgotten their own password is the `jobs.bootstrap` case, which
    needs a shell on the host -- an operational dependency written down in the
    deployment guide rather than a hole in the application.

    `outranks` is what stops an admin reaching upward. It matters more here than
    almost anywhere else: a password reset is a complete account takeover, so an
    admin able to reset an owner's password *is* an owner, without the audit row
    saying a role ever changed. That is escalation by credential rather than by
    permission, and it is the same door `outranks` was written to close on
    demotion.

    There is no `owners_remaining` guard, and that is correct rather than
    forgotten: a reset removes nobody's role. The workspace has exactly as many
    owners afterwards as before.
    """
    if not actor.can(Permission.USER_MANAGE):
        return _deny(
            DenialCode.MISSING_PERMISSION,
            f"role {actor.role.value} lacks {Permission.USER_MANAGE.value}",
        )
    reach = outranks(actor, current_role)
    if not reach.allowed:
        return reach
    if target_user_id == actor.user_id:
        return _deny(
            DenialCode.SELF_DEMOTION,
            f"user {actor.user_id} attempted to reset their own password",
        )
    return ALLOW


def can_remove_member(
    actor: Principal,
    target_user_id: str,
    *,
    current_role: Role,
    owners_remaining: int,
) -> Decision:
    """May this person remove that person from the workspace?

    **Removal takes away a membership, not an identity**, and the guards are the
    same four every other membership action carries -- deliberately, because the
    thing an attacker wants from a delete button is exactly what they want from a
    demotion, and a new verb must not come with a weaker gate.

    * `USER_MANAGE`, like every action on this screen.
    * `outranks`, so an admin cannot reach an owner. Without it removal would be
      the cheapest escalation in the application: an admin who cannot demote an
      owner but *can* remove one has the same power with one fewer step, and the
      audit row would say "removed" rather than "escalated".
    * Never yourself. `can_change_status` refuses self-suspension for the same
      reason, and removal is worse: suspension is reversible by anybody with the
      permission, while removing your own membership takes away the permission
      that would let you undo it. A lone owner doing it by accident locks the
      workspace permanently.
    * Never the last owner. A workspace with no owner has nobody who can appoint
      one, and unlike a demotion there is not even a role left to restore.

    **An owner MAY remove another owner while one remains**, which mirrors
    `can_change_status` exactly rather than inventing a stricter rule for this
    verb. `owners_remaining` is the count EXCLUDING the target, so the caller
    asks "who would be left", and the guard reads as the invariant it protects.

    There is no automatic ownership transfer here and there must not be: handing
    somebody else's role away as a side effect of a delete button is a promotion
    nobody asked for, performed by a person who may not be entitled to grant it.

    `SELF_DEMOTION` is reused rather than a new code being minted. The existing
    code already means "you attempted to act on yourself in a way the workspace
    cannot allow", `can_change_status` uses it for self-suspension, and a second
    code for the same shape of refusal would make the audit trail harder to read
    rather than more precise.
    """
    if not actor.can(Permission.USER_MANAGE):
        return _deny(
            DenialCode.MISSING_PERMISSION,
            f"role {actor.role.value} lacks {Permission.USER_MANAGE.value}",
        )
    reach = outranks(actor, current_role)
    if not reach.allowed:
        return reach
    if target_user_id == actor.user_id:
        return _deny(
            DenialCode.SELF_DEMOTION,
            f"user {actor.user_id} attempted to remove their own membership",
        )
    if current_role is Role.OWNER and owners_remaining <= 0:
        return _deny(
            DenialCode.LAST_OWNER, "removal would leave the workspace with no owner"
        )
    return ALLOW
