"""The firm's two job titles, pinned to Ramos roles.

The firm describes its people as **Portfolio Manager** and **Advisor**. Ramos
has four roles and knows nothing about either word. The mapping is:

    Portfolio Manager -> MEMBER
    Advisor           -> VIEWER

It needs no new code, which is the whole point of `WORKBOOK_EXPORT` having been
split out of `PORTFOLIO_WRITE` in the hardening pass: an advisor can send a
client a spreadsheet without also being able to rewrite holdings and weights.

What this module protects is that the mapping stays true. A permission moved
between `_VIEWER` and `_MEMBER` for some unrelated reason is a one-line edit
that silently changes what an advisor may do to a client's portfolio, and
nothing else in the suite would notice: the existing role tests assert the
policy mechanism, not the firm's own expectations of it.

These are assertions about the permission tables, so they need no database and
no HTTP. `test_advisor_export.py` covers the other half — that a real export
performed by a viewer writes no portfolio, version, position, client or report
row — and it does that by counting rows rather than by trusting this mapping.

Pure, ~1 ms.
"""

from __future__ import annotations

import pytest

from ramos.platform.types import ROLE_PERMISSIONS, Permission as P, Role

#: The firm's words on the left, so a reader comparing this file against the
#: brief does not have to translate.
PORTFOLIO_MANAGER = Role.MEMBER
ADVISOR = Role.VIEWER


def held(role: Role) -> frozenset:
    return ROLE_PERMISSIONS[role]


# --------------------------------------------------------------- the advisor


def test_an_advisor_can_read_the_things_the_brief_lists() -> None:
    """"Can view permitted model information" -- every read the screens need.

    `ANALYTICS_READ` was in this list and is deliberately no longer. The brief
    says an advisor may VIEW PERMITTED MODEL INFORMATION, and the screen that
    now does that is the advisor's own model sheet at `/models/{id}`, gated on
    `PORTFOLIO_READ`. `ANALYTICS_READ` gates something else entirely: the
    portfolio manager's Risk, Analytics, Benchmarks, Alignment, Projections,
    Transition and Options screens, at their workspace paths, at their
    pre-Phase-9 paths, and as JSON. An advisor holding it meant their
    simplified product was a matter of which links were drawn.
    """
    for permission in (
        P.PORTFOLIO_READ,
        P.MONITORING_READ,
    ):
        assert permission in held(ADVISOR), f"an advisor cannot {permission.value}"


def test_an_advisor_cannot_reach_reports_until_the_format_is_approved() -> None:
    """**TEMPORARY, and the reason is a product decision rather than a role one.**

    Reports is unfinished and is not the compliance-approved client
    deliverable. An advisor is the role that sits in front of a client, so
    until that format is settled they must not be able to open, list, print or
    fetch one. `REPORT_READ` therefore moved to `_MEMBER`, which leaves a
    manager, an admin and an owner exactly as they were -- asserted below,
    because the roles nest and a permission removed from the advisor vanishes
    from every role above unless it is re-granted one tier up.

    Reverse this, and update the brief-capability test above, when compliance
    approves the report format. Nothing about the report engine, its
    snapshots or its calculations was touched.
    """
    assert P.REPORT_READ not in held(ADVISOR)
    for role in (Role.MEMBER, Role.ADMIN, Role.OWNER):
        assert P.REPORT_READ in held(role), f"{role.value} lost report.read"


def test_an_advisor_cannot_reach_the_portfolio_manager_s_analytics() -> None:
    """The other half of the sentence above, asserted rather than implied.

    Two permissions, because the workspace was riding on five and no single
    one could be narrowed without taking something the advisor needs --
    `PORTFOLIO_READ` is the advisor's own model sheet and fund drill-down,
    `REPORT_READ` and `MONITORING_READ` are reads the brief grants them.
    """
    for permission in (P.ANALYTICS_READ, P.MODEL_WORKSPACE):
        assert permission not in held(ADVISOR), (
            f"an advisor can {permission.value}"
        )


def test_an_advisor_can_download_the_workbook() -> None:
    """The capability this role split exists for.

    Both Excel download routes required `PORTFOLIO_WRITE` until the hardening
    pass, so the only way to let somebody download was to let them rewrite
    weights. `WORKBOOK_EXPORT` is what separated the two.
    """
    assert P.WORKBOOK_EXPORT in held(ADVISOR)


def test_an_advisor_cannot_modify_holdings_or_weights() -> None:
    """"Cannot modify model holdings or weights" -- the constraint that matters.

    Stated as a list rather than as `PORTFOLIO_WRITE` alone, because a portfolio
    can be changed through more than one permission and an advisor must hold
    none of them.
    """
    for permission in (
        P.PORTFOLIO_WRITE,
        P.SNAPSHOT_CREATE,
        P.REPORT_GENERATE,
        P.TRANSITION_WRITE,
        P.MONITORING_WRITE,
        P.INVESTOR_PROFILE_WRITE,
        P.SECURITY_ONBOARD,
    ):
        assert permission not in held(ADVISOR), (
            f"an advisor holds {permission.value}, which can change a workspace"
        )


def test_an_advisor_cannot_reach_administration() -> None:
    for permission in (P.USER_MANAGE, P.APIKEY_MANAGE, P.AUDIT_READ, P.TENANT_MANAGE):
        assert permission not in held(ADVISOR)


# ------------------------------------------------------- the portfolio manager


def test_a_portfolio_manager_can_edit_and_analyse() -> None:
    for permission in (
        P.PORTFOLIO_READ,
        P.PORTFOLIO_WRITE,
        P.ANALYTICS_READ,
        P.SCENARIO_RUN,
        P.OPTIMIZER_RUN,
        P.SNAPSHOT_CREATE,
        P.REPORT_GENERATE,
    ):
        assert permission in held(PORTFOLIO_MANAGER)


def test_a_portfolio_manager_can_also_download_the_workbook() -> None:
    """Explicit, not inherited by luck. The brief lists it for both roles."""
    assert P.WORKBOOK_EXPORT in held(PORTFOLIO_MANAGER)


def test_a_portfolio_manager_is_not_an_administrator() -> None:
    """Doing the work and managing the people are different jobs."""
    for permission in (P.USER_MANAGE, P.APIKEY_MANAGE, P.TENANT_MANAGE):
        assert permission not in held(PORTFOLIO_MANAGER)


# ------------------------------------------------------------ the relationship


def test_an_advisor_holds_strictly_less_than_a_portfolio_manager() -> None:
    """A proper subset, both directions asserted.

    `_MEMBER` is built as `_VIEWER | {...}`, so containment holds by
    construction today. It is asserted anyway because that construction is one
    edit away from changing, and the day it does, the question "can an advisor
    do something a portfolio manager cannot" needs a test rather than a reading.
    """
    assert held(ADVISOR) < held(PORTFOLIO_MANAGER)


def test_the_only_write_an_advisor_shares_is_the_workbook_export() -> None:
    """The boundary, expressed as the set difference.

    If a future permission lands in `_VIEWER`, this fails and names it -- which
    is the point. Read permissions are enumerated here so that adding one is a
    deliberate edit to this list rather than a silent widening.
    """
    # CLIENT_READ was here until the Clients feature was removed. It gated
    # exactly one route, GET /clients, and nothing else consulted it -- so it
    # left with the route rather than being re-pointed at something.
    #
    # `ANALYTICS_READ` was in this set. It left when the advisor product became
    # a real authorization boundary rather than a rendering choice: it gates
    # the portfolio manager's analytical screens, and an advisor is not a
    # portfolio manager. `MODEL_WORKSPACE` never was here and must not arrive.
    # `REPORT_READ` left this set in the compliance-hardening pass and is
    # asserted absent by `test_an_advisor_cannot_reach_reports_until_the_format_is_approved`.
    # It is a temporary product restriction, not a change to the role model:
    # put it back here when compliance approves the report format.
    reads = {
        P.PORTFOLIO_READ,
        P.MONITORING_READ,
    }
    # `RISK_PROFILE_USE` arrived in RC16 Part 2.6 and is a deliberate edit to
    # this list, which is what the docstring above asks for. It is NOT a write
    # and does not make the test's own title false: the stateless RCG risk
    # questionnaire at `/risk-profile` persists nothing anywhere -- no client, no
    # answers, no score -- so an advisor holding it gains no authority over
    # stored data. Its only read is of portfolios, which `PORTFOLIO_READ`
    # already allowed. See `test_risk_profile_boundary.py`, which counts rows
    # either side of a completed questionnaire.
    assert held(ADVISOR) == reads | {P.WORKBOOK_EXPORT, P.RISK_PROFILE_USE}


def test_the_questionnaire_permission_grants_no_write() -> None:
    """Named separately so the claim in the comment above is checked, not asserted.

    An advisor holds the questionnaire and still holds nothing that writes a
    portfolio, a version, a position or an investor profile.
    """
    advisor = held(ADVISOR)
    assert P.RISK_PROFILE_USE in advisor
    for write in (
        P.PORTFOLIO_WRITE,
        P.INVESTOR_PROFILE_WRITE,
        P.SNAPSHOT_CREATE,
        P.REPORT_GENERATE,
        P.MONITORING_WRITE,
        P.TRANSITION_WRITE,
    ):
        assert write not in advisor, f"an advisor gained {write.name}"


# ------------------------------------------------ the two limits, pinned as such


def test_authorization_has_no_per_model_granularity() -> None:
    """"Permitted models" means every model in the workspace.

    `policy.decide` takes a permission and a TENANT, never a portfolio id, and
    row-level security is keyed on the tenant. So there is no way to give an
    advisor one client's models and not another's.

    Pinned as a test rather than left in prose because it is the single most
    likely misreading of the role mapping, and because the day somebody adds a
    `portfolio_id` parameter to `decide` this test should fail and be rewritten
    -- that would be the feature arriving, not a regression.
    """
    import inspect

    from ramos.platform import policy

    parameters = set(inspect.signature(policy.decide).parameters)
    assert "portfolio_id" not in parameters
    assert "tenant_id" in parameters


def test_an_advisor_cannot_open_scenarios_or_strategies() -> None:
    """Pre-existing, deliberate, and UNCHANGED by the advisor pass.

    This codebase bundles *viewing* a scenario with *running* one, so these
    two screens sit behind member-tier permissions. An advisor at VIEWER
    cannot open either.

    Their twelve neighbours moved to `MODEL_WORKSPACE` and these two did not,
    which was a decision rather than an oversight: they were ALREADY closed to
    an advisor, so moving them would have changed nothing about who can reach
    them while splitting "may open the screen" from "may run one". No role
    holds `MODEL_WORKSPACE` without the run permissions today, so that split
    would have been invisible until somebody added one.
    """
    from ramos.platform.routes import ACCESS

    for path, permission in (
        ("/models/{model_id}/scenarios", P.SCENARIO_RUN),
        ("/models/{model_id}/strategies", P.OPTIMIZER_RUN),
    ):
        rule = ACCESS[("GET", path)]
        assert rule.permission is permission
        assert permission not in held(ADVISOR)
    # And a portfolio manager still holds both, so narrowing the advisor did
    # not drain them from the roles above through the `_VIEWER | {...}` nesting.
    for permission in (P.SCENARIO_RUN, P.OPTIMIZER_RUN):
        assert permission in held(PORTFOLIO_MANAGER)


# ------------------------------------------- the workstation agent's authority


def test_neither_job_title_can_use_the_agent_scope() -> None:
    """Requirement 17 of the agent brief.

    `ENRICHMENT_SYNC` is OWNER-only. A Portfolio Manager or an Advisor holding
    an API key cannot mint one that syncs Bloomberg enrichment, because a key's
    authority is its scopes INTERSECTED with its owner's role -- so the scope is
    inert in their hands even if it is named on the key.
    """
    for role in (PORTFOLIO_MANAGER, ADVISOR):
        assert P.ENRICHMENT_SYNC not in held(role)


def test_only_an_owner_carries_the_agent_permission() -> None:
    carriers = [r for r in Role if P.ENRICHMENT_SYNC in held(r)]
    assert carriers == [Role.OWNER], (
        "the agent permission must be owner-only; it authorises writing the "
        f"enrichment snapshot every advisor export then quotes. Found: {carriers}"
    )


def test_an_agent_key_can_reach_nothing_but_enrichment() -> None:
    """Requirement 18, and the reason the scope grants one permission.

    Notably it does NOT carry PORTFOLIO_READ, which every other scope does --
    because every other scope answers questions about a portfolio and this one
    does not. The agent is handed tickers and returns Bloomberg values; which
    models those tickers came from is none of its business, and a key that could
    enumerate them would be worth more than the job needs.
    """
    from ramos.platform.types import SCOPE_PERMISSIONS, Scope

    granted = SCOPE_PERMISSIONS[Scope.ENRICHMENT_SYNC]
    assert granted == frozenset({P.ENRICHMENT_SYNC})
    for forbidden in (
        P.PORTFOLIO_READ, P.PORTFOLIO_WRITE, P.INVESTOR_PROFILE_WRITE,
        P.ANALYTICS_READ,
        P.REPORT_READ, P.WORKBOOK_EXPORT, P.USER_MANAGE, P.APIKEY_MANAGE,
    ):
        assert forbidden not in granted, f"the agent scope grants {forbidden.value}"


def test_the_agent_routes_require_that_permission_and_nothing_weaker() -> None:
    from ramos.platform.routes import ACCESS

    agent_routes = [k for k in ACCESS if k[1].startswith("/api/agent/")]
    assert len(agent_routes) == 3, f"expected three agent routes, found {agent_routes}"
    for key in agent_routes:
        assert ACCESS[key].permission is P.ENRICHMENT_SYNC


def test_the_agent_api_is_not_on_the_read_only_public_router() -> None:
    """`/api/v1` is read-only by construction -- every route goes through
    `pipeline.readonly`. The agent writes a snapshot, so putting it there would
    either break that invariant or hide a write behind a read-only facade."""
    from ramos.platform.routes import ACCESS

    assert not any(k[1].startswith("/api/v1/agent") for k in ACCESS)
    assert any(k[1].startswith("/api/agent/") for k in ACCESS)
