"""Orchestration for the optimizer: fetch a risk state, optimise, adopt.

Three functions and one rule. The rule is that `adopt` is the only way a proposal
becomes a portfolio, it is only ever called from a route a person clicked, and
what it produces is an ordinary Phase 1 version — same `save_version`, same
validation, same history — rather than a special optimizer-flavoured one (§50).

Nothing here schedules, re-runs, or applies anything on its own.

RC16 Part 1 added a second way in, and it has a stated end date. `propose`
takes keyword arguments and resolves its own window; `propose_in_context` takes
a frozen `OptimizationAnalysisContext` and an `OptimizationRequest`, so the
window, the benchmark and the risk-free convention are settled before the
objective is chosen. The kwargs signature cannot carry what Parts 2 to 4 need --
a CVaR confidence level, a tracking-error ceiling, an Omega threshold -- so the
request object is where those go.

**`propose` is superseded, not parallel.** The Strategies screen still calls it
and Part 1 deliberately left both its behaviour and its signature alone; Part 2
moves the screen onto `propose_in_context` and retires it. Until then the two
differ in exactly one respect, recorded on `_risk_free` below: what an absent
risk-free curve costs. They read the curve through one function, so they cannot
disagree about whether it is there.
"""

from __future__ import annotations

import dataclasses
import logging
import math
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from ramos.analytics.engine import Diagnostic
from ramos.db import analytics as analytics_store
from ramos.db import funds as fund_store
from ramos.db import portfolios as portfolio_store
from ramos.optimize import allocation, engine
from ramos.optimize import assets as assets_engine
from ramos.optimize import comparison as comparison_engine
from ramos.optimize import expected as expected_returns
from ramos.optimize import frontier as frontier_engine
from ramos.optimize import lab as lab_engine
from ramos.optimize.context import (
    READING_ONLY_DIAGNOSTICS,
    SEVERITY_FATAL,
    SEVERITY_INFO,
    SEVERITY_WARNING,
    BenchmarkContext,
    ExpectedReturnInputs,
    InflationContext,
    OptimizationAnalysisContext,
    OptimizationAsset,
    RiskFreeContext,
    SourceIdentity,
)
from ramos.optimize.request import OptimizationRequest, refusals, validate
from ramos.optimize.types import (
    Constraints,
    ExpectedReturns,
    Objective,
    OptimizationProposal,
    OptimizationStatus,
    refusal,
)
from ramos.pipeline import risk as risk_pipeline
from ramos.portfolio.types import RebalancePolicy
from ramos.risk.types import FamilyStatus, MatrixStatus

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
    # `needs_risk_free`, not `needs_expected_returns`. RC16 Part 2 split the two
    # because they had quietly stopped being the same question: maximum return
    # reads mu and never a rate, so this gate would have fetched a curve it does
    # not consult and, when that curve was absent, attached "the Sharpe figures
    # below assume a rate of zero" to a proposal carrying no Sharpe figure.
    if rate is None and objective.needs_risk_free:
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

    **Delegates to `_risk_free_context`, so the curve has one reader.** Two
    functions in this module loading the same curve and describing its absence
    in their own words is the shape of drift the context exists to prevent, and
    it would have been a poor place to start. What differs between the two
    callers is the *consequence* of an absent curve, not the fact of it: this
    path substitutes zero and says so, which is behaviour the Strategies screen
    has shipped with; `propose_in_context` refuses instead. Each states its own
    consequence and both quote the same fact.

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
    days = bundle.state.days
    if not days:
        return 0.0, ""

    # Not wrapped, in either function: `DatabaseNotConfigured` and a driver
    # error are outages, and the caller has a path for them. Only the curve's
    # own absence is handled.
    context = _risk_free_context(conn, days)
    if context.mean_annual_rate is not None:
        return float(context.mean_annual_rate), ""
    return 0.0, (
        f"{context.note} The Sharpe figures below assume a risk-free rate of "
        "zero, which overstates them by roughly the true rate."
    )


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

    # The proposal decides the whole allocation, cash included: its own cash is
    # `1 - sum(proposed)`, which is the identity every later phase reads. A book
    # that states cash explicitly must therefore have that statement RESTATED to
    # the proposal's figure, not carried over from before. Left alone, a stored
    # 20% beside a proposal that chose 5% is simply a book that no longer adds up,
    # and the validation gate below would refuse an adoption that is perfectly
    # sound. `None` stays `None` -- a book that never stated cash does not acquire
    # a statement by being optimised.
    if updated.cash_weight is not None:
        proposed_cash = 1.0 - math.fsum(h.signed_weight or 0.0 for h in holdings)
        updated = dataclasses.replace(updated, cash_weight=max(0.0, proposed_cash))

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
# ==================================================== the analysis context


def _assets(bundle: Any, facts: Any) -> tuple[OptimizationAsset, ...]:
    """One asset per holding, in the state's own order.

    The universe is `RiskState.tickers` and nothing widens it. A fund is one
    asset: expanding an ETF into its constituents here would optimise a book
    nobody holds and then propose it as this one.
    """
    state = bundle.state
    out: list[OptimizationAsset] = []
    for i, ticker in enumerate(state.tickers):
        fact = facts.get(ticker)
        column = state.columns.get(ticker, ())
        usable = bool(state.days) and len(column) == len(state.days)
        out.append(
            OptimizationAsset(
                ticker=ticker,
                security_id=(
                    str(fact.security_id) if fact and fact.security_id else None
                ),
                name=fact.name if fact else None,
                asset_type=fact.asset_type if fact else None,
                provided_weight=state.weights[i] if i < len(state.weights) else 0.0,
                eligible=usable,
                availability=(
                    FamilyStatus.AVAILABLE
                    if usable
                    else FamilyStatus.INSUFFICIENT_HISTORY
                ),
                # The window's ends only for an asset that actually spans it.
                # A column absent from the aligned matrix has no first return
                # here, and reporting the portfolio's dates as its own would
                # describe coverage it does not have.
                first_return_on=state.days[0] if usable else None,
                last_return_on=state.days[-1] if usable else None,
                observations=len(column),
                note=(
                    ""
                    if usable
                    else (
                        f"{ticker} has no aligned return column over this window, "
                        "so it cannot enter an optimisation. Its weight is still "
                        "reported as the version holds it."
                    )
                ),
            )
        )
    return tuple(out)


def _risk_free_context(conn: Any, days: Any) -> RiskFreeContext:
    """The stored curve, read on the analysis calendar.

    Absence is a status and a sentence, never a rate of zero. A zero arriving
    from a curve nobody stored is indistinguishable on a screen from a zero
    somebody meant, and it overstates every ratio built on it.

    No lookahead is possible: the curve is a step function and every value is
    read at a day inside the window, so the observation in force is always one
    at or before that day.
    """
    from ramos.config import settings

    tenor = settings.conventions.risk_free_tenor
    if not days:
        return RiskFreeContext(
            tenor=tenor, note="There is no window to read a rate over."
        )

    curve = analytics_store.load_risk_free_curve(conn, tenor)
    if curve is None or not len(curve):
        return RiskFreeContext(
            tenor=tenor,
            # The fact, and only the fact. What an absent curve *costs*
            # differs by caller -- one substitutes zero and says so, the other
            # refuses -- so each says that itself rather than this sentence
            # asserting a consequence that is false on the other path.
            note=f"No risk-free curve is stored for the {tenor} tenor over this window.",
        )

    covers = curve.covers(days[0])
    return RiskFreeContext(
        tenor=tenor,
        availability=FamilyStatus.AVAILABLE,
        daily=tuple(
            curve.daily_series(
                days,
                trading_days_per_year=settings.conventions.trading_days_per_year,
            )
        ),
        mean_annual_rate=float(curve.mean_annual_rate(days)),
        covers_window=bool(covers),
        first_observation=curve.start,
        last_observation=curve.end,
        note=(
            ""
            if covers
            else (
                "The window begins before the first stored observation for this "
                "tenor, so the earliest rates repeat the first one rather than "
                "being readings of their own days."
            )
        ),
    )


def _benchmark_context(bundle: Any, days: Any) -> BenchmarkContext:
    """The reference the state already resolved and aligned. Not a second one."""
    definition = bundle.benchmark
    if definition is None:
        return BenchmarkContext(
            note=(
                "No default benchmark resolved, so nothing on this context is "
                "measured relative to one."
            )
        )
    returns = tuple(bundle.benchmark_returns)
    if not days:
        # Nothing to align TO. A window with no sessions is a fact about the
        # portfolio, and saying the benchmark could not be aligned to it would
        # point a reader at the index when the book is what has no history.
        return BenchmarkContext(
            key=definition.key,
            name=definition.name,
            note=(
                "This analysis has no sessions, so there is no calendar for "
                f"{definition.name} to be measured on."
            ),
        )
    if getattr(bundle, "benchmark_error", ""):
        # A fault, not a gap. Reported under its own status and its own words,
        # because "this reference has no history here" is something a reader
        # acts on and "something raised while building it" is something an
        # operator acts on.
        return BenchmarkContext(
            key=definition.key,
            name=definition.name,
            availability=FamilyStatus.UNAVAILABLE,
            note=(
                f"Building the {definition.name} series failed, so every "
                "benchmark-relative reading is withheld. This is a fault rather "
                "than a reference with no history over this window: "
                f"{bundle.benchmark_error}"
            ),
        )
    if not returns or len(returns) != len(days):
        # **The reason comes from the pass that measured it.**
        #
        # This sentence used to be written here, from the absence of a series
        # and from nothing else -- so a benchmark Phase 2 had refused outright
        # was reported as one that could not be lined up, and a benchmark short
        # by a single session was reported the same way as one with no history
        # over the window at all. `pipeline.risk._benchmark_series` knows which
        # of those happened, because it is the function that found out, and it
        # now says so. The withholding is unchanged: a benchmark that cannot be
        # paired day for day still withholds every relative reading, and no
        # value is substituted for a missing session.
        gap = str(getattr(bundle, "benchmark_gap", "") or "")
        if not gap and returns:
            # Unreachable through `_benchmark_series`, which returns either an
            # empty tuple or exactly one value per day. Kept because this is the
            # boundary where a future second producer would land, and a length
            # that disagrees with the calendar must never be zipped over.
            gap = (
                f"{definition.name} returned {len(returns)} observations for a "
                f"window of {len(days)} sessions, so the two are not the same "
                "calendar."
            )
        return BenchmarkContext(
            key=definition.key,
            name=definition.name,
            note=(
                gap
                or f"{definition.name} has no return series over this window."
            )
            + " Every benchmark-relative reading is withheld; an empty series "
            "is not a benchmark that went nowhere.",
        )
    return BenchmarkContext(
        key=definition.key,
        name=definition.name,
        availability=FamilyStatus.AVAILABLE,
        returns=returns,
    )


def build_context(
    conn: Any,
    portfolio_id: str,
    *,
    version_no: int | None = None,
    lookback: int | None = None,
    as_of: date | None = None,
    expected: ExpectedReturns | None = None,
) -> OptimizationAnalysisContext:
    """Assemble the one analysis a Strategies run reads, from the existing engines.

    No engine is added here and none is duplicated. Phase 4's `build_state` is
    called once; it runs Phase 2 internally and now hands back the analysis it
    was already building, so the canonical return series, the aligned asset
    matrix and the covariance all come out of a single pass over a single
    window. The benchmark is the one that state already resolved and aligned to
    the portfolio's calendar; the risk-free curve is the one Phase 2 discounts
    by.

    The version is resolved **once**, here, and frozen onto the identity. A
    caller that re-resolved "current" downstream could compare a proposal
    against a portfolio it was not computed from.
    """
    started = time.perf_counter()

    record = portfolio_store.get_portfolio(conn, portfolio_id, version_no=version_no)
    if record is None:
        raise PortfolioNotFound(portfolio_id)

    bundle = risk_pipeline.build_state(
        conn,
        portfolio_id,
        lookback=lookback,
        version_no=record.get("version_no"),
        as_of=as_of,
    )
    state = bundle.state
    analysis = bundle.analysis
    series = analysis.series if analysis is not None else None
    days = state.days

    diagnostics: list[Diagnostic] = []

    # The provided portfolio's own returns, put on the state's calendar by
    # lookup rather than by re-slicing it the way `build_state` did. If a day
    # the state kept is absent from the series it came from, that is a
    # contradiction rather than a short series, and it is said out loud instead
    # of being zipped over.
    portfolio_returns: tuple[float, ...] = ()
    if series is not None and days:
        index = {day: i for i, day in enumerate(series.days)}
        if all(day in index for day in days):
            portfolio_returns = tuple(series.returns[index[day]] for day in days)
        else:
            diagnostics.append(
                Diagnostic(
                    code="portfolio_series_unaligned",
                    severity=SEVERITY_FATAL,
                    message=(
                        "The risk window contains sessions the portfolio's own "
                        "return series does not, so the two cannot be put on one "
                        "calendar."
                    ),
                )
            )

    if not days:
        diagnostics.append(
            Diagnostic(
                code="no_usable_history",
                severity=SEVERITY_FATAL,
                message=(
                    state.message or "This portfolio has no aligned history to analyse."
                ),
            )
        )

    facts = portfolio_store.security_facts(conn, list(state.tickers))
    assets = _assets(bundle, facts)
    benchmark = _benchmark_context(bundle, days)
    risk_free = _risk_free_context(conn, days)
    inflation = InflationContext()

    if days and (state.covariance is None or state.validity.status is not MatrixStatus.OK):
        diagnostics.append(
            Diagnostic(
                code="covariance_unusable",
                severity=SEVERITY_WARNING,
                message=(
                    state.message
                    or "The covariance matrix is not usable over this window, so "
                    "every mean-variance reading is withheld. Readings that need "
                    "only the return history are unaffected."
                ),
            )
        )
    for warning in state.warnings:
        diagnostics.append(
            Diagnostic(
                code="risk_state_warning",
                severity=SEVERITY_WARNING,
                message=warning,
            )
        )
    if not benchmark.available:
        diagnostics.append(
            Diagnostic(
                code="benchmark_unavailable",
                severity=SEVERITY_WARNING,
                message=benchmark.note,
            )
        )
    if not risk_free.available:
        diagnostics.append(
            Diagnostic(
                code="risk_free_unavailable",
                severity=SEVERITY_WARNING,
                message=(
                    f"{risk_free.note} Every objective that needs a rate is "
                    "refused here rather than solved against an assumed zero, "
                    "which would change the answer and not only the ratio "
                    "reported beside it."
                ),
            )
        )
    elif risk_free.note:
        diagnostics.append(
            Diagnostic(
                code="risk_free_extrapolated",
                severity=SEVERITY_WARNING,
                message=risk_free.note,
            )
        )
    diagnostics.append(
        Diagnostic(
            code="inflation_unavailable",
            severity=SEVERITY_WARNING,
            message=inflation.note,
        )
    )
    if lookback:
        diagnostics.append(
            Diagnostic(
                code="window_shortened",
                severity=SEVERITY_INFO,
                message=(
                    f"The window was shortened to the last {lookback} sessions at "
                    "the caller's request."
                ),
            )
        )
    if as_of is not None:
        diagnostics.append(
            Diagnostic(
                code="cutoff_applied",
                severity=SEVERITY_INFO,
                message=(
                    f"No price observation dated after {as_of.isoformat()} was "
                    "read: the bars were windowed at the query rather than "
                    "trimmed afterwards."
                ),
            )
        )
        # Said out loud rather than left for somebody to discover. The claim
        # "nothing after the cutoff was read" was too broad and this is the
        # part of it that is not true: a security's adjustment basis is read
        # as the NEWEST classification, with no date predicate, because
        # `load_adjustment_bases` has none to give. This codebase re-runs that
        # classifier -- policy 2026.2 moved COST and AAPL -- so a historical
        # run made after a reclassification uses a basis that was not in force
        # at its own cutoff, which can change every return in the window or
        # quarantine a book that was analysable then. Pinning it needs a
        # `computed_at` predicate on a Phase 0 loader every phase reads, and a
        # decision about comparing a timestamp against a date; that is not a
        # change to make inside a Strategies foundation.
        diagnostics.append(
            Diagnostic(
                code="basis_not_pinned_to_cutoff",
                severity=SEVERITY_WARNING,
                message=(
                    "Adjustment bases are read as they stand now, not as they "
                    "stood at the cutoff. If a security has been reclassified "
                    "since then, this run reflects the newer verdict and is "
                    "reproducible only against today's classifications."
                ),
            )
        )
    window = analysis.window if analysis is not None else None
    if window is not None and window.constraining:
        diagnostics.append(
            Diagnostic(
                code="window_constrained",
                severity=SEVERITY_INFO,
                message=(
                    "The window starts where it does because these holdings have "
                    "no history before it."
                ),
                tickers=tuple(window.constraining),
            )
        )

    conventions = analysis.conventions if analysis is not None else None
    identity = SourceIdentity(
        portfolio_id=str(portfolio_id),
        portfolio_name=bundle.portfolio_name,
        version_id=str(record.get("version_id") or "") or None,
        version_no=bundle.version_no,
        as_of=as_of,
        requested_lookback=lookback,
        window_start=days[0] if days else None,
        window_end=days[-1] if days else None,
        observations=len(days),
        constraining=tuple(window.constraining) if window is not None else (),
        return_basis=getattr(conventions, "return_basis", "total_return"),
        rebalance_policy=getattr(conventions, "rebalance_policy", ""),
        construction_mode=getattr(conventions, "construction_mode", ""),
        benchmark_key=benchmark.key,
        risk_free_tenor=risk_free.tenor,
        analytics_config_hash=(
            conventions.config_hash() if conventions is not None else ""
        ),
        risk_config_hash=state.conventions.config_hash(),
    )

    return OptimizationAnalysisContext(
        identity=identity,
        assets=assets,
        cash_weight=state.cash_weight,
        state=state,
        series=series,
        analysis=analysis,
        portfolio_returns=portfolio_returns,
        benchmark=benchmark,
        risk_free=risk_free,
        inflation=inflation,
        expected_returns=_expected_inputs(state, expected),
        diagnostics=tuple(diagnostics),
        compute_ms=int((time.perf_counter() - started) * 1000),
    )


def _expected_inputs(
    state: Any, supplied: ExpectedReturns | None
) -> ExpectedReturnInputs:
    """What the optimiser will read for mu, and where it came from.

    A caller's own vector wins outright -- an explicit assumption beats a
    derived one, and the source stamped on the result says which it was. With
    none supplied the historical estimator runs over this state's own sample, so
    mu and the covariance are read off the same observations.

    Assembled here because `OptimizationAnalysisContext` is a frozen record and
    does not build itself -- `build_context` does, and `build_context` is in this
    layer because it is the thing holding a connection. (There is also an import
    cycle if `context` reaches for the estimator, since the estimator imports the
    context's severity names; but that is a consequence of where the constants
    happen to live rather than the reason, and moving them would not move this.)
    """
    estimate = expected_returns.estimate(state)
    if supplied is not None:
        return ExpectedReturnInputs(
            supplied=supplied,
            estimator="supplied_by_caller",
            window_start=estimate.window_start,
            window_end=estimate.window_end,
            periods_per_year=estimate.periods_per_year,
            observations=estimate.observations,
            tickers=estimate.tickers,
        )
    return ExpectedReturnInputs(
        supplied=estimate.expected,
        estimator=expected_returns.ESTIMATOR,
        frequency=expected_returns.FREQUENCY,
        annualized=True,
        window_start=estimate.window_start,
        window_end=estimate.window_end,
        periods_per_year=estimate.periods_per_year,
        observations=estimate.observations,
        tickers=estimate.tickers,
        refusals=estimate.refusals,
    )


def propose_in_context(
    context: OptimizationAnalysisContext, request: OptimizationRequest
) -> OptimizationProposal:
    """Optimise inside a frozen context, so a proposal and its comparison agree.

    This is the path Parts 2 to 4 extend. It differs from `propose` in one way
    that matters: the window, the benchmark and the risk-free convention were
    settled before the objective was chosen, so the Provided portfolio a screen
    draws beside the answer was measured over exactly the same history.

    The solve itself is unchanged. `engine.optimize` takes the same `RiskState`
    it always has and annualizes the covariance in the one place it always did.
    """
    if request.portfolio_id != context.identity.portfolio_id or (
        request.version_no is not None
        and request.version_no != context.identity.version_no
    ):
        raise ValueError(
            "this request names a different portfolio version than the context "
            "was built for"
        )

    # Everything the context knows that bears on a solve, carried onto the
    # object a screen actually renders. A proposal is what gets drawn; the
    # context is not, so a caveat that lives only on the context is a caveat
    # nobody sees. A near-singular-but-usable covariance is the case that
    # matters: it reaches `proposal.warnings` rather than staying behind.
    carried = tuple(
        d.message
        for d in context.warnings
        if d.code not in READING_ONLY_DIAGNOSTICS
    )

    def _refuse(status: OptimizationStatus, message: str) -> OptimizationProposal:
        return refusal(
            request.objective,
            status,
            message,
            constraints=request.constraints,
            portfolio_id=context.identity.portfolio_id,
            portfolio_version_no=context.identity.version_no,
            context_hash=context.context_hash(),
            warnings=carried,
        )

    # Resolved before validation, because whether mu is missing is exactly what
    # validation needs to know and the context is where it now comes from.
    assumptions = request.expected or context.expected_returns.supplied

    issues = validate(request, expected_available=assumptions is not None)
    for finding in refusals(issues):
        status = (
            OptimizationStatus.MISSING_EXPECTED_RETURNS
            if finding.code == "expected_returns_required"
            else OptimizationStatus.UNSUPPORTED_PORTFOLIO
        )
        return _refuse(status, finding.message)

    if not context.usable:
        return _refuse(
            OptimizationStatus.RISK_UNAVAILABLE,
            context.refusals[0].message
            if context.refusals
            else "This portfolio has no usable history.",
        )

    if request.objective.needs_expected_returns and assumptions is None:
        detail = (
            context.expected_returns.refusals[0].message
            if context.expected_returns.refusals
            else "No expected-return estimate could be formed for this window."
        )
        return _refuse(OptimizationStatus.MISSING_EXPECTED_RETURNS, detail)

    rate = resolved_rate(context, request)

    # **A missing rate refuses here rather than becoming zero**, and the
    # distinction is not cosmetic: `engine.optimize` hands the rate to
    # `solver.maximum_sharpe`, so it shapes the tangency portfolio itself and
    # not merely the ratio printed beside it. A book optimised against an
    # assumed 0% where the convention is 4-5% is a different, more aggressive
    # allocation, returned with status OK and nothing on it that a reader could
    # tell apart from an answer.
    #
    # Only for an objective that consumes it. Minimum variance and risk parity
    # are functions of the covariance alone; refusing those for want of a rate
    # they never read would be a refusal with no subject.
    if request.objective.needs_risk_free and rate is None:
        return _refuse(
            OptimizationStatus.RISK_UNAVAILABLE,
            "No risk-free curve is available for this analysis, and "
            f"{request.objective.label} maximises a ratio of excess return to "
            "volatility -- so a rate is an input to the answer and not only to "
            "the figure reported beside it. Supply one, or choose an objective "
            "that reads the covariance alone."
            + (f" {context.risk_free.note}" if context.risk_free.note else ""),
        )

    # **A missing benchmark refuses here**, on exactly the reasoning the rate
    # gate above carries. The benchmark is not a figure printed beside a
    # tracking-error answer; it IS the thing the answer is measured against, so
    # an absent one leaves nothing to minimise. Substituting a flat series
    # would make the tracking error equal the portfolio's own volatility -- a
    # plausible number, confidently about the wrong question -- and
    # substituting a different index would answer about that index.
    #
    # Only for the objective that consumes it, for the same reason the rate
    # gate is narrow: four of the objectives never look at a benchmark.
    if request.objective.needs_benchmark and not context.benchmark.available:
        return _refuse(
            OptimizationStatus.BENCHMARK_UNAVAILABLE,
            f"{request.objective.label} is measured against a benchmark, and "
            "none is available over this window. There is no substitute: a "
            "different index would answer a different question."
            + (f" {context.benchmark.note}" if context.benchmark.note else ""),
        )

    proposal = engine.optimize(
        context.state,
        request.objective,
        constraints=request.constraints,
        expected=assumptions,
        risk_free_rate=rate if rate is not None else 0.0,
        parameters=request.parameters,
        # The context's own benchmark, already aligned to `state.days` by
        # `pipeline.risk._benchmark_series` and length-checked twice on the way
        # here. Passed ONLY when it is available, so the engine's own refusal
        # is reachable rather than masked by an empty tuple.
        # **The per-day rate curve, and without this Sortino is dead.**
        #
        # `Objective.needs_daily_risk_free` makes the engine refuse when the
        # series is absent -- correctly, because a Sortino discounted at an
        # assumed zero overstates itself. But an engine parameter nobody
        # passes is indistinguishable from a curve nobody stored: every
        # Sortino run through the screen refused, with a message saying no
        # curve exists for this window, on workspaces that have one.
        #
        # It was invisible to the Part 4 suite because those tests call
        # `engine.optimize` directly and inject the series themselves. The
        # same shape as the `ws_strategies` defect one layer up: declared at
        # one boundary, never threaded at the next.
        #
        # `or None` rather than the empty tuple, so the engine's own refusal
        # is reachable rather than masked -- exactly as the benchmark below.
        daily_risk_free=list(context.risk_free.daily) or None,
        benchmark=(
            context.benchmark.returns if context.benchmark.available else None
        ),
        portfolio_id=context.identity.portfolio_id,
        portfolio_version_no=context.identity.version_no,
    )

    # Carried on the result rather than logged, so the ratio and the reason it
    # may be doubted travel together. Only for an objective that reads the
    # rate: warning a minimum-variance answer about a curve it never consulted
    # is how a reader learns to skip warnings.
    extra: tuple[str, ...] = ()
    if proposal.is_ok and request.objective.needs_risk_free and context.risk_free.note:
        extra = extra + (context.risk_free.note,)
    if proposal.is_ok and request.objective.needs_benchmark:
        # `READING_ONLY_DIAGNOSTICS` deliberately keeps benchmark notes off a
        # proposal, on the grounds that no optimizer consumed a benchmark.
        # That stopped being true for this one objective, so its note is
        # carried explicitly rather than by widening the exclusion list for
        # the four objectives it is still right about.
        if context.benchmark.note:
            extra = extra + (context.benchmark.note,)
        extra = extra + (
            f"Measured against {context.benchmark.name or context.benchmark.key}.",
        )
    seen: set[str] = set()
    merged: list[str] = []
    for message in proposal.warnings + carried + extra:
        if message and message not in seen:
            seen.add(message)
            merged.append(message)
    return dataclasses.replace(
        proposal,
        context_hash=context.context_hash(),
        warnings=tuple(merged),
    )


# ==================================================== one run, one context


@dataclass(frozen=True, slots=True)
class StrategyRun:
    """Everything one press of Optimise produces, from one frozen analysis.

    The screen renders this and nothing else. That is the guarantee worth having:
    the proposal, the two rings and every row of the performance table were all
    read off one `OptimizationAnalysisContext`, so no part of the page can be
    describing a different window, a different benchmark or a different rate
    from the part beside it.
    """

    context: OptimizationAnalysisContext
    proposal: OptimizationProposal
    comparison: comparison_engine.OptimizationComparison | None = None
    provided_ring: allocation.PortfolioAllocation | None = None
    optimized_ring: allocation.PortfolioAllocation | None = None
    #: Every holding, unfolded, as `(ticker, provided, optimized)`. The rings cap
    #: at eight named slices because a categorical palette stops being
    #: distinguishable past that -- but a *table* has no such limit, and one that
    #: inherited the cap would have folded four to sixteen holdings of a real
    #: book into a single "Other" row under a heading promising every weight.
    #: Shorts are here too; they cannot be arcs and they are certainly rows.
    holdings: tuple[tuple[str, float, float | None], ...] = ()
    provided_cash: float = 0.0
    optimized_cash: float | None = None
    #: The efficient frontier this proposal sits on, when one could be built.
    #: `None` for a refusal -- a curve beside an error message would be an
    #: answer to a question the reader has just been told has none -- and for
    #: a window with no expected returns, where the y axis does not exist.
    frontier: frontier_engine.Frontier | None = None
    #: RC16 Part 6. The frontier laboratory, built only when asked for -- the
    #: Proposal view does not need a hundred solved portfolios, a correlation
    #: matrix or a per-asset table, and solving a hundred targets to render a
    #: page that draws twenty-one would be paying for an answer nobody reads.
    #:
    #: When it IS asked for, `frontier` above is the laboratory's own curve
    #: rather than a second sweep: one `lab.build` runs, and the two fields
    #: point at the same `Frontier`. There is no arrangement in which the
    #: chart and the hundred-row table come from different calls.
    lab: lab_engine.FrontierLab | None = None
    #: RC16 Part 8. The stored fund reference `prepare` read, carried through
    #: so `optimize.assets` can report a fee without reaching for a
    #: connection that is already closed. Empty unless the Assets view asked
    #: for it, and an absence here is an absent column rather than a zero.
    reference: Mapping[str, assets_engine.FundReference] = field(
        default_factory=dict
    )
    #: Whether that read failed, as opposed to finding nothing. See
    #: `PreparedRun.reference_failed`.
    reference_failed: bool = False

    @property
    def ok(self) -> bool:
        return self.proposal.is_ok

    @property
    def objective_label(self) -> str:
        return self.proposal.objective.label


class ContextMismatch(RuntimeError):
    """A result and its comparison were computed in different analyses.

    Raised rather than reconciled. The whole contract of a context is that
    everything on the screen came out of one, and a mismatch means something
    rebuilt an analysis part way through -- which is precisely the failure the
    context exists to make impossible, so it is worth a crash rather than a
    quietly inconsistent page.
    """


def run(
    conn: Any,
    portfolio_id: str,
    request: OptimizationRequest,
    *,
    version_no: int | None = None,
    with_lab: bool = False,
) -> StrategyRun:
    """Read, then solve. The two halves together, for callers that want both.

    Kept so every existing caller is untouched. A caller that would rather not
    hold its session open across the arithmetic -- which is every caller
    rendering a frontier -- uses `prepare` inside its `with session()` and
    `complete` outside it.
    """
    return complete(
        prepare(conn, portfolio_id, request, version_no=version_no),
        with_lab=with_lab,
    )


def _rebalance(policy: str) -> RebalancePolicy:
    """The portfolio's own convention, or the engine's default when unreadable."""
    try:
        return RebalancePolicy(policy)
    except ValueError:
        return RebalancePolicy.QUARTERLY


def _rows(
    context: OptimizationAnalysisContext, weights: Sequence[float]
) -> list[tuple[str, str, float]]:
    """`(identity, display label, weight)` per holding, in the state's order.

    The identity is the security id where there is one, so a ticker that is
    reused or respelled does not change which colour a holding wears. The label
    is the ticker, because that is what a portfolio manager reads.
    """
    by_ticker = {a.ticker: a for a in context.assets}
    out: list[tuple[str, str, float]] = []
    for ticker, weight in zip(context.tickers, weights):
        asset = by_ticker.get(ticker)
        key = (asset.security_id if asset and asset.security_id else ticker) or ticker
        out.append((key, ticker, float(weight)))
    return out


def resolved_rate(
    context: OptimizationAnalysisContext, request: OptimizationRequest
) -> float | None:
    """The risk-free rate this run uses: the caller's if given, else the curve's.

    One definition, read by the solve and by the table beside it. They were two
    before: `propose_in_context` honoured `request.risk_free_rate` while `run`
    handed the comparison `context.risk_free.mean_annual_rate` regardless -- so a
    caller supplying a rate got a tangency portfolio solved at theirs and a
    Sharpe row computed at the stored one, on the same page, with nothing saying
    the two disagreed.
    """
    if request.risk_free_rate is not None:
        return request.risk_free_rate
    return context.risk_free.mean_annual_rate


@dataclass(frozen=True, slots=True)
class PreparedRun:
    """Everything a strategy run needs from the database, and nothing else.

    **The seam between the reading and the arithmetic.** `build_context` is the
    only part of a run that touches a connection; everything after it is pure
    numerics over frozen values. Naming that boundary is what lets a caller
    close its session before the expensive part starts.
    """

    context: OptimizationAnalysisContext
    #: The caller's request, re-scoped to the identity the context resolved.
    request: OptimizationRequest
    #: RC16 Part 8. Stored fund reference data for the book's own tickers,
    #: keyed by ticker. Read HERE, with the connection, because this is the
    #: only half of a run that holds one -- an Assets table reaching for an
    #: expense ratio after the session closed is the defect the split exists
    #: to prevent. Empty unless the caller asked for it.
    reference: Mapping[str, assets_engine.FundReference] = field(
        default_factory=dict
    )
    #: **A read that FAILED, as distinct from a book with no fee on record.**
    #: Both leave `reference` empty, and on screen that is the difference
    #: between "this fund publishes none" and "Ramos could not look".
    reference_failed: bool = False


def prepare(
    conn: Any,
    portfolio_id: str,
    request: OptimizationRequest,
    *,
    version_no: int | None = None,
    with_reference: bool = False,
) -> PreparedRun:
    """Read everything a run needs. **The only half that touches the database.**

    `build_context` loads the version, the price history, the benchmark, the
    risk-free curve and the inflation state, and returns them as frozen
    values -- `RiskState`, `PortfolioSeries`, `AnalyticsResult` and plain
    tuples. This application speaks to Postgres through psycopg directly and
    has no ORM, so there are no lazy relationships on any of it and nothing it
    carries can reach back for a row later. That is what makes `complete`
    safe to run with the connection already closed, and it is a property of
    the context type rather than a promise about call order.
    """
    context = build_context(
        conn,
        portfolio_id,
        version_no=version_no if version_no is not None else request.version_no,
        lookback=request.lookback,
        as_of=request.as_of,
        expected=request.expected,
    )
    return PreparedRun(
        context=context,
        request=dataclasses.replace(
            request,
            portfolio_id=context.identity.portfolio_id,
            version_no=context.identity.version_no,
        ),
        # Only the view that draws the column pays for the query. One indexed
        # read over the book's own tickers, and the fee is reproduced exactly
        # as stored -- `assets.EXPENSE_BASIS` decides which column, if any,
        # the stored field is entitled to appear in.
        **(
            dict(zip(("reference", "reference_failed"),
                     _fund_reference(conn, context.tickers)))
            if with_reference
            else {}
        ),
    )


def _fund_reference(
    conn: Any, tickers: Sequence[str]
) -> tuple[dict[str, assets_engine.FundReference], bool]:
    """Stored expense ratios for these tickers, with their provenance.

    `db.funds.fund_profiles` is the one reader of that column and is reused
    rather than re-queried: the fee the Assets table shows and the fee the
    fund drill-down shows are then the same row.

    A read that fails costs the two fee columns and nothing else -- it runs in
    its own transaction so a fault here cannot abort the caller's, which on
    this path is the connection the whole context was just read on.
    """
    if not tickers:
        return {}, False
    try:
        with conn.transaction():
            records = fund_store.fund_profiles(conn, list(tickers))
    except Exception:  # noqa: BLE001 - a fee is never worth failing a run for
        log.exception("could not read fund reference data for the assets view")
        return {}, True
    out: dict[str, assets_engine.FundReference] = {}
    for ticker, record in records.items():
        as_of = record.get("expense_ratio_at")
        out[ticker] = assets_engine.FundReference(
            ticker=ticker,
            published=record.get("expense_ratio"),
            source=str(record.get("expense_ratio_source") or ""),
            field_name=str(record.get("expense_ratio_field") or ""),
            # `datetime` is a subclass of `date`, so the order matters: a
            # timestamp becomes its date and a date passes through. The
            # earlier `getattr(..., lambda: as_of)()` form had a dead default
            # and would have let a string through a `date | None` field.
            as_of=as_of.date() if isinstance(as_of, datetime) else as_of,
        )
    return out, False


def complete(
    prepared: PreparedRun,
    *,
    with_lab: bool = False,
    with_frontier: bool = True,
) -> StrategyRun:
    """Optimise inside the prepared analysis, and measure both sides in it.

    **Pure.** No connection, no reads, no clock: one `OptimizationAnalysisContext`
    in and one `StrategyRun` out. Which is the point -- a hundred-portfolio
    frontier is tens of seconds of arithmetic, and holding a tenant-scoped
    transaction open for the whole of it pins a connection on a deployment
    that runs two workers and has no worker queue.

    Everything the run guarantees is unchanged by the split: one context, one
    proposal in it, one comparison in the same one, and the same identity
    checks against both.

    `with_frontier=False` is for a caller that does not render one. The JSON
    route returns `proposal.as_dict()`, which has never carried the curve, and
    was paying for a twenty-one point sweep on every call to throw it away --
    now more expensive, since a stalled target buys itself a second attempt.
    A published contract is the last place to spend that.
    """
    context, scoped = prepared.context, prepared.request
    proposal = propose_in_context(context, scoped)

    stamp = context.context_hash()
    # Unconditional. The `and proposal.context_hash` that used to guard this made
    # an empty stamp pass silently, and an empty stamp is exactly what a proposal
    # built somewhere other than `propose_in_context` would carry -- which is the
    # case this check exists for. No path produces one today; the check is here
    # for the day one does.
    if proposal.context_hash != stamp:
        raise ContextMismatch(
            "the proposal was computed in a different analysis from the one "
            "about to be rendered beside it"
        )

    provided = list(context.provided_weights)
    optimized: list[float] | None = None
    if proposal.is_ok:
        held = {a.ticker: a.proposed_weight for a in proposal.allocations}
        optimized = [float(held.get(t, 0.0)) for t in context.tickers]

    # A refusal carries NO comparison and NO rings. A screen that kept the last
    # successful ones beside a refusal would be showing an answer to a question
    # nobody asked, under an error message explaining that there is no answer.
    if not proposal.is_ok:
        # **The FRONTIER is not the objective's, though, and still stands.**
        #
        # The efficient frontier is the constrained mean-variance curve: it is
        # a function of the context and the constraints, and the objective
        # chooses only where the Optimized marker goes. So an objective that
        # refuses -- maximum Sharpe with no stored rate, an infeasible return
        # floor, a CVaR run that did not settle -- must not take the whole
        # laboratory down with it, which is what returning here unconditionally
        # did: five sections replaced by one sentence about a dropdown that has
        # no bearing on any of them.
        #
        # The marker goes, because there is no proposal to mark. Everything
        # else is built from the same context as always.
        if not with_lab:
            return StrategyRun(
                context=context,
                proposal=proposal,
                reference=prepared.reference,
                reference_failed=prepared.reference_failed,
            )
        refused_lab = lab_engine.build(
            context.state,
            scoped.constraints,
            scoped.expected or context.expected_returns.supplied,
            risk_free_rate=resolved_rate(context, scoped),
            provided_weights=provided,
            proposed_weights=None,
            names={a.ticker: a.name for a in context.assets if a.name},
            context_hash=stamp,
            config_hash=proposal.config_hash,
        )
        # **The same identity check as the OK path.** It was asymmetric:
        # a refused objective still renders a full laboratory, so it needs the
        # same guarantee that the curve beside it was measured on the risk
        # model and window the proposal was. No mismatch is reachable today --
        # both are stamped from this one `context.state` -- and a guard that
        # exists on one path and not its twin is how that stops being true.
        curve = refused_lab.frontier
        if curve is not None and proposal.risk_config_hash and (
            curve.risk_config_hash != proposal.risk_config_hash
            or curve.window_start != proposal.window_start
            or curve.window_end != proposal.window_end
        ):
            raise ContextMismatch(
                "the frontier was computed on a different risk model or "
                "window from the refusal it is drawn beside"
            )
        return StrategyRun(
            context=context,
            proposal=proposal,
            frontier=curve,
            lab=refused_lab,
            reference=prepared.reference,
            reference_failed=prepared.reference_failed,
        )

    label = proposal.objective.label
    summary = comparison_engine.compare(
        state=context.state,
        provided_weights=provided,
        optimized_weights=optimized,
        objective_label=label,
        expected_vector=context.expected_returns.vector(),
        daily_risk_free=list(context.risk_free.daily) or None,
        mean_annual_risk_free=resolved_rate(context, scoped),
        policy=_rebalance(context.identity.rebalance_policy),
        context_hash=stamp,
        warnings=context.warnings,
        # **The context's own answer about inflation, carried rather than
        # assumed.** Part 5 offers an Inflation Adjusted growth view, and the
        # only honest implementation of it on this system is a refusal with a
        # reason -- there is no consumer-price index anywhere in Ramos, and the
        # one figure of that name is an assumption somebody types into a Phase
        # 7 goal projection. The alternative, drawing the nominal path under
        # that heading, is not a missing feature but a false claim that prices
        # did not move.
        inflation_available=context.inflation.available,
        inflation_note=context.inflation.note,
    )
    left, right = allocation.pair(
        _rows(context, provided),
        _rows(context, optimized) if optimized is not None else None,
        provided_label="Provided Portfolio",
        optimized_label=label,
        provided_cash=context.cash_weight,
        optimized_cash=1.0 - math.fsum(optimized) if optimized is not None else 0.0,
    )
    # **Built inside the same context, from the same objects.** The expected
    # returns are `assumptions` as `propose_in_context` resolved them, the
    # rate is `resolved_rate` on the same request, and the constraints are the
    # request's own -- so the curve explains THIS proposal rather than a
    # neighbouring one. Both hashes are stamped and checked below.
    #
    # RC16 Part 6: `with_lab` swaps the twenty-one-point sweep for the
    # hundred-point laboratory. It is the SAME function underneath --
    # `lab.build` calls `frontier.build` and hands back the curve it got --
    # so the Frontier view and the Proposal view differ in how many targets
    # were requested and in nothing else. `run` goes on to check the
    # laboratory's curve against the proposal exactly as it checks the plain
    # one, because it is the same object.
    # **NOT BUILT WHEN NOTHING WILL READ IT.** The JSON route returns
    # `proposal.as_dict()`, which has never carried a curve, so the sweep it
    # was paying for on every call was discarded in full -- and is now dearer,
    # since a stalled target buys itself a second attempt. A published
    # contract is the last place to spend that.
    #
    # `None` rather than an empty `Frontier`: a reader cannot tell a curve
    # nobody asked for from one this book does not have.
    laboratory: lab_engine.FrontierLab | None = None
    curve: frontier_engine.Frontier | None = None
    if with_frontier:
        bench = lab_engine if with_lab else frontier_engine
        built = bench.build(
            context.state,
            scoped.constraints,
            scoped.expected or context.expected_returns.supplied,
            risk_free_rate=resolved_rate(context, scoped),
            provided_weights=provided,
            proposed_weights=optimized,
            proposed_label=label,
            context_hash=stamp,
            config_hash=proposal.config_hash,
            # `names` is the laboratory's alone -- the plain sweep draws no asset
            # table and has nowhere to put one. Passed this way rather than added
            # to `frontier.build`'s signature, which would be a parameter that
            # function never reads.
            **(
                {"names": {a.ticker: a.name for a in context.assets if a.name}}
                if with_lab
                else {}
            ),
        )
        laboratory = built if with_lab else None
        curve = built.frontier if with_lab else built
        if curve is None:
            # `lab.build` always carries the curve it was given, including on a
            # refusal, so this is unreachable -- and is a refusal rather than an
            # attribute error on the day it is not, because the checks below read
            # the curve's identity and a missing one must not read as a match.
            raise ContextMismatch(
                "the frontier laboratory returned no curve to check against the "
                "proposal beside it"
            )
        # **COMPARED AGAINST WHAT THE CURVE CONSUMED, not against what it was
        # handed.** The first version compared `curve.context_hash` with the very
        # variable that had just been passed in as `context_hash`, so it could not
        # fail -- a check that cannot fail is worse than no check, because it
        # reads like one. These three are read off the `RiskState` the frontier
        # actually swept, and off the proposal the ENGINE stamped, so handing the
        # frontier a different state makes them disagree.
        if (
            curve.risk_config_hash != proposal.risk_config_hash
            or curve.window_start != proposal.window_start
            or curve.window_end != proposal.window_end
        ):
            raise ContextMismatch(
                "the frontier was computed on a different risk model or window "
                "from the proposal it is drawn beside"
            )

    optimized_by_ticker = (
        dict(zip(context.tickers, optimized)) if optimized is not None else None
    )
    holdings = tuple(
        (
            ticker,
            float(weight),
            None if optimized_by_ticker is None else float(optimized_by_ticker[ticker]),
        )
        for ticker, weight in zip(context.tickers, provided)
    )

    return StrategyRun(
        context=context,
        proposal=proposal,
        reference=prepared.reference,
        reference_failed=prepared.reference_failed,
        comparison=summary,
        provided_ring=left,
        optimized_ring=right,
        holdings=holdings,
        provided_cash=context.cash_weight,
        optimized_cash=(
            1.0 - math.fsum(optimized) if optimized is not None else None
        ),
        frontier=curve,
        lab=laboratory,
    )
