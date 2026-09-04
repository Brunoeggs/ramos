"""Orchestration for the optimizer: fetch a risk state, optimise, adopt.

Three functions and one rule. The rule is that `adopt` is the only way a proposal
becomes a portfolio, it is only ever called from a route a person clicked, and
what it produces is an ordinary Phase 1 version — same `save_version`, same
validation, same history — rather than a special optimizer-flavoured one (§50).

Nothing here schedules, re-runs, or applies anything on its own.
"""

from __future__ import annotations

import dataclasses
import logging
from typing import Any

from ramos.db import portfolios as portfolio_store
from ramos.optimize import engine
from ramos.optimize.types import (
    Constraints,
    ExpectedReturns,
    Objective,
    OptimizationProposal,
    OptimizationStatus,
    ReturnSource,
    refusal,
)
from ramos.pipeline import risk as risk_pipeline

log = logging.getLogger(__name__)


class PortfolioNotFound(LookupError):
    """No such portfolio in this tenant. Same answer as "no such portfolio" anywhere."""


class NotAdoptable(ValueError):
    """The proposal does not describe a portfolio this system would accept.

    Carries the validation issues so the screen can name them rather than saying
    "invalid".
    """

    def __init__(self, message: str, issues: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.issues = issues


def propose(
    conn: Any,
    portfolio_id: str,
    objective: Objective,
    *,
    constraints: Constraints | None = None,
    expected: ExpectedReturns | None = None,
    risk_free_rate: float | None = None,
    version_no: int | None = None,
) -> OptimizationProposal:
    """Build a proposal for one portfolio version.

    The risk state comes from `pipeline.risk.build_state` — the same call the Risk
    screen makes — so the covariance the optimizer minimises is the covariance the
    user can already see, rather than one computed here to different conventions.
    """
    record = portfolio_store.get_portfolio(conn, portfolio_id, version_no=version_no)
    if record is None:
        # The row-level policy already hides another tenant's portfolio, so this is
        # reached for "does not exist" and "belongs to somebody else" alike — and
        # answers both the same way, which is the point (§19).
        raise PortfolioNotFound(portfolio_id)

    bundle = risk_pipeline.build_state(conn, portfolio_id, version_no=version_no)

    rate = risk_free_rate
    caveat = ""
    if rate is None and objective.needs_expected_returns:
        rate, caveat = _risk_free(conn, bundle)

    proposal = engine.optimize(
        bundle.state,
        objective,
        constraints=constraints,
        expected=expected,
        risk_free_rate=rate or 0.0,
        portfolio_id=portfolio_id,
        portfolio_version_no=bundle.version_no,
    )
    if caveat and proposal.is_ok:
        # Carried on the result rather than logged, so the number and the reason
        # it may be wrong travel together to every consumer.
        proposal = dataclasses.replace(
            proposal, warnings=proposal.warnings + (caveat,)
        )
    return proposal


def _risk_free(conn: Any, bundle: Any) -> tuple[float, str]:
    """The stored risk-free curve averaged over the risk window, and any caveat.

    Reused rather than re-derived: the same `RiskFreeCurve` Phase 2 uses for
    Sharpe, through the same loader, so an optimizer Sharpe and an analytics
    Sharpe rest on the same rate.

    **Returns the caveat rather than swallowing it.** The first version caught
    every exception and returned 0.0, with a comment claiming the fallback was
    disclosed — it was not. A rate of zero from a database outage arrived on the
    screen, in the payload and in the config hash looking exactly like a rate of
    zero somebody typed, or like a curve that genuinely averaged to nothing. Three
    different facts wearing one number.

    So a database failure now propagates — the Strategies screen already renders
    an honest outage for it — and a curve that is legitimately absent returns zero
    *with a sentence saying so*, which the proposal carries as a warning.
    """
    from ramos.config import settings
    from ramos.db import analytics as analytics_store

    days = bundle.state.days
    if not days:
        return 0.0, ""

    # Deliberately not wrapped: `DatabaseNotConfigured` and a driver error are
    # outages, and the caller has a path for them. Only the curve's own absence
    # is handled here.
    curve = analytics_store.load_risk_free_curve(
        conn, settings.conventions.risk_free_tenor
    )
    mean = curve.mean_annual_rate(days) if curve is not None else None
    if mean is None:
        return 0.0, (
            "No risk-free curve is stored for the "
            f"{settings.conventions.risk_free_tenor} tenor over this window, so "
            "the Sharpe figures below assume a risk-free rate of zero. That "
            "overstates them by roughly the true rate."
        )
    return float(mean), ""


def adopt(
    conn: Any,
    proposal: OptimizationProposal,
    *,
    user_id: str,
    label: str = "",
) -> tuple[str, int]:
    """Turn a proposal into a new portfolio version. Explicit, never automatic.

    Creates a version through the ordinary Phase 1 path, so the result is
    indistinguishable from one somebody typed into the builder — it can be edited,
    compared, restored and reverted like any other. The source version is not
    modified, replaced or archived; it is still there, still current until this new
    one supersedes it, and still exactly what it was.
    """
    if not proposal.is_ok:
        raise ValueError("a proposal that did not succeed cannot be adopted")
    if not proposal.portfolio_id:
        raise ValueError("this proposal does not name a portfolio")

    record = portfolio_store.get_portfolio(conn, proposal.portfolio_id)
    if record is None:
        raise PortfolioNotFound(proposal.portfolio_id)

    draft = portfolio_store.as_draft(record)
    weights = {a.ticker: a.proposed_weight for a in proposal.allocations}

    holdings = []
    for holding in draft.holdings:
        target = weights.get(holding.ticker)
        if target is None or abs(target) < engine.MINIMUM_WEIGHT:
            # A holding the optimizer zeroed is dropped from the new version rather
            # than carried at zero: a zero-weight holding is a row in a table that
            # is not a position.
            continue
        # `dataclasses.replace`, not `type(holding)(**holding.__dict__)`. `Holding`
        # and `PortfolioDraft` are both `slots=True`, so they have no `__dict__` at
        # all and the second form raises `AttributeError` — on every call, which is
        # to say the adoption path did not work. Caught in review; there was no test
        # exercising it.
        holdings.append(
            dataclasses.replace(
                holding,
                target_weight=abs(target),
                side=_side_for(holding, target),
            )
        )

    if not holdings:
        raise NotAdoptable("The proposal leaves no holdings.")

    updated = draft.with_holdings(tuple(holdings))

    # **The same gate the builder passes through.**
    #
    # `PUT /portfolios/{id}` refuses a draft whose weights do not sum to one, or
    # that repeats a ticker, or that leaves a weight out. This path wrote straight
    # to `save_version`, and the weights it writes arrive in a form field — so the
    # same permission that edits a portfolio through the builder could, here,
    # create a current version the builder would have rejected, breaking the
    # `1 - Sigma w = cash` identity every later phase reads.
    #
    # Errors only, matching the builder: warnings describe real portfolios somebody
    # may deliberately want.
    issues = _validation_errors(conn, updated)
    if issues:
        raise NotAdoptable(
            "This allocation is not one the builder would accept: "
            + "; ".join(issues)
            + ".",
            tuple(issues),
        )
    note = (
        f"{proposal.objective.label} proposal adopted. "
        f"Constraints: {', '.join(proposal.constraints.active) or 'none'}. "
        f"Optimiser config {proposal.config_hash[:12]}, "
        f"risk model {proposal.risk_config_hash[:12]}."
    )
    # `save_version` returns the new version's id, not its number. Both are
    # wanted: the id identifies the row, the number is what a person is shown.
    version_id = portfolio_store.save_version(
        conn,
        proposal.portfolio_id,
        updated,
        user_id=user_id,
        label=label or f"{proposal.objective.label} proposal",
        note=note,
    )
    record = portfolio_store.get_portfolio(conn, proposal.portfolio_id)
    version_no = int(record["version_no"]) if record else 0
    return str(version_id), version_no


def _validation_errors(conn: Any, draft: Any) -> list[str]:
    """Phase 1's own validation, run against the proposed draft.

    Reuses `pipeline.portfolio.resolve_draft` rather than reimplementing the rules,
    so an adopted version is held to exactly the standard a typed one is. A failure
    to *run* the validation is itself refused — an unvalidated save is the thing
    this function exists to prevent, so it must not fall through to one.
    """
    from ramos.pipeline.portfolio import resolve_draft

    view = resolve_draft(conn, draft)
    if view.validation.is_valid:
        return []
    return [f"{issue.code.replace('_', ' ')}" for issue in view.validation.errors]


def _side_for(holding: Any, target: float) -> Any:
    """Keep the sign the optimizer chose, expressed the way Phase 1 expresses it.

    Phase 1 stores a magnitude plus a side rather than a signed weight. Dropping
    the sign here would turn a proposed short into a long of the same size, which
    is the single most consequential rounding this function could do.
    """
    from ramos.portfolio.types import Side

    return Side.SHORT if target < 0 else Side.LONG


def parse_objective(raw: str) -> Objective | None:
    try:
        return Objective(raw)
    except ValueError:
        return None


def unsupported(objective_raw: str) -> OptimizationProposal:
    return refusal(
        Objective.MIN_VARIANCE,
        OptimizationStatus.UNSUPPORTED_PORTFOLIO,
        f"'{objective_raw}' is not an objective this optimizer knows. "
        + "Choose one of: "
        + ", ".join(o.value for o in Objective)
        + ".",
    )


def expected_from_form(
    values: dict[str, str], tickers: tuple[str, ...]
) -> tuple[ExpectedReturns | None, list[str]]:
    """Read per-holding expected returns from form fields, refusing blanks.

    A blank field is not a zero. Returned as a list of the holdings still needed,
    so the screen can mark those fields rather than showing one banner that names
    none of them.
    """
    parsed: dict[str, float] = {}
    missing: list[str] = []
    for ticker in tickers:
        raw = (values.get(f"er_{ticker}") or "").strip()
        if not raw:
            missing.append(ticker)
            continue
        try:
            # Typed as a percentage, because that is how a person says "eight
            # percent". Stored as a fraction, because that is what the maths uses.
            parsed[ticker] = float(raw) / 100.0
        except ValueError:
            missing.append(ticker)
    if missing:
        return None, missing
    return ExpectedReturns(parsed, ReturnSource.USER_SUPPLIED), []
