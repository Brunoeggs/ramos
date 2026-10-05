"""Identity, roles, permissions and the principal — the vocabulary of Phase 8.

Pure and I/O-free, like every other domain package here. Nothing in this module
opens a connection, reads a cookie or knows what a request is; it defines what a
caller *is* and what a caller *may do*, and leaves both the discovering and the
enforcing to layers that can be tested separately from the deciding.

The one idea worth holding on to: a `Principal` is the answer to "who is asking",
resolved once per request, and it is the only thing the policy layer consults. It
carries a tenant because every authorization question in this application is
tenant-relative, and it carries a resolved role rather than a role name so that a
membership revoked five minutes ago cannot be honoured by a session issued an hour
ago.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from types import MappingProxyType
from typing import Any


class Role(str, Enum):
    """What a person is within one tenant.

    Four, deliberately. The brief allows an enterprise IAM product and does not
    ask for one; four roles cover "runs the workspace", "manages people",
    "does the work" and "may look", which is the whole of what the screens
    distinguish. A fifth role with no screen behind it would be a setting rather
    than a capability.
    """

    OWNER = "owner"
    ADMIN = "admin"
    MEMBER = "member"
    VIEWER = "viewer"

    @property
    def label(self) -> str:
        return {
            Role.OWNER: "Owner",
            Role.ADMIN: "Admin",
            Role.MEMBER: "Member",
            Role.VIEWER: "Viewer",
        }[self]

    @property
    def describes(self) -> str:
        return {
            Role.OWNER: "Runs the workspace: everything an admin can do, plus workspace settings.",
            Role.ADMIN: "Manages people and keys, and does everything a member can do.",
            Role.MEMBER: "Builds portfolios, runs analysis, generates reports.",
            Role.VIEWER: "Reads everything in the workspace and changes nothing.",
        }[self]


class MembershipStatus(str, Enum):
    ACTIVE = "active"
    SUSPENDED = "suspended"


class Permission(str, Enum):
    """One capability. The unit authorization is expressed in.

    Named `noun.verb` so that a reader of a route table can tell what a route
    touches without opening it. Every one of these is checked somewhere; a
    permission nothing consults is a claim the system does not actually make.
    """

    PORTFOLIO_READ = "portfolio.read"
    PORTFOLIO_WRITE = "portfolio.write"
    #: Store an investor's questionnaire answers (Phase 5, Alignment).
    #:
    #: Named `client.write` until the Clients feature was removed, which is what
    #: made the misnomer visible: it never gated a client record. Its only two
    #: consumers are `POST /alignment` and `POST /api/investor/questionnaire`,
    #: both of which write a `risk_profile` row whose `subject_type` is always
    #: `user`. Renamed rather than deleted, because deleting it would have taken
    #: Alignment's write path with it.
    INVESTOR_PROFILE_WRITE = "investor_profile.write"
    ANALYTICS_READ = "analytics.read"
    SNAPSHOT_CREATE = "snapshot.create"
    REPORT_READ = "report.read"
    REPORT_GENERATE = "report.generate"
    #: Download the client Excel workbook — one model's, or every active model's.
    #:
    #: Its own permission rather than `PORTFOLIO_WRITE`, which is what those two
    #: routes used to require, and the reason is a distinction worth stating
    #: plainly: **the caller is not writing anything; the server is.**
    #:
    #: A download re-reads the saved Bloomberg master, refreshes vendor prices,
    #: and writes what came back. Every one of those writes lands in shared
    #: market-reference data — `price_bar`, `corporate_action`, fund composition,
    #: `security_volatility`, `security_enrichment` — or in a run log. Traced
    #: end to end: the flow never creates, alters or deletes a `portfolio`, a
    #: `portfolio_version` or a `position`, and `test_advisor_export.py` asserts
    #: that by counting rows across a real export.
    #:
    #: So requiring `PORTFOLIO_WRITE` was charging the caller for the server's
    #: own housekeeping. It meant an advisor whose whole job is to *read* models
    #: and hand a client a spreadsheet had to be given the power to rewrite
    #: holdings and weights, which is a far larger grant than the task needs and
    #: precisely the sort of bundling least privilege exists to break up.
    #:
    #: Named for the object, matching `ActivityKind.WORKBOOK_EXPORTED` — the
    #: word this codebase already uses for the thing that comes out.
    WORKBOOK_EXPORT = "workbook.export"

    #: The Bloomberg workstation agent, and nothing else. It reads the security
    #: universe it must refresh and returns the resolved values.
    #:
    #: Its own permission rather than TENANT_MANAGE, which is what the browser
    #: routes for the same workbook carry. An agent is an unattended program
    #: holding a long-lived credential on a Windows desktop; giving it the
    #: permission that also administers the workspace would make that credential
    #: worth stealing for reasons unrelated to Bloomberg. This one authorises
    #: two routes and nothing else, and it is granted to no role -- only to an
    #: API key, whose authority is its scopes intersected with its owner's.
    ENRICHMENT_SYNC = "enrichment.sync"

    #: THE PORTFOLIO MANAGER'S MODEL WORKSPACE: the fourteen sections that hang
    #: off `/models/{id}/`. Holdings (which is the builder), Stats, Analytics,
    #: Benchmarks, Risk, Alignment, Projections, Scenarios, Strategies,
    #: Monitoring, Transition, Reports, Options, Activity.
    #:
    #: **Its own permission because those fourteen are one product surface and
    #: were riding on five different ones.** Eight sat on `ANALYTICS_READ`, but
    #: Holdings and Activity sat on `PORTFOLIO_READ`, Monitoring on
    #: `MONITORING_READ` and Reports on `REPORT_READ` -- three permissions an
    #: advisor genuinely holds and must keep. So no existing permission could
    #: close the workspace without also taking away something the advisor's own
    #: job needs, and `PORTFOLIO_READ` in particular is what the advisor's model
    #: sheet and the fund drill-down are gated on.
    #:
    #: Holdings is the sharpest case and the reason this is not cosmetic: that
    #: route renders the BUILDER. A viewer could not save from it -- every write
    #: is `PORTFOLIO_WRITE` -- but they could read the model-construction screen
    #: by typing its URL, which is exactly what the advisor product says they
    #: are not for.
    #:
    #: `/models/{id}` itself is deliberately NOT here. It stays `PORTFOLIO_READ`
    #: because it is the one route whose rendering differs by role: the cockpit
    #: for a manager, the read-only model sheet for an advisor.
    MODEL_WORKSPACE = "model.workspace"
    #: Use the stateless RCG risk-profile questionnaire (`/risk-profile`).
    #:
    #: **Named for the tool, not for a client, because there is no client.** The
    #: questionnaire collects no identifier, stores nothing and creates no
    #: record; it scores eight answers and names the model whose band the score
    #: falls in. A `CLIENT_*` permission would both misdescribe it and reopen the
    #: naming the Clients removal closed.
    #:
    #: It is a `use` rather than a `read` or a `write`. Nothing is read that the
    #: holder could not already read -- the model resolver's one query is
    #: `PORTFOLIO_READ` territory, which a viewer holds -- and nothing is
    #: written at all. What this grants is reaching the tool, which is why it can
    #: sit in `_VIEWER` without widening anybody's authority over stored data.
    RISK_PROFILE_USE = "riskprofile.use"
    MONITORING_READ = "monitoring.read"
    MONITORING_WRITE = "monitoring.write"
    TRANSITION_WRITE = "transition.write"
    SCENARIO_RUN = "scenario.run"
    OPTIMIZER_RUN = "optimizer.run"
    SECURITY_ONBOARD = "security.onboard"
    USER_MANAGE = "user.manage"
    TENANT_MANAGE = "tenant.manage"
    APIKEY_MANAGE = "apikey.manage"
    AUDIT_READ = "audit.read"

    @property
    def label(self) -> str:
        noun, _, verb = self.value.partition(".")
        return f"{noun.replace('_', ' ').capitalize()} — {verb}"


#: Everything a reader may do. The base every other role builds on, and it
#: contains nothing that changes anything the workspace owns.
#:
#: That wording is more careful than it used to be, because of one member.
#: `WORKBOOK_EXPORT` lets a viewer download the client workbook, and building
#: that workbook makes the *server* fetch and store fresh market data. Nothing
#: the viewer owns changes — not a portfolio, not a version, not a position, not
#: a client, not a report, not a snapshot — and nothing they could not already
#: read becomes readable. What they gain is the ability to ask the server to
#: bring its own market data up to date and hand them a file.
#:
#: This is the advisor role. An advisor reads models, shows clients their
#: holdings, and sends them a spreadsheet; they do not build books. Bundling
#: that spreadsheet with `PORTFOLIO_WRITE` — which is where it was — meant the
#: only way to let somebody download was to let them rewrite holdings.
#:
#: The cost, stated rather than buried: a viewer can now spend the deployment's
#: single shared vendor credential. That is bounded by controls the refresh
#: already had for everyone — a ninety-second per-model cooldown, five minutes
#: for the batch, a per-run security cap, and a Postgres advisory lock — and it
#: is the same spend an ordinary member could already trigger.
#: **`ANALYTICS_READ` WAS HERE AND IS NOT ANY MORE.** An advisor is not a
#: portfolio manager, and the whole analytical surface -- the Risk screen, the
#: Analytics screen, Benchmarks, Alignment, Projections, Transition, Options,
#: every one of their pre-Phase-9 paths, and the JSON siblings that return the
#: same payloads -- is classified on it. Leaving it here meant the advisor's
#: simplified product was a matter of which links were drawn: the screens
#: themselves answered a typed URL exactly as they answer a manager's.
#:
#: It moved DOWN to `_MEMBER` rather than being deleted. The roles nest by
#: construction (`_MEMBER = _VIEWER | {...}`), so a permission removed here
#: vanishes from every role above it; re-granting it one tier up is what keeps
#: a manager, an admin and an owner exactly as they were.
#:
#: What an advisor keeps is the list below, and each earns its place: the model
#: sheet and the fund drill-down are `PORTFOLIO_READ`; the Excel download and
#: the market refresh are `WORKBOOK_EXPORT`; `REPORT_READ` and
#: `MONITORING_READ` are read capabilities the firm's own role brief gives an
#: advisor and which have nothing to do with the model workspace.
_VIEWER: frozenset[Permission] = frozenset(
    {
        Permission.PORTFOLIO_READ,
        # REPORT_READ moved to `_MEMBER` below. Reports are unfinished and are
        # not the compliance-approved client deliverable, so an advisor -- the
        # role that sits with a client -- must not reach one until that format
        # is settled. Moved DOWN rather than deleted, because the roles nest by
        # construction and a permission removed here vanishes from every role
        # above it. Temporary, and the reason is a product decision rather than
        # anything about the report engine, which is untouched.
        Permission.MONITORING_READ,
        Permission.WORKBOOK_EXPORT,
        # The stateless risk-profile questionnaire. An advisor sitting with a
        # prospective client is exactly who this tool is for, so the grant goes
        # here and every higher role inherits it -- the roles are nested
        # supersets, so there is no way to give it to an advisor alone, and no
        # reason to want one.
        #
        # It widens nothing about stored data: the questionnaire writes nothing,
        # and its only read is of portfolios a viewer already holds
        # `PORTFOLIO_READ` for.
        Permission.RISK_PROFILE_USE,
    }
)

#: A member does the work: builds books, runs models, produces deliverables.
#: Notably absent is anything to do with people or credentials.
_MEMBER: frozenset[Permission] = _VIEWER | frozenset(
    {
        # Re-granted one tier up, so a manager, an admin and an owner keep every
        # report capability they had. Only the advisor loses it.
        Permission.REPORT_READ,
        # Both of these were reachable by every role before the advisor split
        # and still are for everybody from a member up. They are named here
        # rather than in `_VIEWER` because a manager holds them and an advisor
        # does not -- which is the entire difference between the two products.
        Permission.ANALYTICS_READ,
        Permission.MODEL_WORKSPACE,
        Permission.PORTFOLIO_WRITE,
        Permission.INVESTOR_PROFILE_WRITE,
        Permission.SNAPSHOT_CREATE,
        Permission.REPORT_GENERATE,
        Permission.MONITORING_WRITE,
        Permission.TRANSITION_WRITE,
        Permission.SCENARIO_RUN,
        Permission.OPTIMIZER_RUN,
        Permission.SECURITY_ONBOARD,
    }
)

#: An admin additionally manages who is in the workspace and what keys exist.
_ADMIN: frozenset[Permission] = _MEMBER | frozenset(
    {
        Permission.USER_MANAGE,
        Permission.APIKEY_MANAGE,
        Permission.AUDIT_READ,
    }
)

#: An owner additionally holds the workspace itself.
_OWNER: frozenset[Permission] = _ADMIN | frozenset(
    {
        Permission.TENANT_MANAGE,
        # The agent scope has to be reachable by SOMEBODY, because a key's
        # authority is its scopes INTERSECTED with its owner's role -- a
        # permission no role carries makes every key holding it inert.
        #
        # Owner and only owner, matching `/admin/enrichment/*`, which is
        # TENANT_MANAGE. The Bloomberg master is administered by whoever runs
        # the workspace, so the agent that refreshes it is created by them too.
        # A member or a viewer cannot mint an agent key, and an owner's agent
        # key carries this one permission and nothing else.
        Permission.ENRICHMENT_SYNC,
    }
)

#: The role-to-capability map. One table, consulted by one function, so that a
#: question about what a viewer may do has exactly one place to be answered.
ROLE_PERMISSIONS: Mapping[Role, frozenset[Permission]] = MappingProxyType(
    {
        Role.VIEWER: _VIEWER,
        Role.MEMBER: _MEMBER,
        Role.ADMIN: _ADMIN,
        Role.OWNER: _OWNER,
    }
)

#: Roles ordered by breadth, for the "may this person hand out that role" check.
#: An admin may not create an owner: privilege escalation by generosity is still
#: privilege escalation.
ROLE_RANK: Mapping[Role, int] = MappingProxyType(
    {Role.VIEWER: 0, Role.MEMBER: 1, Role.ADMIN: 2, Role.OWNER: 3}
)


class Scope(str, Enum):
    """What an API key is allowed to reach.

    Read-oriented on purpose (§37). A key's effective permissions are the
    intersection of its scopes with its owner's role, so a scope can only ever
    narrow — never widen — what the person who created it could already do.
    """

    ANALYTICS_READ = "analytics:read"
    PORTFOLIOS_READ = "portfolios:read"
    REPORTS_READ = "reports:read"
    SCENARIOS_RUN = "scenarios:run"

    #: The workstation agent. Deliberately the only WRITE-adjacent scope, and
    #: it writes exactly one thing: an enrichment snapshot. It cannot read a
    #: portfolio, a client, a report or an analytic result.
    ENRICHMENT_SYNC = "enrichment:sync"

    @property
    def label(self) -> str:
        return {
            Scope.ANALYTICS_READ: "Read analytics, risk and alignment",
            Scope.PORTFOLIOS_READ: "List and read portfolios",
            Scope.REPORTS_READ: "List and read generated reports",
            Scope.SCENARIOS_RUN: "Run scenarios and read the results",
            Scope.ENRICHMENT_SYNC: "Synchronize Bloomberg enrichment (workstation agent)",
        }[self]


#: What each scope grants, expressed in the same permission vocabulary the browser
#: session uses. Sharing the vocabulary is what makes "a key can do no more than
#: its owner" a set intersection rather than a second policy to keep in step.
SCOPE_PERMISSIONS: Mapping[Scope, frozenset[Permission]] = MappingProxyType(
    {
        Scope.ANALYTICS_READ: frozenset(
            {Permission.ANALYTICS_READ, Permission.PORTFOLIO_READ}
        ),
        Scope.PORTFOLIOS_READ: frozenset({Permission.PORTFOLIO_READ}),
        Scope.REPORTS_READ: frozenset({Permission.REPORT_READ, Permission.PORTFOLIO_READ}),
        Scope.SCENARIOS_RUN: frozenset(
            {Permission.SCENARIO_RUN, Permission.PORTFOLIO_READ, Permission.ANALYTICS_READ}
        ),
        # ONE permission, and notably NOT PORTFOLIO_READ -- which every other
        # scope carries, because every other scope answers questions about a
        # portfolio. The agent never sees one. It is handed a list of tickers
        # and hands back Bloomberg values for them; the models those tickers
        # came from are none of its business, and a key that could enumerate
        # them would be a key worth more than the job needs.
        Scope.ENRICHMENT_SYNC: frozenset({Permission.ENRICHMENT_SYNC}),
    }
)


class ActorKind(str, Enum):
    """How the caller proved who they are.

    Kept on the principal because some actions are reasonable from a browser and
    not from a key. It is also the field an audit reader needs first: "a person
    did this" and "a script did this" are different events.
    """

    USER = "user"
    API_KEY = "api_key"
    SYSTEM = "system"


@dataclass(frozen=True, slots=True)
class Tenant:
    id: str
    slug: str
    name: str
    is_active: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "slug": self.slug, "name": self.name, "active": self.is_active}


@dataclass(frozen=True, slots=True)
class User:
    id: str
    email: str
    name: str | None = None
    is_enabled: bool = True
    has_password: bool = False
    last_login_at: datetime | None = None

    @property
    def display(self) -> str:
        return self.name or self.email

    def as_dict(self) -> dict[str, Any]:
        """Never includes the hash. There is no field here it could travel in."""
        return {
            "id": self.id,
            "email": self.email,
            "name": self.name,
            "enabled": self.is_enabled,
            "has_password": self.has_password,
            "last_login_at": self.last_login_at.isoformat() if self.last_login_at else None,
        }


@dataclass(frozen=True, slots=True)
class Membership:
    tenant: Tenant
    role: Role
    status: MembershipStatus = MembershipStatus.ACTIVE

    @property
    def is_active(self) -> bool:
        return self.status is MembershipStatus.ACTIVE and self.tenant.is_active


@dataclass(frozen=True, slots=True)
class Principal:
    """Who is asking, resolved once per request.

    `permissions` is computed at construction from the role — and, for a key, from
    the intersection with its scopes — rather than stored on the session. That is
    the whole reason a role change takes effect on the next request instead of at
    the next login: nothing about a principal is remembered between requests, so
    there is no stale copy to honour.
    """

    user: User
    tenant: Tenant
    role: Role
    permissions: frozenset[Permission]
    actor: ActorKind = ActorKind.USER
    session_id: str | None = None
    api_key_id: str | None = None
    scopes: tuple[Scope, ...] = ()

    @property
    def user_id(self) -> str:
        return self.user.id

    @property
    def tenant_id(self) -> str:
        return self.tenant.id

    def can(self, permission: Permission) -> bool:
        return permission in self.permissions

    def as_dict(self) -> dict[str, Any]:
        return {
            "user": self.user.as_dict(),
            "tenant": self.tenant.as_dict(),
            "role": self.role.value,
            "actor": self.actor.value,
            "scopes": [s.value for s in self.scopes],
            "permissions": sorted(p.value for p in self.permissions),
        }


def permissions_for(role: Role) -> frozenset[Permission]:
    return ROLE_PERMISSIONS[role]


def principal_for_session(
    user: User, tenant: Tenant, role: Role, *, session_id: str | None = None
) -> Principal:
    return Principal(
        user=user,
        tenant=tenant,
        role=role,
        permissions=permissions_for(role),
        actor=ActorKind.USER,
        session_id=session_id,
    )


def principal_for_key(
    user: User,
    tenant: Tenant,
    role: Role,
    scopes: Sequence[Scope],
    *,
    api_key_id: str | None = None,
) -> Principal:
    """A key's authority is its scopes *intersected with* its owner's role.

    Intersection rather than union, and the direction matters: a key created by a
    viewer with an `analytics:read` scope reads analytics, and the same key created
    by an admin still only reads analytics. Demoting the owner to viewer narrows
    every key they hold without anyone having to remember to revoke them.
    """
    granted: frozenset[Permission] = frozenset()
    for scope in scopes:
        granted |= SCOPE_PERMISSIONS.get(scope, frozenset())
    return Principal(
        user=user,
        tenant=tenant,
        role=role,
        permissions=granted & permissions_for(role),
        actor=ActorKind.API_KEY,
        api_key_id=api_key_id,
        scopes=tuple(scopes),
    )
