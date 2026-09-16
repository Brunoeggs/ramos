"""Regressions for the defects the Phase 8 review gates found.

One test per finding, each written so it fails against the code as it was rather
than merely exercising the code as it is. Grouped by the gate that found them.

The two that matter most are the privilege inversion — an admin could strip an
owner's role, because the guard checked the rank being *granted* and never the
rank being *taken away* — and `adopt()`, which raised `AttributeError` on every
call and so had never once worked.
"""

from __future__ import annotations

import math
from datetime import date, timedelta

from pathlib import Path

import pytest

from ramos.fx.types import FxSeries
from ramos.optimize import solver as S
from ramos.optimize.engine import optimize
from ramos.optimize.types import (
    Constraints,
    ExpectedReturns,
    Objective,
    OptimizationStatus,
    ReturnSource,
)
from ramos.platform.policy import (
    DenialCode,
    can_change_membership,
    can_change_status,
    outranks,
)
from ramos.platform.routes import ACCESS, Access
from ramos.platform.types import Role, Tenant, User, principal_for_session
from ramos.risk.matrix import RiskMatrix


def principal(role: Role, *, user_id: str = "actor"):
    return principal_for_session(
        User(id=user_id, email=f"{role.value}@x.test"),
        Tenant(id="t1", slug="t", name="T"),
        role,
    )


def matrix(cells, tickers=None, *, annualized=True):
    tickers = tickers or tuple(f"S{i}" for i in range(len(cells)))
    return RiskMatrix(
        tickers=tuple(tickers),
        cells=tuple(tuple(float(v) for v in row) for row in cells),
        basis="covariance",
        annualized=annualized,
        periods_per_year=252,
        observations=2000,
    )


def state(cells, weights, *, tickers=None, observations=2000):
    from ramos.risk.types import RiskState

    tickers = tuple(tickers or [f"S{i}" for i in range(len(cells))])
    days = tuple(date(2020, 1, 1) + timedelta(days=i) for i in range(observations))
    return RiskState(
        tickers=tickers,
        days=days,
        columns={t: (0.0,) * observations for t in tickers},
        weights=tuple(weights),
        cash_weight=1.0 - math.fsum(weights),
        covariance=matrix(cells, tickers, annualized=False),
        correlation=None,
    )


# ================================================ security gate: rank inversion


def test_an_admin_cannot_demote_an_owner():
    """CRITICAL. Escalation by subtraction.

    `can_grant_role` refused *granting* a role above the actor's, which stopped an
    admin minting an owner. Nothing stopped them setting an existing owner to
    viewer — and repeated against every owner but one, that leaves the admin the
    effective top of a workspace they do not own.
    """
    admin = principal(Role.ADMIN)
    verdict = can_change_membership(
        admin, "the-owner", Role.VIEWER, current_role=Role.OWNER, owners_remaining=3
    )
    assert not verdict.allowed
    assert verdict.code is DenialCode.ROLE_ESCALATION


def test_an_admin_may_still_manage_a_peer_and_below():
    """The fix must not forbid ordinary administration."""
    admin = principal(Role.ADMIN)
    for current in (Role.VIEWER, Role.MEMBER, Role.ADMIN):
        verdict = can_change_membership(
            admin, "someone", Role.MEMBER, current_role=current, owners_remaining=3
        )
        assert verdict.allowed, f"an admin could not act on a {current.value}"


def test_an_owner_may_act_on_another_owner():
    owner = principal(Role.OWNER)
    assert can_change_membership(
        owner, "peer", Role.ADMIN, current_role=Role.OWNER, owners_remaining=2
    ).allowed


def test_an_admin_cannot_suspend_an_owner():
    """HIGH. Suspension revokes every session the target holds, so it is at least
    as powerful as a demotion and was guarded by less."""
    verdict = can_change_status(
        principal(Role.ADMIN),
        "the-owner",
        current_role=Role.OWNER,
        suspending=True,
        owners_remaining=3,
    )
    assert not verdict.allowed
    assert verdict.code is DenialCode.ROLE_ESCALATION


def test_a_member_cannot_suspend_anybody():
    verdict = can_change_status(
        principal(Role.MEMBER),
        "somebody",
        current_role=Role.VIEWER,
        suspending=True,
        owners_remaining=3,
    )
    assert not verdict.allowed
    assert verdict.code is DenialCode.MISSING_PERMISSION


def test_nobody_suspends_themselves():
    verdict = can_change_status(
        principal(Role.OWNER, user_id="me"),
        "me",
        current_role=Role.OWNER,
        suspending=True,
        owners_remaining=3,
    )
    assert not verdict.allowed
    assert verdict.code is DenialCode.SELF_DEMOTION


def test_the_last_active_owner_cannot_be_suspended():
    verdict = can_change_status(
        principal(Role.OWNER),
        "the-other-owner",
        current_role=Role.OWNER,
        suspending=True,
        owners_remaining=0,
    )
    assert not verdict.allowed
    assert verdict.code is DenialCode.LAST_OWNER


@pytest.mark.parametrize(
    "actor,target,allowed",
    [
        (Role.ADMIN, Role.OWNER, False),
        (Role.MEMBER, Role.ADMIN, False),
        (Role.VIEWER, Role.MEMBER, False),
        (Role.ADMIN, Role.ADMIN, True),
        (Role.OWNER, Role.OWNER, True),
        (Role.ADMIN, Role.MEMBER, True),
    ],
)
def test_reaching_upward_is_refused_and_sideways_is_not(actor, target, allowed):
    assert outranks(principal(actor), target).allowed is allowed


# ============================================ security gate: the CSRF exemption


#: The only routes permitted to change state without a CSRF token, and why.
#:
#: An allowlist rather than "any route with a note". The first version of the test
#: accepted any non-empty `note`, and a route whose note merely described its side
#: effects — `/api/securities/onboard` — slipped through with no token at all.
#: The application source, for the tests that read a handler rather than
#: trusting a sentence about it.
SRC = Path(__file__).resolve().parents[1] / "src" / "ramos"

CSRF_EXEMPT: dict[tuple[str, str], str] = {
    ("POST", "/login"): "there is no session yet for a token to be bound to",
    ("POST", "/login/mfa"): (
        "the same reason as /login -- no session exists, so the middleware's "
        "session-bound check has nothing to validate against and would refuse "
        "every legitimate submission. THIS ROUTE IS NOT UNPROTECTED: the "
        "handler runs the identical HMAC construction over the CHALLENGE token "
        "instead (`_challenge_csrf` in api/auth.py), which a cross-site caller "
        "cannot mint without already holding the challenge cookie. Asserted by "
        "`test_the_mfa_route_enforces_its_own_csrf` below."
    ),
    ("POST", "/api/agent/enrichment"): (
        "key-only: `api_key=True`, so no browser cookie can reach it. CSRF is a "
        "defence against a credential the browser attaches by itself; a Bearer "
        "key is attached deliberately by a program that holds it."
    ),
}


def test_a_csrf_exempt_write_is_unreachable_by_a_browser_session():
    """The condition that makes each exemption safe, asserted rather than trusted.

    An entry on the allowlist above is a sentence somebody wrote. This is the
    mechanism behind it, and it is here because the agent routes shipped for one
    cycle **without** `api_key=True` -- which the middleware reads as "a
    presented Bearer key is not resolved for this route", so the caller fell
    through to `resolve_session` and an OWNER's ordinary browser cookie
    satisfied a `csrf=False` write. That is a state-changing route reachable
    from a cross-site page with no token and no origin check, which is exactly
    what `csrf=False` must never mean anywhere but `/login`.

    `/login` is the one entry that cannot satisfy this: it is PUBLIC, it is
    where a session is created rather than presented, and the middleware applies
    an Origin check to PUBLIC routes for that reason.
    """
    for route, why in CSRF_EXEMPT.items():
        # The two PUBLIC authentication posts cannot satisfy the api_key rule and
        # do not need to: no session cookie can authorise them, because neither
        # requires a session at all. `/login` creates one; `/login/mfa` is the
        # step before one exists. The middleware applies its Origin check to
        # PUBLIC routes, and `/login/mfa` additionally runs its own CSRF check
        # against the challenge token -- asserted by the test below.
        if route in {("POST", "/login"), ("POST", "/login/mfa")}:
            assert ACCESS[route].access is Access.PUBLIC
            continue
        rule = ACCESS[route]
        assert rule.api_key, (
            f"{route[0]} {route[1]} skips CSRF on the grounds that {why!r}, but "
            "it does not carry api_key=True -- so a session cookie reaches it"
        )
        assert rule.access is not Access.PUBLIC, f"{route} is both public and CSRF-free"


def test_the_mfa_route_enforces_its_own_csrf():
    """The mechanism behind the /login/mfa exemption, read from the handler.

    `csrf=False` in the inventory means "the middleware does not check this
    one". For every other exemption the safety comes from the route being
    unreachable by a browser cookie; here it comes from the handler doing the
    check itself, so that claim is worth more than a sentence in a dict.
    """
    source = (SRC / "api" / "auth.py").read_text(encoding="utf-8")
    body = source[source.index("async def mfa_submit(") :]
    body = body[: body.index("\n@router")] if "\n@router" in body else body

    assert "_challenge_csrf_valid(" in body, (
        "POST /login/mfa is CSRF-exempt in the inventory and no longer performs "
        "its own check -- it is now genuinely unprotected"
    )
    # And the refusal happens before anything is verified or written.
    check_at = body.index("_challenge_csrf_valid(")
    for later in ("complete_mfa(", "complete_enrolment(", "complete_with_recovery("):
        assert body.index(later) > check_at, (
            f"{later} runs before the CSRF check in mfa_submit"
        )


def test_only_the_allowlisted_routes_skip_csrf():
    unprotected = {
        (method, path)
        for (method, path), rule in ACCESS.items()
        if method in {"POST", "PUT", "PATCH", "DELETE"} and not rule.csrf
    }
    unexpected = sorted(f"{m} {p}" for (m, p) in unprotected - set(CSRF_EXEMPT))
    assert not unexpected, (
        "these state-changing routes have no CSRF token and are not on the "
        f"allowlist: {unexpected}"
    )
    stale = sorted(f"{m} {p}" for (m, p) in set(CSRF_EXEMPT) - unprotected)
    assert not stale, f"these allowlist entries are no longer exempt: {stale}"


def test_the_onboard_route_is_csrf_protected():
    """It spends the deployment's vendor quota and writes to the security master."""
    rule = ACCESS[("POST", "/api/securities/onboard")]
    assert rule.csrf is True


# ================================================ python gate: the optimizer


def test_the_descent_step_cannot_grow_without_bound():
    """CRITICAL. `step *= 1.6` with no ceiling reaches infinity in ~1500 successes,
    and `inf * 0.5` is still `inf` — so backtracking could never probe a smaller
    step, and the method concluded "no downhill step exists" at a point it had
    never examined."""
    assert S.MAX_STEP < float("inf")
    assert S.MAX_STEP >= 1.0


def test_a_locked_short_position_still_refuses_risk_parity():
    """HIGH. The guard read the `long_only` flag; a locked holding takes the weight
    it already has whatever that flag says, so a pinned hedge walked past it."""
    book = state(
        [[0.04, 0.01, 0.0], [0.01, 0.09, 0.02], [0.0, 0.02, 0.16]],
        [0.8, 0.4, -0.2],
        tickers=["A", "B", "HEDGE"],
    )
    proposal = optimize(
        book,
        Objective.RISK_PARITY,
        constraints=Constraints(long_only=True, locked=("HEDGE",)),
    )
    assert proposal.status is OptimizationStatus.UNSUPPORTED_PORTFOLIO
    assert not proposal.allocations
    assert "short" in proposal.message


def test_a_minimum_weight_with_shorts_is_refused_rather_than_dropped():
    """HIGH. It used to be silently ignored while `constraints_active` went on
    reporting it as applied — a stamp asserting a constraint nothing enforced."""
    book = state([[0.04, 0.01], [0.01, 0.09]], [0.6, 0.4], tickers=["A", "B"])
    proposal = optimize(
        book,
        Objective.MIN_VARIANCE,
        constraints=Constraints(long_only=False, min_weight=0.05),
    )
    assert proposal.status is OptimizationStatus.UNSUPPORTED_PORTFOLIO
    assert "minimum weight" in proposal.message.lower()


def test_a_stamped_constraint_was_actually_applied():
    """The general form of the same defect: every constraint `active` names must
    be visible in the answer."""
    book = state(
        [[0.01, 0.0, 0.0], [0.0, 0.09, 0.0], [0.0, 0.0, 0.25]],
        [0.4, 0.3, 0.3],
        tickers=["A", "B", "C"],
    )
    rules = Constraints(long_only=True, min_weight=0.10, max_weight=0.50)
    proposal = optimize(book, Objective.MIN_VARIANCE, constraints=rules)
    assert proposal.is_ok
    assert "at least 10.0% in each holding" in rules.active
    for allocation in proposal.allocations:
        assert allocation.proposed_weight >= 0.10 - 1e-9, allocation
        assert allocation.proposed_weight <= 0.50 + 1e-9, allocation


def test_a_locked_holding_is_held_fixed_through_risk_parity():
    """The sweep used to update every coordinate and clamp at the end, computing
    the parity of a book that does not exist and then moving away from it."""
    book = state(
        [[0.04, 0.01, 0.0], [0.01, 0.09, 0.02], [0.0, 0.02, 0.16]],
        [0.5, 0.3, 0.2],
        tickers=["A", "B", "PINNED"],
    )
    proposal = optimize(
        book, Objective.RISK_PARITY, constraints=Constraints(locked=("PINNED",))
    )
    assert proposal.is_ok
    pinned = next(a for a in proposal.allocations if a.ticker == "PINNED")
    assert pinned.proposed_weight == pytest.approx(0.2, abs=1e-9)
    assert math.fsum(a.proposed_weight for a in proposal.allocations) == pytest.approx(
        1.0, abs=1e-9
    )


def test_max_sharpe_does_not_claim_convergence_outside_its_valid_region():
    """HIGH. The ratio is quasi-concave only where the excess return is positive,
    and `_descend` reports any stationary point as converged."""
    cov = matrix([[0.04, 0.0], [0.0, 0.09]])
    # Every expected return below the risk-free rate: no feasible portfolio has a
    # positive excess return, so no maximum exists in the region the method is
    # guaranteed on.
    solution = S.maximum_sharpe(cov, S.Box((0.0, 0.0), (1.0, 1.0), 1.0), [0.01, 0.02], 0.05)
    assert not solution.converged, "a stationary point was reported as the maximum"


def test_max_sharpe_still_converges_where_it_is_valid():
    cov = matrix([[0.04, 0.0], [0.0, 0.09]])
    solution = S.maximum_sharpe(cov, S.Box((0.0, 0.0), (1.0, 1.0), 1.0), [0.08, 0.12], 0.02)
    assert solution.converged


def test_a_non_converged_run_becomes_a_warning_on_the_proposal():
    book = state([[0.04, 0.0], [0.0, 0.09]], [0.5, 0.5], tickers=["A", "B"])
    proposal = optimize(
        book,
        Objective.MAX_SHARPE,
        expected=ExpectedReturns({"A": 0.01, "B": 0.02}, ReturnSource.USER_SUPPLIED),
        risk_free_rate=0.05,
    )
    assert proposal.is_ok
    assert not proposal.converged
    assert proposal.warnings, "a non-converged solve carried no warning"


# ==================================================== python gate: FX and adopt


def test_an_fx_gap_is_not_bridged_into_a_one_day_return():
    """HIGH. `previous` was carried across a gap, so a two-day currency move was
    reported as one day's return — inflating the FX volatility that the covariance
    the risk model estimates is built from."""
    day = lambda n: date(2026, 1, 1) + timedelta(days=n)  # noqa: E731
    series = FxSeries.of("EUR", "USD", {day(0): 1.10, day(2): 1.15})

    returns, missing = series.returns([day(0), day(1), day(2)])
    assert returns[0] is None, "the first day has no predecessor"
    assert returns[1] is None, "the missing day has no rate"
    assert returns[2] is None, (
        "the day after a gap reported a return against the rate from before it"
    )
    assert missing == 1


def test_consecutive_days_still_produce_a_return():
    day = lambda n: date(2026, 1, 1) + timedelta(days=n)  # noqa: E731
    series = FxSeries.of("EUR", "USD", {day(0): 1.10, day(1): 1.21})
    returns, missing = series.returns([day(0), day(1)])
    assert returns[1] == pytest.approx(0.10)
    assert missing == 0


def test_adopt_uses_dataclass_replace_not_a_missing_dunder_dict():
    """CRITICAL. `Holding` and `PortfolioDraft` are `slots=True`, so `__dict__`
    does not exist and `adopt()` raised `AttributeError` on every call — the only
    path from a proposal into a portfolio had never worked."""
    import inspect

    from ramos.pipeline import optimize as pipeline

    # Comments stripped: this function's own comment explains the bug it fixed,
    # and a naive substring search reads that explanation as the offence.
    code = chr(10).join(
        line
        for line in inspect.getsource(pipeline.adopt).splitlines()
        if not line.strip().startswith("#")
    )
    assert "__dict__" not in code
    assert "dataclasses.replace" in code

    # And the types really do lack it, so the test is not passing vacuously.
    from ramos.portfolio.types import Holding

    holding = Holding(ticker="SPY", target_weight=0.5)
    with pytest.raises(AttributeError):
        _ = holding.__dict__


def test_the_risk_free_fallback_reports_itself():
    """HIGH (silent-failure gate). A rate of zero from an absent curve used to be
    indistinguishable from a measured zero."""
    import inspect

    from ramos.pipeline import optimize as pipeline

    source = inspect.getsource(pipeline._risk_free)
    assert "-> tuple[float, str]" in source, "the caveat is not returned"
    assert "except Exception" not in source, "a database outage is still swallowed"


def test_a_mistyped_rate_is_refused_rather_than_replaced():
    """LOW (silent-failure gate). Blank and unreadable are different."""
    from ramos.api.optimizer import _Unreadable, _number

    assert _number("") is None
    assert _number("  ") is None
    assert _number("4.25") == pytest.approx(0.0425)
    with pytest.raises(_Unreadable):
        _number("4.25%")
    with pytest.raises(_Unreadable):
        _number("abc")


def test_looks_like_an_option_agrees_with_parsing_one():
    """The two disagreed about a symbol with an impossible date, which would route
    a holding down the option path and leave it with no contract."""
    from ramos.options import occ

    for symbol in ("SPY261332C00610000", "SPY260230C00610000", "NOTASYMBOL", ""):
        assert occ.looks_like_option(symbol) is (occ.parse(symbol) is not None)
        assert occ.looks_like_option(symbol) is False
    assert occ.looks_like_option("SPY260918C00769000") is True


# =========================================== final gate: data integrity at the door


@pytest.mark.parametrize("hostile", ["nan", "NaN", "inf", "-inf", "Infinity", "  nan  "])
def test_a_non_finite_number_is_refused_at_parse(hostile):
    """`float()` accepts all of these, and every downstream guard then fails.

    `nan <= 0` is False, `abs(nan) < tolerance` is False, and Postgres ranks NaN
    above every number so a `CHECK (x > 0)` is satisfied by it. Three guards, one
    value, all bypassed — so parsing and finiteness are one step.
    """
    from ramos.deliverables.format import NotANumber, require_number

    with pytest.raises(NotANumber):
        require_number(hostile)


@pytest.mark.parametrize("good,expected", [("1.09", 1.09), ("-3", -3.0), ("0", 0.0)])
def test_a_real_number_still_parses(good, expected):
    from ramos.deliverables.format import require_number

    assert require_number(good) == pytest.approx(expected)


def test_the_postgres_nan_ordering_is_what_the_constraints_assume():
    """The premise the CHECK clauses rest on, asserted rather than remembered.

    Postgres gives `numeric` a total order in which NaN sorts *above* every number
    and equals itself — deliberately, and unlike IEEE-754. Both halves matter here:
    the first is why `> 0` does not exclude it, and the second is why the usual
    `x = x` trick does not either.
    """
    from ramos.db.engine import unscoped_session

    with unscoped_session() as conn:
        assert conn.execute("SELECT 'NaN'::numeric > 0").fetchone()[0] is True
        assert conn.execute("SELECT 'NaN'::numeric = 'NaN'::numeric").fetchone()[0] is True
        assert conn.execute("SELECT 'NaN'::numeric <> 'NaN'::numeric").fetchone()[0] is False


def test_the_database_refuses_a_non_finite_rate():
    import psycopg

    from ramos.db.engine import unscoped_session

    with unscoped_session() as conn:
        for value, label in [("'NaN'", "NaN"), ("-1", "negative"), ("0", "zero")]:
            with pytest.raises(psycopg.errors.CheckViolation):
                conn.execute(
                    "INSERT INTO fx_rate (base_currency, quote_currency, day, rate) "
                    f"VALUES ('EUR','USD','2026-01-01',{value})"
                )
            conn.rollback()


def test_adopt_holds_a_proposal_to_the_builders_standard():
    """Two write paths that must agree.

    `PUT /portfolios/{id}` refuses weights that do not sum to one. `adopt` wrote
    straight to `save_version` with weights from a form field, so the same
    permission could create a version the builder would have rejected — breaking
    the `1 - Sigma w = cash` identity every later phase reads.
    """
    import inspect

    from ramos.pipeline import optimize as pipeline

    source = inspect.getsource(pipeline.adopt)
    assert "_validation_errors" in source, "adopt does not validate"
    assert "NotAdoptable" in source
    # And the validator really runs Phase 1's own rules rather than a second copy.
    assert "resolve_draft" in inspect.getsource(pipeline._validation_errors)


# ============================================ final gate: accessibility regressions


def test_the_admin_screens_are_reachable_without_scripting():
    """The account menu is opened by JavaScript. With scripting off it is present
    and unreachable, which left an admin with no path to three screens.

    Phase 9 moved these out of the rail and behind one server-rendered Platform
    row, which keeps the property this test exists for — no JavaScript anywhere on
    the path — while ending the duplication where the same three destinations sat
    in the rail *and* in the account menu. The assertion follows the path rather
    than the rail: Platform is in the rail, Platform is a page, and the page lists
    all three for a caller who holds the permission and none for one who does not.
    """
    from ramos.api import platform_hub
    from ramos.api.design import SECTIONS

    entries = {item.key: item for group in SECTIONS for item in group.items}
    assert "platform" in entries, "the Platform hub is not in the rail"
    assert entries["platform"].href == "/platform"
    assert not entries["platform"].needs, (
        "the hub itself must not be gated — every row on it is gated on its own, "
        "and hiding the hub would hide Settings and the data spine from everybody"
    )

    rows = {r.href: r for _, group in platform_hub.GROUPS for r in group}
    for href, needs in [
        ("/admin/users", "user.manage"),
        ("/admin/keys", "apikey.manage"),
        ("/admin/audit", "audit.read"),
    ]:
        assert href in rows, f"{href} is not on the Platform hub"
        assert rows[href].needs == needs, f"{href} is not permission-gated"


def test_a_navigation_entry_a_role_cannot_use_is_not_rendered():
    """Presentation only — the route inventory still refuses the path — but a
    viewer should not be shown three links that will all turn them away.

    Phase 9 moved the three admin destinations off the rail and onto the Platform
    hub, so the gating moved with them. Both halves are asserted: the rail still
    filters what it carries, and the hub filters its rows.
    """
    from ramos.api.design import _nav_html
    from ramos.platform.context import acting_as
    from ramos.platform.types import (
        Role,
        Tenant,
        User,
        principal_for_session,
    )

    tenant = Tenant(id="t", slug="t", name="T")
    viewer = principal_for_session(User(id="v", email="v@x.test"), tenant, Role.VIEWER)
    admin = principal_for_session(User(id="a", email="a@x.test"), tenant, Role.ADMIN)

    with acting_as(viewer):
        seen = _nav_html("")
    assert "/admin/users" not in seen
    assert "/models" in seen, "the ordinary entries went missing too"

    # The rail itself no longer carries an admin destination, so there is nothing
    # for it to hide from an admin either. What it must not do is drop the rows it
    # does carry, for either role.
    with acting_as(admin):
        seen = _nav_html("")
    assert "/models" in seen
    assert "/platform" in seen

    # The gating itself, where it now lives.
    from ramos.api import platform_hub

    admin_hrefs = {
        r.href for _, rows in platform_hub.visible({p.value for p in admin.permissions})
        for r in rows
    }
    viewer_hrefs = {
        r.href for _, rows in platform_hub.visible({p.value for p in viewer.permissions})
        for r in rows
    }
    for href in ("/admin/users", "/admin/keys", "/admin/audit"):
        assert href in admin_hrefs, f"{href} is hidden from an admin"
        assert href not in viewer_hrefs, f"{href} is offered to a viewer"
    # And the ungated rows survive for both, or the hub has hidden Settings from
    # everybody who is not an admin.
    assert "/settings" in viewer_hrefs
    assert "/data-spine" in viewer_hrefs


def test_the_audit_filter_reports_which_one_is_active():
    """A class with no CSS rule and no ARIA told nobody which filter was on."""
    import inspect

    from ramos.api import admin

    source = inspect.getsource(admin.audit_screen)
    assert 'aria-current="true"' in source
    assert 'class="chip' not in source, "the bespoke chip row is back"


def test_the_sign_in_page_does_not_autofocus_over_its_own_alert():
    """A focus jump can pre-empt the announcement of a `role=alert` banner.

    The guarantee is now stronger than "do not steal the focus". Every response
    from this route is a whole new document, and a live region already present
    at parse time is not a region that changed, so `role="alert"` alone is
    announced inconsistently. The banner takes the focus itself: focus is a
    guarantee where the live region is only a hope, and the field it would have
    gone to is one Tab away.
    """
    from ramos.api.auth import _login_page

    clean = _login_page()
    assert 'required autofocus' in clean, "a clean visit starts in the address field"
    assert "si-alert" not in clean, "no banner, so nothing to announce"

    refused = _login_page(error="Email or password is incorrect.")
    assert 'role="alert"' in refused
    assert 'id="si-alert" tabindex="-1" autofocus' in refused
    assert refused.count("autofocus") == 1, "the banner is the only focus target"
    assert 'required autofocus' not in refused, "never the field while a banner exists"

    # The message is reachable from either control by a reader who tabs past it.
    assert 'aria-describedby="si-email-h si-alert"' in refused
    assert 'autocomplete="current-password" required aria-describedby="si-alert"' in refused
    # ...but neither control is accused, because the message does not say which.
    assert 'aria-invalid' not in refused

    # A note is not an error: it is announced the same way and accuses nothing.
    signed_out = _login_page(note="You are signed out.")
    assert 'id="si-alert" tabindex="-1" autofocus' in signed_out
    assert 'role="alert"' not in signed_out
    assert "si-alert" not in signed_out.split('<form')[1], "no field describes a note"


def test_the_sign_in_page_keeps_the_selectors_its_browser_checks_drive():
    """The one screen whose markup nothing in this suite otherwise renders.

    `scripts/signin.mjs` drives these exact selectors, and every other browser
    check in the repository imports it to get through the door. A rename here
    therefore locks all of them out at once, and it does it silently: no CSS
    error, no console error, and — until this test — no failing assertion.
    """
    from ramos.api.auth import _login_page

    page = _login_page()
    for selector in (
        'id="si-email"',          # scripts/signin.mjs
        'id="si-pw"',             # scripts/signin.mjs
        'class="btn primary signin-submit"',  # scripts/signin.mjs, check-platform-ui.mjs
        'action="/login"',        # check-platform-ui.mjs, and the route itself
        'method="post"',
        'autocomplete="username"',            # check-platform-ui.mjs
        'autocomplete="current-password"',    # check-platform-ui.mjs
        'type="password"',
        'for="si-email"',         # check-platform-ui.mjs asserts the label pairing
        'for="si-pw"',
        'name="next"',
    ):
        assert selector in page, f"{selector} is gone, and only a browser would notice"

    # `chrome=False` and no rail: check-platform-ui.mjs requires exactly zero.
    assert "nav-item" not in page
    # No session yet, so no token to bind one to (platform.routes classifies this).
    assert "csrf_token" not in page
    # The page must survive with scripting off, so it loads none.
    assert "<script src" not in page

    # Every class the stylesheet is written against is actually emitted.
    for cls in (
        # `signin-mark` and `signin-name` were the placeholder lockup --
        # the initials "RA" on an inked plate beside the word "Ramos". Both
        # the markup and their stylesheet rules are gone, replaced by the
        # real artwork in `signin-logo`. Listed here because this tuple is
        # the contract between the two files: a class in the stylesheet and
        # not in the markup is dead CSS, and the reverse is an unstyled
        # element.
        "signin", "signin-id", "signin-lockup", "signin-logo",
        "signin-def", "signin-task", "signin-form", "signin-submit",
        "signin-go", "signin-notice",
    ):
        assert f'class="{cls}"' in page or f'"{cls} ' in page or f' {cls}"' in page, cls


def test_a_refused_form_marks_the_field_and_keeps_what_was_typed():
    """WCAG 3.3.1: the error belongs at the control, not only in a banner."""
    from ramos.api.design import field_error

    attrs, note = field_error("nu-pw", "Too short.")
    assert 'aria-invalid="true"' in attrs
    assert 'aria-describedby="e-nu-pw"' in attrs
    assert 'id="e-nu-pw"' in note and "Too short." in note

    assert field_error("nu-pw", "") == ("", "")


def test_signing_out_survives_with_scripting_off():
    """The menu that carries the way out is opened by a script."""
    import inspect

    from ramos.api import sections

    source = inspect.getsource(sections._account_panel)
    assert 'action="/logout"' in source, "Settings offers no script-free sign-out"
