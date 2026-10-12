"""What every route requires. The security inventory, as data.

The brief asks for a machine-readable route classification and for tests to prove
"everything defaults protected" rather than assuming it (§28). This module is that
classification, and the proof is two tests in `test_security_routes.py`: one
asserts every route the application serves appears here, the other asserts every
entry here still corresponds to a real route. Between them, a route added without
a decision about who may reach it fails the suite instead of shipping open.

`ACCESS` is keyed on `(method, path template)` — the template, with its `{braces}`
intact, because that is what Starlette hands back on a matched request and it is
the only key that cannot drift from the routing table.

The default is `None`, and `access_for` returning `None` means deny. Nothing here
is protected by having been thought about; the unclassified route is refused, and
the refusal is what sends whoever added it to this file.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType

from ramos.platform.types import Permission


class Access(str, Enum):
    """How much a caller must prove to reach a route."""

    #: No identity at all. The sign-in page, the static assets, the health probe.
    PUBLIC = "public"
    #: Any signed-in member of any workspace. Used where the route reveals nothing
    #: tenant-owned — the settings page, the docs.
    AUTHENTICATED = "authenticated"
    #: A signed-in member whose role carries a named permission.
    PERMISSION = "permission"


@dataclass(frozen=True, slots=True)
class RouteAccess:
    """One row of the inventory."""

    access: Access
    permission: Permission | None = None
    #: Whether a browser POST here needs a CSRF token. True for every
    #: cookie-authenticated state change; the field exists so that the handful of
    #: exceptions have to be written down and justified rather than merely omitted.
    csrf: bool = False
    #: Reachable with an API key rather than a session cookie. Only the public
    #: API sets this — the internal browser routes are for browsers (§34).
    api_key: bool = False
    note: str = ""


def _pub(note: str = "") -> RouteAccess:
    return RouteAccess(Access.PUBLIC, note=note)


def _auth(note: str = "") -> RouteAccess:
    return RouteAccess(Access.AUTHENTICATED, note=note)


def _perm(permission: Permission, *, csrf: bool = False, note: str = "") -> RouteAccess:
    return RouteAccess(Access.PERMISSION, permission, csrf=csrf, note=note)


P = Permission

#: The inventory. Grouped the way the application is, so a reviewer can read one
#: screen's whole surface without searching.
ACCESS: Mapping[tuple[str, str], RouteAccess] = MappingProxyType(
    {
        # ------------------------------------------------------------ anonymous
        ("GET", "/login"): _pub("The sign-in form itself."),
        ("POST", "/login"): RouteAccess(
            Access.PUBLIC,
            csrf=False,
            note=(
                "No CSRF token: there is no session yet to bind one to. A "
                "cross-site post here can only log somebody in as the attacker, "
                "which is a real nuisance but not a disclosure, and the fix for it "
                "is an origin check rather than a token that cannot exist."
            ),
        ),
        # ------------------------------------------------------ second factor
        #
        # PUBLIC, for exactly the reason `/login` is: there is no session yet.
        # What stands in for one is the challenge cookie, which the handler
        # resolves against `mfa_challenge` -- a table `resolve_session` does not
        # read, so holding it cannot produce a Principal and cannot reach any
        # other route in this inventory.
        #
        # `csrf=False` in THIS table, and that is not the same as unprotected.
        # The middleware's CSRF check validates against a SESSION secret, and a
        # caller here has no session for it to check against; it would refuse
        # every legitimate submission. The route protects itself instead, with a
        # token bound to the challenge token (`_challenge_csrf` in api/auth.py)
        # -- the same HMAC construction, over the secret that actually exists at
        # this point. Written down here rather than merely omitted, because an
        # unexplained `csrf=False` is indistinguishable from an oversight.
        ("GET", "/login/mfa"): _pub(
            "The second-factor screen: enrolment or a code prompt, chosen by "
            "the challenge. Reachable only with a live challenge cookie."
        ),
        ("POST", "/login/mfa"): RouteAccess(
            Access.PUBLIC,
            csrf=False,
            note=(
                "Verifies a TOTP or a recovery code and, only on success, opens "
                "the session. CSRF is enforced in the handler against the "
                "challenge token, because no session secret exists yet for the "
                "middleware's check to use."
            ),
        ),
        ("POST", "/logout"): RouteAccess(
            Access.AUTHENTICATED,
            csrf=True,
            note="CSRF-protected: forced logout is a denial of service.",
        ),
        ("GET", "/api/health"): _pub(
            "Liveness, for a tunnel or service manager that cannot hold a "
            "credential. Answers {status} and nothing else — the build, the "
            "vendor-integration state and the analytic conventions moved to "
            "/api/health/detail, because an anonymous caller learning which "
            "build is running is reconnaissance (§53)."
        ),
        # The operator's view of the probe: engine version, database verdict,
        # whether a vendor key is configured, conventions. Every one of those is
        # system information an advisor has no use for, and `_auth()` admitted
        # them. The anonymous `/api/health` is unchanged and still answers
        # `{"status": "ok"}` and nothing else.
        ("GET", "/api/health/detail"): _perm(P.ANALYTICS_READ),
        # ------------------------------------------------------------- the shell
        ("GET", "/"): _perm(
            P.PORTFOLIO_READ,
            note="Phase 9: redirects to /models. Classified as its target, not as "
                 "public — a redirect is a response, and an anonymous caller must "
                 "meet /login here rather than be bounced and refused one hop later.",
        ),
        # Renders the database host and name and the market-data key's
        # metadata. An advisor needs none of it for the model sheet, and
        # `_auth()` admitted every signed-in caller. Their own account
        # controls live at /account/* and are untouched.
        # Documentation. `_auth()` and not a permission: both documents are
        # for every signed-in Ramos role -- an advisor is exactly who the manual
        # and the disclosure are written for -- and neither discloses anything
        # about a model, a client or the platform's internals. Anonymous is
        # still refused, which is the control; the rail row is not.
        ("GET", "/docs/user-manual"): _auth(
            "The staff user manual. Internal, so authenticated, but not "
            "role-restricted: every role it describes may read it."
        ),
        # The Compliance Review Memorandum: a CONFIDENTIAL DRAFT, restricted.
        #
        # `AUDIT_READ` is the nearest existing permission and is held by ADMIN
        # and OWNER only. It is deliberately NOT a new role and NOT a migration.
        # The honest limitation, recorded here because the next person to read
        # this will ask: Ramos cannot distinguish an external legal or
        # compliance reviewer from an internal administrator. Giving a reviewer
        # access means giving them an Admin account, which also carries
        # `user.manage`, `apikey.manage` and `portfolio.write` -- far more than
        # reading one PDF. Narrowing that needs a role this release may not add.
        ("GET", "/docs/compliance-memorandum"): _perm(
            P.AUDIT_READ,
            note="Confidential internal compliance review. Not the client-facing "
                 "Important Disclosures text, and not an approved document.",
        ),
        ("GET", "/docs/disclosures"): _auth(
            "The firm's own Important Disclosures text, the same string the "
            "advisor model sheet and the Excel workbook carry."
        ),
        ("GET", "/settings"): _perm(P.ANALYTICS_READ),
        # ------------------------------------------------------------ Phase 9 IA
        #
        # The four top-level destinations and the platform hub. Each carries the
        # permission its content requires and nothing wider: /platform draws only
        # the rows a caller may use, but the rows themselves are still refused
        # independently, which is why the hub itself needs no permission beyond
        # being signed in.
        ("GET", "/models"): _perm(P.PORTFOLIO_READ),
        # The stateless RCG risk questionnaire. Two routes and no third: there is
        # no `/risk-profile/{id}` because the questionnaire produces no object to
        # have an id. The POST carries the answers rather than the GET for a
        # reason that is about privacy rather than style -- a query string is
        # written to access logs, and answers in a log are the persistence this
        # feature exists not to have.
        ("GET", "/risk-profile"): _perm(P.RISK_PROFILE_USE),
        ("POST", "/risk-profile"): _perm(P.RISK_PROFILE_USE, csrf=True),
        ("GET", "/discovery"): _auth("Searches market data, which belongs to no tenant."),
        ("GET", "/platform"): _auth("A menu. Every destination on it is gated on its own."),
        ("GET", "/platform/overview"): _perm(
            P.PORTFOLIO_READ,
            note="The Phase 0-8 dashboard, moved. Counts tenant portfolios, so it "
                 "keeps the permission it had at /.",
        ),
        # Internal design document, and it describes the superseded 1-99 risk
        # workflow as current -- which an advisor must not read as the method
        # behind the 8-32 figure they are shown.
        ("GET", "/architecture"): _perm(P.ANALYTICS_READ),
        ("GET", "/uw-api-findings.md"): _perm(P.ANALYTICS_READ),
        ("GET", "/docs"): _auth("OpenAPI explorer. Off entirely unless enabled."),
        ("GET", "/docs/oauth2-redirect"): _auth(),
        ("GET", "/redoc"): _auth(),
        ("GET", "/openapi.json"): _auth("The full API map. Never anonymous."),
        # ------------------------------------------------------ reference data
        # Securities, prices and the risk-free curve are market data. They belong
        # to no tenant and reveal nothing about one, but they are still behind a
        # login: an unauthenticated ingest surface is a free way to spend the
        # vendor quota this deployment pays for.
        ("GET", "/data-spine"): _auth(),
        ("GET", "/securities/{ticker}"): _auth(),
        ("GET", "/api/securities"): _auth(),
        ("GET", "/api/securities/search"): _auth(),
        ("GET", "/api/securities/{ticker}/classification"): _auth(),
        ("GET", "/api/data-quality"): _auth(),
        ("GET", "/api/risk-free"): _auth(),
        ("POST", "/api/securities/onboard"): _perm(
            P.SECURITY_ONBOARD,
            csrf=True,
            note="Spends vendor quota and writes securities.",
        ),
        # -------------------------------------------------------- portfolios
        ("GET", "/portfolios"): _perm(P.PORTFOLIO_READ),
        ("GET", "/portfolios/new"): _perm(P.PORTFOLIO_WRITE),
        ("POST", "/portfolios/new"): _perm(P.PORTFOLIO_WRITE, csrf=True),
        ("GET", "/portfolios/{portfolio_id}"): _perm(P.PORTFOLIO_READ),
        ("POST", "/portfolios/{portfolio_id}"): _perm(P.PORTFOLIO_WRITE, csrf=True),
        ("POST", "/portfolios/{portfolio_id}/restore/{version_no}"): _perm(
            P.PORTFOLIO_WRITE, csrf=True
        ),
        # -------------------------------------------- models: the Phase 9 workspace
        #
        # Every entry below is the literal route template, braces and parameter name
        # intact, because that is what Starlette hands the middleware and the only
        # key that cannot drift from the routing table. A workspace route carries
        # exactly the permission its delegate already required: /models/{id}/risk is
        # ANALYTICS_READ because /risk is, and entering a model widens nothing.
        ("GET", "/models/new"): _perm(P.PORTFOLIO_WRITE),
        ("POST", "/models/new"): _perm(P.PORTFOLIO_WRITE, csrf=True),
        ("GET", "/models/{model_id}"): _perm(P.PORTFOLIO_READ),
        ("POST", "/models/{model_id}/refresh"): _perm(
            # PORTFOLIO_WRITE, not ANALYTICS_READ. It writes to the data spine —
            # price bars, corporate actions, fund composition — so it carries a
            # write permission even though every figure it affects is read-only.
            # A viewer may read whatever is stored; only somebody who may change
            # this book may cause the provider to be called on its behalf.
            P.PORTFOLIO_WRITE,
            csrf=True,
            note="On-demand vendor refresh for one model's securities. Bounded "
                 "price window, no re-classification, no snapshot invalidated.",
        ),
        ("POST", "/models/{model_id}/market-refresh"): _perm(
            # `WORKBOOK_EXPORT`, and this route grants NOTHING a caller
            # holding it could not already do. It calls `pipeline.refresh.run`
            # — the identical function `/models/{id}/export.xlsx` below calls
            # before building a workbook — and then declines to hand back a
            # file. So the capability is the export route's, minus the
            # download.
            #
            # The reasoning is the export's, one line down, and it turns on a
            # fact about the flow rather than a judgement about the route:
            # every write lands in shared market-reference data — `price_bar`,
            # `corporate_action`, fund composition, `security_volatility` —
            # and none of it in a `portfolio`, a `portfolio_version` or a
            # `position`. `test_advisor_role_models.py` asserts that by
            # counting rows across a real run rather than by asserting the
            # permission, which is what catches a future change that makes
            # this a write route wearing a read-sounding name.
            #
            # NOT `PORTFOLIO_WRITE`, which is what `/models/{id}/refresh`
            # above carries. That route stays exactly as it is: widening it
            # would have handed an advisor the power to rewrite holdings and
            # weights in order to let them press a button, which is the
            # bundling `WORKBOOK_EXPORT` was split out to break up.
            #
            # A POST, and bounded by the same ninety-second cooldown, advisory
            # lock and per-run security cap every other caller of
            # `refresh.run` meets.
            P.WORKBOOK_EXPORT,
            csrf=True,
            note="The advisor sheet's Refresh. Calls the one vendor-refresh "
                 "orchestration and returns to the sheet; downloads nothing. "
                 "Writes the data spine and one activity row; touches no "
                 "portfolio, version or position.",
        ),
        ("POST", "/models/{model_id}/export.xlsx"): _perm(
            # `WORKBOOK_EXPORT`, and the history of this one line is the whole
            # argument. It began as `REPORT_READ` with a note saying the route
            # "calls no vendor, writes only an activity row". That stopped being
            # true when the export started refreshing market data first, so it
            # moved to `PORTFOLIO_WRITE` on the rule that two routes with the
            # same effect on the database get the same permission.
            #
            # The rule was right; the conclusion was wrong, because the two
            # routes do *not* have the same effect. The Refresh button and this
            # one both write price bars, corporate actions, fund composition and
            # volatility — all of it shared market-reference data. Only
            # `PORTFOLIO_WRITE`'s own routes write a `portfolio`, a
            # `portfolio_version` or a `position`, and this flow provably never
            # does: it reads the current version number and touches nothing else
            # a workspace owns.
            #
            # So the permission was charging the caller for the server's
            # housekeeping. An advisor whose job is to read models and hand a
            # client a spreadsheet had to be granted the power to rewrite
            # holdings and weights to do it. `WORKBOOK_EXPORT` authorises the
            # download and nothing else; the refresh happens under it as a
            # server-side side effect, bounded by the cooldown, the per-run cap
            # and the advisory lock the refresh path already enforces.
            #
            # It stays a POST. A GET with these effects is triggerable by any
            # page anywhere through an `<img>` or a link prefetch, and the
            # middleware will not demand a CSRF token on a method it treats as
            # safe.
            P.WORKBOOK_EXPORT,
            csrf=True,
            note="Refreshes this model's securities, then builds the client "
                 "Excel workbook from what that refresh left. Writes the data "
                 "spine and one activity row; touches no portfolio, version or "
                 "position, and invalidates no stored snapshot.",
        ),
        ("POST", "/models/export-all.xlsx"): _perm(
            # Same permission and the same reasoning. The literal path cannot
            # shadow `/models/{model_id}/...`: every sibling POST carries a
            # suffix, so there is no pattern this could be mistaken for.
            P.WORKBOOK_EXPORT,
            csrf=True,
            note="Refreshes the deduplicated union of every active model's "
                 "securities once, then builds one workbook with a comparison "
                 "summary and one template sheet per model, every one of them "
                 "from that single refresh.",
        ),
        ("POST", "/models/{model_id}/archive"): _perm(
            P.PORTFOLIO_WRITE,
            csrf=True,
            note="Retire a model from the list. Writes one column; every "
                 "version, snapshot and report is kept and Restore undoes it.",
        ),
        ("POST", "/models/{model_id}/restore"): _perm(
            P.PORTFOLIO_WRITE,
            csrf=True,
            note="The inverse of archive. Same one column.",
        ),
        ("GET", "/models/{model_id}/delete"): _perm(
            P.PORTFOLIO_WRITE,
            note="The delete confirmation, which names what will be destroyed. "
                 "PORTFOLIO_WRITE rather than READ: the only control on it is "
                 "one a reader cannot use, and offering it would be a refusal "
                 "dressed as an option.",
        ),
        ("POST", "/models/{model_id}/delete"): _perm(
            P.PORTFOLIO_WRITE,
            csrf=True,
            note="Destroys the model, its versions, positions, analysis "
                 "snapshots, monitor evaluations, option positions, refresh runs "
                 "and activity. Reports and goal projections survive, detached. "
                 "Refuses a model that is not already archived.",
        ),
        ("POST", "/models/{model_id}/status"): _perm(
            P.PORTFOLIO_WRITE,
            csrf=True,
            note="Draft to active and back. Writes one column; no version, no "
                 "recomputation, no config_hash change.",
        ),
        # ------------------------------------------------------------------
        # THE PORTFOLIO MANAGER'S MODEL WORKSPACE
        # ------------------------------------------------------------------
        #
        # All fourteen sections carry ONE permission, `MODEL_WORKSPACE`, and
        # they did not before: eight were `ANALYTICS_READ`, Holdings and
        # Activity were `PORTFOLIO_READ`, Monitoring was `MONITORING_READ`,
        # Reports was `REPORT_READ`. Five permissions for one product surface,
        # three of which an advisor legitimately holds for other reasons --
        # so there was no way to close the workspace by narrowing a role
        # without also taking away the advisor's own model sheet, their fund
        # drill-down, their reports or their monitoring.
        #
        # SCENARIOS AND STRATEGIES ARE NOT IN THIS BLOCK, and that is the point
        # of naming them here. They were already closed to an advisor before
        # this change -- `SCENARIO_RUN` and `OPTIMIZER_RUN` are member-tier --
        # so moving them would have bought nothing and cost something: this
        # codebase deliberately bundles VIEWING a scenario with RUNNING one,
        # and re-permissioning the screen alone would have split that in two.
        # No role holds `MODEL_WORKSPACE` without the run permissions today, so
        # the split would have been invisible until the day somebody added one.
        #
        # `/models/{model_id}` itself stays `PORTFOLIO_READ` and is not part of
        # this block. It is the one route whose RENDERING varies by role: the
        # cockpit for a manager, the read-only model sheet for an advisor.
        ("GET", "/models/{model_id}/holdings"): _perm(
            P.MODEL_WORKSPACE,
            note="The builder. A viewer could never save from it -- every "
                 "write is PORTFOLIO_WRITE -- but could read the "
                 "model-construction screen by typing its URL.",
        ),
        # The fund drill-down, one level inside a model. NOT part of the
        # workspace block, deliberately: it is reached from the advisor's own
        # model sheet and is the one place an advisor is meant to see what a
        # fund holds. It keeps `PORTFOLIO_READ`, the same permission the model
        # sheet carries, and the ticker is still checked against the model, so
        # knowing one grants nothing.
        ("GET", "/models/{model_id}/funds/{ticker}"): _perm(
            P.PORTFOLIO_READ, note="What one fund a model holds contains."
        ),
        ("GET", "/models/{model_id}/stats"): _perm(P.MODEL_WORKSPACE),
        ("GET", "/models/{model_id}/analytics"): _perm(P.MODEL_WORKSPACE),
        ("GET", "/models/{model_id}/benchmarks"): _perm(P.MODEL_WORKSPACE),
        ("GET", "/models/{model_id}/risk"): _perm(P.MODEL_WORKSPACE),
        ("GET", "/models/{model_id}/options"): _perm(P.MODEL_WORKSPACE),
        ("GET", "/models/{model_id}/alignment"): _perm(P.MODEL_WORKSPACE),
        ("GET", "/models/{model_id}/scenarios"): _perm(P.SCENARIO_RUN),
        ("GET", "/models/{model_id}/projection"): _perm(P.MODEL_WORKSPACE),
        ("GET", "/models/{model_id}/strategies"): _perm(P.OPTIMIZER_RUN),
        ("GET", "/models/{model_id}/monitoring"): _perm(P.MODEL_WORKSPACE),
        ("GET", "/models/{model_id}/transition"): _perm(P.MODEL_WORKSPACE),
        ("GET", "/models/{model_id}/reports"): _perm(P.MODEL_WORKSPACE),
        ("GET", "/models/{model_id}/activity"): _perm(P.MODEL_WORKSPACE),
        ("GET", "/import"): _perm(P.PORTFOLIO_WRITE),
        ("POST", "/import"): _perm(P.PORTFOLIO_WRITE, csrf=True, note="Preview only."),
        ("POST", "/import/accept"): _perm(P.PORTFOLIO_WRITE, csrf=True),
        ("GET", "/api/portfolios"): _perm(P.PORTFOLIO_READ),
        ("POST", "/api/portfolios"): _perm(P.PORTFOLIO_WRITE, csrf=True),
        ("POST", "/api/portfolios/validate"): _perm(P.PORTFOLIO_READ, csrf=True),
        ("GET", "/api/portfolios/{portfolio_id}"): _perm(P.PORTFOLIO_READ),
        ("PUT", "/api/portfolios/{portfolio_id}"): _perm(P.PORTFOLIO_WRITE, csrf=True),
        ("DELETE", "/api/portfolios/{portfolio_id}"): _perm(
            P.PORTFOLIO_WRITE, csrf=True
        ),
        ("POST", "/api/portfolios/{portfolio_id}/archive"): _perm(
            P.PORTFOLIO_WRITE, csrf=True
        ),
        ("POST", "/api/portfolios/{portfolio_id}/duplicate"): _perm(
            P.PORTFOLIO_WRITE, csrf=True
        ),
        ("POST", "/api/portfolios/{portfolio_id}/versions/{version_no}/restore"): _perm(
            P.PORTFOLIO_WRITE, csrf=True
        ),
        ("GET", "/api/portfolios/{portfolio_id}/versions"): _perm(P.PORTFOLIO_READ),
        ("POST", "/api/holdings/import"): _perm(P.PORTFOLIO_READ, csrf=True),
        ("POST", "/api/holdings/normalize"): _perm(P.PORTFOLIO_READ, csrf=True),
        ("POST", "/api/holdings/equal-weight"): _perm(P.PORTFOLIO_READ, csrf=True),
        # --------------------------------------------------------- analytics
        ("GET", "/analytics"): _perm(P.ANALYTICS_READ),
        ("GET", "/api/portfolios/{portfolio_id}/analytics"): _perm(P.ANALYTICS_READ),
        ("GET", "/benchmarks"): _perm(P.ANALYTICS_READ),
        ("GET", "/api/benchmarks"): _perm(P.ANALYTICS_READ),
        ("GET", "/api/comparison"): _perm(P.ANALYTICS_READ),
        ("GET", "/risk"): _perm(P.ANALYTICS_READ),
        ("GET", "/api/portfolios/{portfolio_id}/risk"): _perm(P.ANALYTICS_READ),
        # The fund drill-down. `PORTFOLIO_READ` and scoped by the portfolio in
        # the path, not by the ticker -- `etf_holding` and
        # `security_fund_profile` are SHARED reference data with no tenant
        # column, so a `/securities/{ticker}/...` route would have had no
        # row-level backstop at all. An advisor reads the funds their models
        # hold, and nothing else, with no new permission.
        # The 8-32 model-alignment score. `ANALYTICS_READ`, matching `/risk`
        # whose payloads it is computed from -- a caller who may read the risk
        # state may read this reading of it. No new permission.
        ("GET", "/api/portfolios/{portfolio_id}/model-risk"): _perm(
            P.ANALYTICS_READ,
            note="Ramos Portfolio Risk Score on the 8-32 questionnaire axis.",
        ),
        ("GET", "/api/portfolios/{portfolio_id}/funds/{ticker}"): _perm(
            P.PORTFOLIO_READ,
            note="One fund a model holds: composition, exposures, fee.",
        ),
        ("GET", "/api/portfolios/{portfolio_id}/risk/what-if"): _perm(P.ANALYTICS_READ),
        ("GET", "/api/portfolios/{portfolio_id}/drift"): _perm(P.ANALYTICS_READ),
        # --------------------------------------------------------- alignment
        ("GET", "/alignment"): _perm(P.ANALYTICS_READ),
        ("POST", "/alignment"): _perm(
            P.INVESTOR_PROFILE_WRITE, csrf=True, note="Stores an investor's answers."
        ),
        ("GET", "/api/alignment"): _perm(P.ANALYTICS_READ),
        ("GET", "/api/questionnaire"): _auth("The question bank. Tenant-neutral."),
        ("GET", "/api/investor/tolerance"): _perm(P.ANALYTICS_READ),
        ("POST", "/api/investor/questionnaire"): _perm(
            P.INVESTOR_PROFILE_WRITE, csrf=True
        ),
        # --------------------------------------------------------- scenarios
        ("GET", "/scenarios"): _perm(P.SCENARIO_RUN),
        ("GET", "/api/scenarios"): _auth("The shipped catalogue. Tenant-neutral."),
        ("GET", "/api/portfolios/{portfolio_id}/scenarios/{scenario_key}"): _perm(
            P.SCENARIO_RUN
        ),
        ("POST", "/api/portfolios/{portfolio_id}/scenarios/custom"): _perm(
            P.SCENARIO_RUN, csrf=True
        ),
        ("GET", "/api/scenarios/{scenario_key}/compare"): _perm(P.SCENARIO_RUN),
        # ------------------------------------------------- deliverables (P7)
        ("GET", "/reports"): _perm(P.REPORT_READ),
        ("GET", "/reports/{report_id}"): _perm(P.REPORT_READ),
        ("GET", "/reports/{report_id}/print"): _perm(
            P.REPORT_READ,
            note=(
                "The print view is a document, not a share link. Knowing the id is "
                "not access; it is the same permission the screen behind it needs."
            ),
        ),
        ("POST", "/reports/generate"): _perm(P.REPORT_GENERATE, csrf=True),
        ("GET", "/api/reports"): _perm(P.REPORT_READ),
        ("GET", "/api/reports/{report_id}"): _perm(P.REPORT_READ),
        ("POST", "/api/reports"): _perm(P.REPORT_GENERATE, csrf=True),
        ("GET", "/api/snapshots"): _perm(P.ANALYTICS_READ),
        ("GET", "/api/snapshots/{snapshot_id}"): _perm(P.ANALYTICS_READ),
        ("GET", "/api/snapshots/{snapshot_id}/metrics"): _perm(P.ANALYTICS_READ),
        ("POST", "/api/portfolios/{portfolio_id}/snapshots"): _perm(
            P.SNAPSHOT_CREATE, csrf=True
        ),
        ("GET", "/monitoring"): _perm(P.MONITORING_READ),
        ("GET", "/api/monitoring"): _perm(P.MONITORING_READ),
        ("GET", "/api/alerts"): _perm(P.MONITORING_READ),
        ("POST", "/monitoring/rules"): _perm(P.MONITORING_WRITE, csrf=True),
        ("POST", "/monitoring/toggle"): _perm(P.MONITORING_WRITE, csrf=True),
        ("POST", "/monitoring/evaluate"): _perm(P.MONITORING_WRITE, csrf=True),
        ("POST", "/api/portfolios/{portfolio_id}/monitoring/evaluate"): _perm(
            P.MONITORING_WRITE, csrf=True
        ),
        ("GET", "/transition"): _perm(P.ANALYTICS_READ),
        ("GET", "/api/transition"): _perm(P.ANALYTICS_READ),
        ("POST", "/transition/save"): _perm(P.TRANSITION_WRITE, csrf=True),
        ("GET", "/projection"): _perm(P.ANALYTICS_READ),
        ("POST", "/api/projection"): _perm(P.ANALYTICS_READ, csrf=True),
        ("GET", "/activity"): _perm(P.PORTFOLIO_READ),
        ("GET", "/api/activity"): _perm(P.PORTFOLIO_READ),
        # ---------------------------------------------------------- optimizer
        ("GET", "/strategies"): _perm(P.OPTIMIZER_RUN),
        ("POST", "/strategies/adopt"): _perm(
            P.PORTFOLIO_WRITE,
            csrf=True,
            note="Turns a proposal into a new version. Explicit, never automatic.",
        ),
        ("GET", "/api/portfolios/{portfolio_id}/optimize"): _perm(P.OPTIMIZER_RUN),
        # ------------------------------------------------------------ options
        ("GET", "/options"): _perm(P.ANALYTICS_READ),
        ("GET", "/api/portfolios/{portfolio_id}/options"): _perm(P.ANALYTICS_READ),
        ("POST", "/options/add"): _perm(P.PORTFOLIO_WRITE, csrf=True),
        ("POST", "/options/remove"): _perm(P.PORTFOLIO_WRITE, csrf=True),
        ("POST", "/options/refresh"): _perm(
            P.SECURITY_ONBOARD, csrf=True, note="Spends vendor quota."
        ),
        # ----------------------------------------------------------- currency
        ("GET", "/api/fx"): _auth(),
        ("POST", "/settings/currency"): _perm(P.TENANT_MANAGE, csrf=True),
        ("POST", "/settings/fx"): _perm(P.TENANT_MANAGE, csrf=True),
        # -------------------------------------------------------- administration
        ("GET", "/admin/users"): _perm(P.USER_MANAGE),
        ("POST", "/admin/users"): _perm(P.USER_MANAGE, csrf=True),
        ("POST", "/admin/users/role"): _perm(P.USER_MANAGE, csrf=True),
        ("POST", "/admin/users/status"): _perm(P.USER_MANAGE, csrf=True),
        # Removal takes away a MEMBERSHIP, not an identity -- the handler
        # deletes one tenant_membership row and leaves app_user alone,
        # because app_user is the parent of three ON DELETE CASCADE keys
        # into activity_event, transition_plan and goal_plan. Same
        # permission as every other action on that screen: an admin who
        # could remove somebody they cannot suspend would have found a
        # cheaper way to do the same damage.
        # Destroying a second factor is as consequential as resetting a
        # password and carries the same permission, the same CSRF requirement
        # and the same `outranks` check in the handler.
        ("POST", "/admin/users/mfa/reset"): _perm(P.USER_MANAGE, csrf=True),
        ("POST", "/admin/users/remove"): _perm(P.USER_MANAGE, csrf=True),
        # The bulk form posts here twice -- once to render the
        # confirmation, once with confirm=yes to perform it. Both are
        # POSTs and both carry the token; the confirmation step changes
        # nothing, so the first post is safe to repeat.
        ("POST", "/admin/users/remove-selected"): _perm(
            P.USER_MANAGE, csrf=True
        ),
        # The closed system's only recovery path. Same permission as every other
        # account action, and `policy.can_reset_password` adds the guard that
        # matters: `outranks`, because a reset is a complete takeover and an
        # admin who could reset an owner's password would be an owner with no
        # role change anywhere in the audit trail.
        ("POST", "/admin/users/password"): _perm(P.USER_MANAGE, csrf=True),
        ("GET", "/admin/keys"): _perm(P.APIKEY_MANAGE),
        ("POST", "/admin/keys"): _perm(P.APIKEY_MANAGE, csrf=True),
        ("POST", "/admin/keys/revoke"): _perm(P.APIKEY_MANAGE, csrf=True),
        ("GET", "/admin/audit"): _perm(P.AUDIT_READ),
        # ------------------------------------------------- master enrichment
        # `TENANT_MANAGE` rather than `SECURITY_ONBOARD`, and the distinction is
        # the point of the whole bridge. `SECURITY_ONBOARD` is the permission for
        # spending vendor quota, which an advisor legitimately does every time
        # they download a workbook. These three are operational plumbing for the
        # one person who has a Bloomberg terminal: they write a file to the
        # server's disk, and they decide which securities the firm pays a
        # terminal session to enrich. An advisor must be able to *consume*
        # enrichment without being able to run this workflow, so the read screen
        # is gated as tightly as the two writes.
        ("GET", "/admin/enrichment"): _perm(
            P.TENANT_MANAGE, note="Operational: names every active model's holdings."
        ),
        ("POST", "/admin/enrichment/sync"): _perm(
            P.TENANT_MANAGE,
            csrf=True,
            note="Writes the master workbook to the server's disk.",
        ),
        ("POST", "/admin/enrichment/import"): _perm(
            P.TENANT_MANAGE,
            csrf=True,
            note="Reads a saved workbook and writes the enrichment store.",
        ),
        # A', the manual transport. Owner-only, like everything else that
        # touches the master -- an Advisor and a Portfolio Manager can download
        # the *advisor* workbook with WORKBOOK_EXPORT, but the Bloomberg master
        # is not theirs to move. Migration and emergency use; the workstation
        # agent replaces both in normal operation.
        ("GET", "/admin/enrichment/master"): _perm(
            P.TENANT_MANAGE,
            note="Downloads the master workbook for a Bloomberg refresh.",
        ),
        # ---- The workstation agent (Option C).
        #
        # One permission, and NOT on /api/v1 -- the public API is read-only by
        # construction and the agent writes a snapshot. `csrf=False` on the POST
        # because an API key is not a cookie: CSRF defends a browser session
        # that a cross-site page can ride, and a key is presented deliberately
        # by a program that has it.
        # `api_key=True` on all three, and it is load-bearing twice over.
        #
        # The middleware branches on it: with it False, a presented Bearer key
        # is NOT resolved (`presented_key and not rule.api_key` -> no decision),
        # so the agent could never have authenticated at all. And with it False
        # a caller sending no key falls through to `resolve_session`, so an
        # OWNER's browser cookie satisfies the POST -- which is `csrf=False`, and
        # whose compensating Origin check only runs for PUBLIC routes. That is a
        # write reachable from a cross-site page with no CSRF token and no
        # origin check, which is precisely what `csrf=False` must never mean
        # anywhere but `/login`.
        #
        # With it True the three routes are key-only, and `csrf=False` is then
        # true for the reason claimed: a key is presented deliberately by a
        # program that holds it, not replayed by a browser that was tricked.
        ("GET", "/api/agent/universe/head"): RouteAccess(
            Access.PERMISSION, P.ENRICHMENT_SYNC, api_key=True,
            note="The agent's poll: has the security universe changed?",
        ),
        ("GET", "/api/agent/universe"): RouteAccess(
            Access.PERMISSION, P.ENRICHMENT_SYNC, api_key=True,
            note="The securities, fields and rolling windows the agent builds from.",
        ),
        ("POST", "/api/agent/enrichment"): RouteAccess(
            Access.PERMISSION, P.ENRICHMENT_SYNC, api_key=True, csrf=False,
            note="Resolved Bloomberg values. Same activation core as the browser upload.",
        ),
        ("POST", "/admin/enrichment/master"): _perm(
            P.TENANT_MANAGE,
            csrf=True,
            note="Accepts a refreshed workbook and imports it. Same core as the agent.",
        ),
        ("POST", "/account/password"): RouteAccess(
            Access.AUTHENTICATED,
            csrf=True,
            note="Changing your own password needs no role, only your old one.",
        ),
        # ------------------------------------------------------- public API v1
        # Separate surface, separate credential, separate contract (§34-§40).
        ("GET", "/api/v1"): RouteAccess(
            Access.PUBLIC, api_key=True, note="Contract discovery: names the version."
        ),
        ("GET", "/api/v1/portfolios"): RouteAccess(
            Access.PERMISSION, P.PORTFOLIO_READ, api_key=True
        ),
        ("GET", "/api/v1/portfolios/{portfolio_id}"): RouteAccess(
            Access.PERMISSION, P.PORTFOLIO_READ, api_key=True
        ),
        ("GET", "/api/v1/portfolios/{portfolio_id}/analytics"): RouteAccess(
            Access.PERMISSION, P.ANALYTICS_READ, api_key=True
        ),
        ("GET", "/api/v1/portfolios/{portfolio_id}/risk"): RouteAccess(
            Access.PERMISSION, P.ANALYTICS_READ, api_key=True
        ),
        ("GET", "/api/v1/portfolios/{portfolio_id}/alignment"): RouteAccess(
            Access.PERMISSION, P.ANALYTICS_READ, api_key=True
        ),
        ("GET", "/api/v1/portfolios/{portfolio_id}/options"): RouteAccess(
            Access.PERMISSION, P.ANALYTICS_READ, api_key=True
        ),
        ("GET", "/api/v1/portfolios/{portfolio_id}/scenarios/{scenario_key}"): (
            RouteAccess(Access.PERMISSION, P.SCENARIO_RUN, api_key=True)
        ),
        ("GET", "/api/v1/reports"): RouteAccess(
            Access.PERMISSION, P.REPORT_READ, api_key=True
        ),
        ("GET", "/api/v1/reports/{report_id}"): RouteAccess(
            Access.PERMISSION, P.REPORT_READ, api_key=True
        ),
        ("GET", "/api/v1/scenarios"): RouteAccess(
            Access.AUTHENTICATED, api_key=True, note="The shipped catalogue."
        ),
    }
)

#: Prefixes served outside the routing table. `/static` is a Starlette mount, so
#: no `(method, path)` key ever matches it and the middleware has to recognise it
#: by prefix instead.
PUBLIC_PREFIXES: tuple[str, ...] = ("/static/",)


def access_for(method: str, path_template: str) -> RouteAccess | None:
    """The rule for one route, or `None` — which every caller must read as deny."""
    return ACCESS.get((method.upper(), path_template))


def is_public_asset(path: str) -> bool:
    return any(path.startswith(prefix) for prefix in PUBLIC_PREFIXES)


def inventory() -> list[dict[str, object]]:
    """The whole table, flattened. Used by the settings screen and by the tests."""
    rows: list[dict[str, object]] = []
    for (method, path), rule in sorted(ACCESS.items(), key=lambda kv: (kv[0][1], kv[0][0])):
        rows.append(
            {
                "method": method,
                "path": path,
                "access": rule.access.value,
                "permission": rule.permission.value if rule.permission else None,
                "csrf": rule.csrf,
                "api_key": rule.api_key,
                "note": rule.note,
            }
        )
    return rows
