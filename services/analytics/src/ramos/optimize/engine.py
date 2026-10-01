"""The service that turns one `RiskState` into one proposal.

Pure and I/O-free, like every other engine here. It takes the Phase 4 risk state
the Risk screen already renders, a set of constraints and — for maximum Sharpe
only — an explicit expected-return vector, and returns an `OptimizationProposal`.

**There is no second covariance engine** (§45). This module computes no
covariance, chooses no window, and resolves no weights. `state.covariance` is the
matrix the Risk screen shows, `state.weights` are the signed NAV fractions Phase 4
resolved, and the proposal's "before" volatility comes from
`risk.decomposition.volatility_of` — the same function, on the same state, that
produces the number on the screen next door. A test asserts this module never
imports `covariance_matrix`.

Three things it deliberately does not do:

* **derive an expected return.** Maximum Sharpe without an explicit vector is
  refused by status, never filled in from a trailing CAGR (§46, and Phase 7's rule
  that a realized return is what happened rather than what will).
* **optimise a book it does not support.** Risk parity on a long/short portfolio
  is refused rather than solved with the signs discarded — equalising a negative
  contribution against a positive one requires ignoring the sign that carries the
  meaning, which is Phase 4's rule restated.
* **return the starting portfolio and call it optimised** (§52). Every failure
  path returns a `refusal`, which carries no allocations at all.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from collections.abc import Mapping, Sequence

from ramos.analytics import MIN_DAYS_FOR_RATIO
from ramos.optimize import solver
from ramos.optimize.request import (
    LIMIT_WORD,
    PARAMETER_BAND,
    PARAMETER_SUPPORT,
    REQUIRED_PARAMETERS,
)
from ramos.optimize.types import (
    PARAM_CVAR_CONFIDENCE,
    PARAM_MAX_VOLATILITY,
    PARAM_MIN_RETURN,
    Allocation,
    Constraints,
    ExpectedReturns,
    Objective,
    ObjectiveReading,
    OptimizationProposal,
    OptimizationStatus,
    refusal,
)
from ramos.risk.decomposition import volatility_of
from ramos.risk.matrix import validity
from ramos.risk.types import MatrixStatus, RiskState

#: Bumped when a change here alters a proposal. Stamped into `config_hash`.
OPTIMIZER_VERSION = "1.0.0"

#: Floor for the post-solve tolerance: pure floating-point noise in the
#: quadratic form, nothing more. The tolerance that actually applies is computed
#: per call by `_limit_tolerance`, because the quantity it has to absorb is not
#: a numerical precision.
LIMIT_FLOOR = 1e-9


def _limit_tolerance(order: int, magnitudes: Sequence[float]) -> float:
    """How far the dust-zeroing can legitimately move a constrained quantity.

    **The first version of this was a constant justified against the wrong
    number.** It read 1e-7 and its comment said that was "two orders looser"
    than the frontier bisection's own 1e-10 convergence -- but the bisection's
    precision is a precision on lambda, and what this tolerance has to absorb is
    the displacement caused by zeroing weights below `MINIMUM_WEIGHT` AFTER the
    solve. Those are unrelated quantities and the second is far larger: one
    holding at 4.9e-5 carrying a 15% expected return moves `w'mu` by about
    7e-6, already seventy times the old constant. A book with several such
    holdings would have been refused as INFEASIBLE for missing its target by a
    thousandth of a percent -- a false refusal, reported in a sentence that says
    the constraint cannot be met.

    So the bound is stated rather than guessed: zeroing at most `order` weights,
    each under `MINIMUM_WEIGHT`, moves a linear functional by at most
    `order * MINIMUM_WEIGHT * max|coefficient|`. For the return check the
    coefficients are the expected returns; for the volatility check they are the
    per-asset standard deviations, which bound the change in `sqrt(w'Sigma w)`
    by the triangle inequality on that seminorm.
    """
    peak = max((abs(m) for m in magnitudes), default=0.0)
    return max(LIMIT_FLOOR, order * MINIMUM_WEIGHT * peak)

#: Below this a weight is not a position. A 0.0004% holding is a rounding artefact
#: of the projection, and showing it as a trade instruction is noise.
MINIMUM_WEIGHT = 5e-5


def optimize(
    state: RiskState,
    objective: Objective,
    *,
    constraints: Constraints | None = None,
    expected: ExpectedReturns | None = None,
    risk_free_rate: float = 0.0,
    parameters: Mapping[str, float] | None = None,
    benchmark: Sequence[float] | None = None,
    portfolio_id: str = "",
    portfolio_version_no: int | None = None,
) -> OptimizationProposal:
    """Optimise one book. One `RiskState` in, one proposal out."""
    started = time.perf_counter()
    rules = constraints or Constraints()
    params: Mapping[str, float] = parameters or {}
    stamp = {
        "portfolio_id": portfolio_id,
        "portfolio_version_no": portfolio_version_no,
        # The Phase 4 stamp of the covariance being optimised against, so a
        # proposal is tied to the exact risk model that produced it rather than to
        # "the risk screen, some time".
        "risk_config_hash": state.conventions.config_hash(),
        "window_start": state.days[0].isoformat() if state.days else "",
        "window_end": state.days[-1].isoformat() if state.days else "",
        "observations": state.observations,
    }

    def no(status: OptimizationStatus, message: str) -> OptimizationProposal:
        return refusal(objective, status, message, constraints=rules, **stamp)

    # ------------------------------------------------------ is there a model?
    if not state.is_ok or state.covariance is None:
        return no(
            OptimizationStatus.RISK_UNAVAILABLE,
            state.message
            or "The risk model for this portfolio is unavailable, so there is "
            "nothing to optimise against.",
        )

    # Annualized, once, and everything downstream is on that basis.
    #
    # `RiskState.covariance` is periodic — Phase 4's rule is that periodic and
    # annualized covariance are different types and mixing them is a factor of 252.
    # This engine mixes exactly that: the expected returns a user types are annual,
    # and `volatility_of` reports an annualized figure, so a Sharpe ratio built
    # against the periodic matrix divides an annual excess return by a *daily*
    # volatility. The first version did, and reported a Sharpe of 5.05 where the
    # true figure was 0.32 — a factor of sqrt(252), large enough to look like a
    # different asset class rather than like a bug.
    #
    # The optimal weights were unaffected, which is what makes it dangerous:
    # scaling a covariance by a constant does not move the argmin of a variance or
    # the argmax of a Sharpe ratio, so every allocation looked right while every
    # ratio beside it was wrong. `annualize()` is idempotent, so this is safe
    # whatever basis the caller's state arrived on.
    covariance = state.covariance.annualize()
    order = len(state.tickers)
    if order < 2:
        return no(
            OptimizationStatus.UNSUPPORTED_PORTFOLIO,
            "Optimisation needs at least two holdings. With one, every allocation "
            "that satisfies the constraints is the same allocation.",
        )

    measured = validity(covariance)
    if measured.status is not MatrixStatus.OK:
        # **A stricter bar than the Risk screen's, deliberately.**
        #
        # Phase 4 treats NEAR_SINGULAR as usable, and for reporting it is: the
        # volatility of a given weight vector is a well-defined number whatever the
        # matrix's condition. Optimising is a different question. A degenerate
        # direction is a direction along which the objective does not change, so
        # the "optimal" weights are arbitrary within it — and arbitrary in a way
        # that a fourth decimal place of price data will flip, producing a
        # completely different allocation from the same portfolio tomorrow.
        #
        # Reporting a risk figure from such a matrix is honest; proposing a
        # portfolio from it is not. Measured, never repaired: there is no shrinkage
        # here and no nearest-PSD projection, because either would return confident
        # weights describing a covariance nobody supplied.
        detail = (
            f"{measured.degenerate_directions} of {order} directions carry no "
            "independent risk"
            if measured.degenerate_directions
            else f"the matrix is {measured.status.value.replace('_', ' ')}"
        )
        return no(
            OptimizationStatus.SINGULAR_COVARIANCE,
            f"This covariance cannot support an optimisation: {detail}. Along a "
            "direction with no variance the objective is flat, so the weights "
            "would be arbitrary — and would change completely on the next price "
            "update. Nothing here adjusts a matrix to make it solvable. Usually "
            "this means two holdings move identically over the window, or one has "
            "no price variation in it.",
        )

    if state.observations < 2 * order:
        return no(
            OptimizationStatus.INSUFFICIENT_HISTORY,
            f"{state.observations} observations for {order} holdings. A covariance "
            f"needs at least {2 * order} to be estimated rather than fitted.",
        )

    # ----------------------------------------------------- what may it change?
    current = list(state.weights)

    if rules.min_weight > 0.0 and not rules.long_only:
        # A minimum weight on a book that may hold shorts is a floor on |w|, which
        # is not a box constraint and cannot be expressed in the feasible set this
        # solver uses. The first version silently dropped it while
        # `Constraints.active` went on reporting it as applied — a proposal whose
        # own stamp asserted a constraint that was never enforced.
        return no(
            OptimizationStatus.UNSUPPORTED_PORTFOLIO,
            "A minimum weight per holding cannot be combined with short positions: "
            "the minimum would be a floor on position *size*, which is not a range "
            "of weights and is not something this optimiser can solve. Either set "
            "long-only, or drop the minimum.",
        )

    try:
        box = _box(state, rules)
    except solver.Infeasible as exc:
        return no(
            OptimizationStatus.INFEASIBLE,
            f"These constraints cannot all be satisfied at once: {exc}.",
        )

    # Risk parity is defined for a long-only book, and the test is whether the
    # *feasible set* admits a short — not whether the `long_only` flag is set. A
    # locked holding takes the weight it already has, whatever the flag says, so a
    # pinned hedge slipped past the first version of this check and the solver
    # equalised contributions around a negative coordinate.
    if objective is Objective.RISK_PARITY and any(low < 0.0 for low in box.lower):
        return no(
            OptimizationStatus.UNSUPPORTED_PORTFOLIO,
            "Risk parity is defined for a long-only book, and these constraints "
            "allow a short position. A short's risk contribution is negative, and "
            "making a negative contribution equal to a positive one means "
            "discarding the sign that says it is a hedge.",
        )

    expected_vector: list[float] | None = None
    if objective.needs_expected_returns:
        if expected is None:
            return no(
                OptimizationStatus.MISSING_EXPECTED_RETURNS,
                f"{objective.label} needs an expected return for every holding. This "
                "system has no expected-return model and will not stand a trailing "
                "return in for one — a realized return is what happened, not a "
                "forecast. Supply the assumptions and they will be stamped on the "
                "result.",
            )
        expected_vector = expected.vector(state.tickers)
        if expected_vector is None:
            missing = [t for t in state.tickers if t not in expected.values]
            return no(
                OptimizationStatus.MISSING_EXPECTED_RETURNS,
                "No expected return supplied for "
                + ", ".join(missing[:6])
                + ("…" if len(missing) > 6 else "")
                + ". A missing assumption is not a zero one, and filling it in "
                "would assert that holding returns nothing.",
            )

    # **A PARAMETER THIS OBJECTIVE DOES NOT READ IS REFUSED BY NAME, HERE.**
    # `request.validate` already does this, and that was not enough: the engine
    # is reachable without a request, and until Part 3 it read `params` only
    # for the names it required -- so `optimize(state, MIN_VARIANCE,
    # parameters={"cvar_confidence": 0.95})` ignored the field, solved a
    # different problem from the one asked, and stamped the ignored value into
    # `config_hash` so the two were not even distinguishable afterwards. One
    # support matrix, consulted from both doors.
    allowed = PARAMETER_SUPPORT.get(objective, frozenset())
    unknown = sorted(set(params) - set(allowed))
    if unknown:
        return no(
            OptimizationStatus.INFEASIBLE,
            f"{objective.label} takes no "
            + ", ".join(unknown)
            + ". A parameter this objective cannot read must not be accepted "
            "and quietly dropped: the answer would be for a different question "
            "than the one asked.",
        )

    # A method-specific parameter is required, finite and in range, or there is
    # no problem to solve. Checked here as well as in `request.validate` because
    # the engine is reachable without a request -- and a target read as zero
    # because it was absent is a different optimisation wearing this one's name.
    for required in REQUIRED_PARAMETERS.get(objective, ()):
        raw = params.get(required)
        if raw is None:
            return no(
                OptimizationStatus.INFEASIBLE,
                f"{objective.label} is defined by its {LIMIT_WORD[required]}, "
                "and none was given. There is no default that would not be this "
                "system choosing the constraint on the reader's behalf.",
            )
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return no(
                OptimizationStatus.INFEASIBLE,
                f"The {LIMIT_WORD[required]} is not a number.",
            )
        if not math.isfinite(value):
            return no(
                OptimizationStatus.INFEASIBLE,
                f"The {LIMIT_WORD[required]} must be a finite number.",
            )
        if required is PARAM_MAX_VOLATILITY and value <= 0.0:
            return no(
                OptimizationStatus.INFEASIBLE,
                "A volatility ceiling must be above zero; no portfolio of risky "
                "holdings has none.",
            )
        # **The declared band, applied at the engine and not only at the
        # request.** `cvar_confidence=95` is what somebody types when the field
        # says percent, and without this it reached `percentile` and came back
        # as a generic solver failure rather than as the unit mistake it is.
        low, high = PARAMETER_BAND[required]
        if not (low <= value <= high):
            return no(
                OptimizationStatus.INFEASIBLE,
                f"The {LIMIT_WORD[required]} is {value:g}, outside the "
                f"permitted {low:g} to {high:g}. This is a fraction, not a "
                "percentage.",
            )
        params = {**params, required: value}

    # A locked holding this book does not hold locks nothing at all. `_box`
    # only special-cases a ticker it finds in `state.tickers`, so a typo leaves
    # the optimiser free to move that position to zero while `Constraints.active`
    # reports "1 holding(s) locked" -- a constraint the reader believes was
    # applied. Named rather than refused: the rest of the request is honourable
    # and the reader can see what was ignored.
    unheld = tuple(t for t in rules.locked if t not in state.tickers)

    # ----------------------------------------- the three return-matrix gates
    #
    # Only the objectives that READ the columns are gated on them. A covariance
    # built without a holding is still a covariance, so the mean-variance
    # family is rightly blind to this and must not start refusing books it has
    # always accepted.
    matrix: list[tuple[float, ...]] = []
    if objective.reads_return_matrix:
        for ticker in state.tickers:
            column = state.columns.get(ticker)
            if column is None or len(column) != state.observations:
                return no(
                    OptimizationStatus.INSUFFICIENT_HISTORY,
                    f"{ticker} has no aligned return series over this window, "
                    f"so {objective.label} cannot be measured. Dropping it and "
                    "optimising the rest would answer about a different "
                    "portfolio.",
                )
            if any(not math.isfinite(r) for r in column):
                return no(
                    OptimizationStatus.INSUFFICIENT_HISTORY,
                    f"{ticker}'s return series carries a value that is not a "
                    "number.",
                )
            matrix.append(tuple(column))
        # **A FLOOR ON THE SAMPLE, not only on the tail.** CVaR gets a second,
        # tighter guard below on the tail COUNT; this one is about the window
        # itself. Sixty is the number `optimize.expected` already refuses a
        # mean below and `analytics.MIN_DAYS_FOR_RATIO` already refuses a
        # ratio below -- the same judgement, that an average over fewer
        # observations describes which days fell inside the window rather than
        # the thing being averaged. A growth rate and a tracking error are
        # both averages.
        if state.observations < MIN_DAYS_FOR_RATIO:
            return no(
                OptimizationStatus.INSUFFICIENT_HISTORY,
                f"{state.observations} observations. {objective.label} is an "
                f"average over the window, and fewer than "
                f"{MIN_DAYS_FOR_RATIO} of them describes which days happened "
                "to fall inside it rather than the portfolio.",
            )

    if objective.needs_benchmark:
        # **A MISSING BENCHMARK IS NOT A TRACKING ERROR OF ZERO.** Checked here
        # and not only in the pipeline, for the same reason the parameters are:
        # the engine answers direct callers too, and a `None` quietly read as a
        # flat series would make the tracking error equal the portfolio's own
        # volatility -- a plausible number, confidently wrong.
        if not benchmark:
            return no(
                OptimizationStatus.BENCHMARK_UNAVAILABLE,
                f"{objective.label} is measured against a benchmark and none "
                "is available for this window. There is no substitute: a "
                "different index would answer a different question, and an "
                "absent one is not a portfolio that tracked perfectly.",
            )
        if len(benchmark) != state.observations:
            return no(
                OptimizationStatus.BENCHMARK_UNAVAILABLE,
                f"The benchmark carries {len(benchmark)} observations for "
                f"{state.observations} sessions, so the two are not on one "
                "calendar. Trimming it to fit would compare different days.",
            )
        if any(not math.isfinite(r) for r in benchmark):
            return no(
                OptimizationStatus.BENCHMARK_UNAVAILABLE,
                "The benchmark series carries a value that is not a number.",
            )

    if objective is Objective.MAX_GROWTH:
        # **Growth is the objective most inclined to lever, and the box cannot
        # stop it.** `Box` bounds each weight and their SUM; it does not bound
        # the sum of magnitudes, so with `long_only=False` the lower bound is
        # `-max_weight` and gross exposure is unbounded. `leverage_cap` is only
        # a post-solve CHECK and only when set. Refused rather than solved and
        # trimmed, which is the same stance `risk_parity` takes above.
        if any(low < 0.0 for low in box.lower):
            return no(
                OptimizationStatus.UNSUPPORTED_PORTFOLIO,
                "Maximum growth is only offered on a long-only book. A "
                "growth-optimal allocation that may short is a leveraged one, "
                "and the feasible set here bounds each weight and their total "
                "but not the gross exposure that leverage is.",
            )
        for ticker, column in zip(state.tickers, matrix):
            if any(1.0 + r <= 0.0 for r in column):
                return no(
                    OptimizationStatus.UNSUPPORTED_PORTFOLIO,
                    f"{ticker} records a session at or below a total loss, and "
                    "the growth rate of a portfolio holding it is undefined "
                    "rather than very negative. Nothing here clamps it: that "
                    "would invent a finite answer for a book that was wiped "
                    "out.",
                )

    # ------------------------------------------------------------------ solve
    try:
        if objective is Objective.MIN_VARIANCE:
            solution = solver.minimum_variance(covariance, box)
        elif objective is Objective.RISK_PARITY:
            budget = [1.0 / order] * order
            solution = solver.risk_parity(covariance, box, budget)
        elif objective is Objective.MIN_VOLATILITY:
            assert expected_vector is not None
            solution = solver.minimum_volatility_at_return(
                covariance, box, expected_vector, float(params[PARAM_MIN_RETURN])
            )
        elif objective is Objective.MAX_RETURN:
            assert expected_vector is not None
            solution = solver.maximum_return_at_volatility(
                covariance, box, expected_vector, float(params[PARAM_MAX_VOLATILITY])
            )
        elif objective is Objective.MIN_CVAR:
            confidence = float(params[PARAM_CVAR_CONFIDENCE])
            solution, tail = solver.minimum_cvar(matrix, box, confidence)
            if tail < solver.MIN_CVAR_TAIL:
                return no(
                    OptimizationStatus.INSUFFICIENT_HISTORY,
                    f"A confidence of {confidence:g} over {state.observations} "
                    f"sessions selects a tail of {tail} day(s). An average of "
                    f"fewer than {solver.MIN_CVAR_TAIL} is an average of almost "
                    "nothing, and optimising it fits those days rather than the "
                    "tail they came from. Lower the confidence or lengthen the "
                    "window.",
                )
            if not solution.converged:
                # **Non-convergence REFUSES here, where the three Part 2
                # objectives only warn.** Theirs are smooth and convex and
                # every iterate is feasible and non-increasing, so stopping
                # early returns a worse feasible portfolio. A CVaR is
                # piecewise linear: a subgradient method that has not closed
                # its duality gap may be nowhere near the optimum, and
                # presenting that as "the lowest tail loss available" would be
                # a confident wrong answer rather than a conservative one.
                return no(
                    OptimizationStatus.SOLVER_FAILED,
                    f"The CVaR solve did not settle in {solution.iterations} "
                    "iterations, so this allocation cannot be said to be the "
                    "shallowest tail available.",
                )
        elif objective is Objective.MIN_TRACKING_ERROR:
            assert benchmark is not None
            solution = solver.minimum_tracking_error(matrix, list(benchmark), box)
            if not solution.converged:
                # **THE THREE NEW OBJECTIVES REFUSE RATHER THAN WARN**, which
                # is stricter than the Part 2 family above and deliberately
                # so. Theirs have shipped with a warning for a release and
                # changing that is a behaviour change to a working product;
                # these have no such history, and the honest default for a
                # brand-new objective is that an answer it cannot stand
                # behind is not an answer.
                return no(
                    OptimizationStatus.SOLVER_FAILED,
                    f"The tracking-error solve did not settle in "
                    f"{solution.iterations} iterations, so this allocation "
                    "cannot be said to be the closest available to the "
                    "benchmark.",
                )
        elif objective is Objective.MAX_GROWTH:
            solution = solver.maximum_growth(matrix, box)
            if solution.converged is False:
                return no(
                    OptimizationStatus.SOLVER_FAILED,
                    f"The growth solve did not settle in "
                    f"{solution.iterations} iterations, so this allocation "
                    "cannot be said to be the fastest-compounding one "
                    "available.",
                )
            if not math.isfinite(solution.objective):
                return no(
                    OptimizationStatus.UNSUPPORTED_PORTFOLIO,
                    "Every allocation the constraints allow contains a session "
                    "at or below a total loss, so there is no portfolio here "
                    "with a defined growth rate.",
                )
        else:
            assert expected_vector is not None
            solution = solver.maximum_sharpe(
                covariance, box, expected_vector, risk_free_rate
            )
    except solver.Infeasible as exc:
        return no(OptimizationStatus.INFEASIBLE, str(exc))
    except (ValueError, ZeroDivisionError, OverflowError) as exc:
        return no(
            OptimizationStatus.SOLVER_FAILED,
            f"The solver could not produce an allocation: {exc}",
        )

    proposed = [0.0 if abs(w) < MINIMUM_WEIGHT else w for w in solution.weights]

    if any(not math.isfinite(w) for w in proposed):
        # A non-finite weight is a solver failure, not a portfolio. Caught here so
        # it never reaches a payload — Starlette encodes with allow_nan=False and
        # the result would be a bare 500 rather than a wrong number.
        return no(
            OptimizationStatus.SOLVER_FAILED,
            "The solver produced a weight that is not a number.",
        )

    warnings: list[str] = []
    if not solution.converged:
        warnings.append(
            f"The solver stopped after {solution.iterations} iterations without "
            "settling. The allocation below satisfies every constraint but may not "
            "be the best one available."
        )

    # ------------------------------------------------- measure both portfolios
    before_vol = volatility_of(state)
    # Cash is the residual, exactly as Phase 4 defines it: `1 - Sigma w`. A cash
    # floor shows up here as a smaller weight total, not as a separate term.
    after_state = state.with_weights(
        proposed,
        cash_weight=1.0 - math.fsum(proposed),
        derived_from="optimizer",
    )
    after_vol = volatility_of(after_state)

    contributions = solver.contributions(proposed, covariance)
    total_contribution = math.fsum(contributions)

    gross = math.fsum(abs(w) for w in proposed)
    if rules.leverage_cap is not None and gross > rules.leverage_cap + 1e-9:
        return no(
            OptimizationStatus.INFEASIBLE,
            f"The best allocation found uses {gross:.1%} gross exposure, above the "
            f"{rules.leverage_cap:.0%} ceiling. Raise the ceiling or relax the "
            "per-holding bounds.",
        )

    turnover = 0.5 * math.fsum(abs(p - c) for p, c in zip(proposed, current))
    if rules.turnover_limit is not None and turnover > rules.turnover_limit + 1e-9:
        return no(
            OptimizationStatus.INFEASIBLE,
            f"Reaching this allocation would turn over {turnover:.1%} of the book, "
            f"above the {rules.turnover_limit:.1%} limit. Nothing here trims the "
            "trade list to fit — a partial move to an optimum is not an optimum.",
        )

    # **The method-specific constraint is verified on the weights actually
    # returned.** `proposed` has had its dust zeroed since the solver ran, and
    # that zeroing moves both the expected return and the volatility a little.
    # Checking the solver's own output rather than this one would certify a
    # portfolio nobody receives -- and the failure would be invisible, because
    # the number the screen prints comes from `proposed`.
    if objective is Objective.MIN_VOLATILITY and expected_vector is not None:
        target = float(params[PARAM_MIN_RETURN])
        reached = math.fsum(w * m for w, m in zip(proposed, expected_vector))
        slack = _limit_tolerance(order, expected_vector)
        if reached < target - slack:
            return no(
                OptimizationStatus.INFEASIBLE,
                f"The best allocation found returns {reached:.4%}, below the "
                f"{target:.4%} asked for. Nothing here lowers the target to fit: "
                "a portfolio that misses the constraint it was built around is "
                "not that portfolio.",
            )
    if objective is Objective.MAX_RETURN and after_vol is not None:
        cap = float(params[PARAM_MAX_VOLATILITY])
        deviations = [math.sqrt(max(0.0, covariance.cells[i][i])) for i in range(order)]
        if after_vol > cap + _limit_tolerance(order, deviations):
            return no(
                OptimizationStatus.INFEASIBLE,
                f"The best allocation found carries {after_vol:.4%} volatility, "
                f"above the {cap:.4%} ceiling. Nothing here raises the ceiling "
                "to fit.",
            )

    before_return = after_return = before_sharpe = after_sharpe = None
    if expected_vector is not None:
        before_return = math.fsum(w * m for w, m in zip(current, expected_vector))
        after_return = math.fsum(w * m for w, m in zip(proposed, expected_vector))
        before_sharpe = solver.sharpe_of(current, covariance, expected_vector, risk_free_rate)
        after_sharpe = solver.sharpe_of(proposed, covariance, expected_vector, risk_free_rate)

    allocations = tuple(
        Allocation(
            ticker=ticker,
            current_weight=current[i],
            proposed_weight=proposed[i],
            risk_contribution=contributions[i],
            risk_share=(
                contributions[i] / total_contribution
                if abs(total_contribution) > 1e-15
                else None
            ),
            expected_return=expected_vector[i] if expected_vector else None,
            locked=ticker in rules.locked,
        )
        for i, ticker in enumerate(state.tickers)
    )

    if unheld:
        warnings.append(
            "Locked but not held: "
            + ", ".join(unheld[:6])
            + ("…" if len(unheld) > 6 else "")
            + ". Nothing was locked for these -- a holding this portfolio does "
            "not carry has no weight to keep, so the lock had no effect."
        )

    findings = _findings(
        objective, allocations, before_vol, after_vol, contributions, rules, turnover
    )

    return OptimizationProposal(
        objective=objective,
        status=OptimizationStatus.OK,
        allocations=allocations,
        cash_weight=1.0 - math.fsum(proposed),
        current_volatility=before_vol,
        proposed_volatility=after_vol,
        current_expected_return=before_return,
        proposed_expected_return=after_return,
        current_sharpe=before_sharpe,
        proposed_sharpe=after_sharpe,
        turnover=turnover,
        gross_exposure=gross,
        constraints=rules,
        return_source=expected.source if expected else None,
        # **Stamped only when the objective actually consulted it.** Three
        # objectives read mu and only one reads a rate, so keying this on the
        # expected-return vector published a literal 0.0 as "Risk-free rate:
        # 0.00%" for minimum volatility and maximum return whenever no curve was
        # stored -- a measured zero and an absent curve wearing one number, in
        # the very table headed "what this proposal assumes". It assumed no such
        # thing.
        risk_free_rate=(
            risk_free_rate
            if (expected_vector is not None and objective.needs_risk_free)
            else None
        ),
        objective_reading=_objective_reading(
            objective,
            matrix,
            current,
            proposed,
            params=params,
            benchmark=benchmark,
            periods=state.conventions.trading_days_per_year,
        ),
        iterations=solution.iterations,
        converged=solution.converged,
        message="",
        findings=findings,
        warnings=tuple(warnings),
        config_hash=config_hash(
            objective, rules, expected, risk_free_rate, stamp, params,
            benchmark=benchmark,
        ),
        compute_ms=int((time.perf_counter() - started) * 1000),
        **stamp,
    )


def _box(state: RiskState, rules: Constraints) -> solver.Box:
    """Fold every constraint into a box plus one equality.

    A locked holding gets identical bounds at the weight it already has, which is
    both how it is enforced and why it needs no separate handling anywhere else.
    """
    total = 1.0 - rules.cash_floor
    lower: list[float] = []
    upper: list[float] = []
    for i, ticker in enumerate(state.tickers):
        if ticker in rules.locked:
            held = state.weights[i]
            lower.append(held)
            upper.append(held)
            continue
        if rules.long_only:
            lower.append(max(0.0, rules.min_weight))
        else:
            # Symmetric bound when shorts are permitted: the maximum size applies
            # to a short leg as well as a long one.
            lower.append(-rules.max_weight)
        upper.append(rules.max_weight)
    return solver.Box(tuple(lower), tuple(upper), total)


def _findings(
    objective: Objective,
    allocations: tuple[Allocation, ...],
    before: float | None,
    after: float | None,
    contributions: list[float],
    rules: Constraints,
    turnover: float,
) -> tuple[dict[str, str], ...]:
    """Deterministic observations. No free-form prose, no model-written sentences.

    Same rule as every earlier phase: a finding is a code and a fixed sentence
    built from measured numbers, so two identical runs say identical things and a
    reader can tell a finding from an opinion.
    """
    out: list[dict[str, str]] = []

    if before is not None and after is not None:
        if after > before:
            out.append(
                {
                    "code": "risk_increased",
                    "text": (
                        f"This allocation is more volatile than the current one — "
                        f"{after:.2%} against {before:.2%}. That is expected when the "
                        f"objective is not minimum variance."
                    ),
                }
            )
        elif before - after > 0.0001:
            out.append(
                {
                    "code": "risk_reduced",
                    "text": (
                        f"Modeled volatility falls from {before:.2%} to {after:.2%}. "
                        "Modeled, at fixed weights — not what the book actually did."
                    ),
                }
            )

    if turnover > 0.30:
        out.append(
            {
                "code": "large_turnover",
                "text": (
                    f"Reaching this allocation means trading {turnover:.1%} of the "
                    "book one way. No cost, tax or market-impact estimate is applied "
                    "to that anywhere in this system."
                ),
            }
        )

    dropped = [a.ticker for a in allocations if a.current_weight != 0 and a.proposed_weight == 0]
    if dropped:
        out.append(
            {
                "code": "positions_removed",
                "text": (
                    f"{len(dropped)} holding(s) go to zero: "
                    + ", ".join(dropped[:8])
                    + ("…" if len(dropped) > 8 else "")
                    + "."
                ),
            }
        )

    at_cap = [
        a.ticker
        for a in allocations
        if not a.locked and abs(a.proposed_weight - rules.max_weight) < 1e-6
    ]
    if at_cap:
        out.append(
            {
                "code": "cap_binding",
                "text": (
                    f"{len(at_cap)} holding(s) sit exactly on the {rules.max_weight:.0%} "
                    "cap, so the cap — not the model — chose their size."
                ),
            }
        )

    if objective is Objective.RISK_PARITY and contributions:
        spread = max(contributions) - min(contributions)
        scale = max(abs(c) for c in contributions) or 1.0
        if spread / scale > 0.01:
            out.append(
                {
                    "code": "parity_not_reached",
                    "text": (
                        "Risk contributions are not equal — a constraint prevented "
                        "it. What is shown is the parity solution scaled into the "
                        "bounds, which is a feasible allocation and not necessarily "
                        "the closest feasible one to equal risk. It is not risk "
                        "parity."
                    ),
                }
            )

    return tuple(out)


def _objective_reading(
    objective: Objective,
    matrix: Sequence[Sequence[float]],
    provided: Sequence[float],
    proposed: Sequence[float],
    *,
    params: Mapping[str, float],
    benchmark: Sequence[float] | None,
    periods: int,
) -> ObjectiveReading | None:
    """What this objective scored, for both books, through ONE function.

    The number a screen shows beside a CVaR proposal is the number the solver
    drove down -- re-evaluated here on the dust-zeroed weights the reader
    actually receives, not read off the solver's last iterate, because those
    differ by the `MINIMUM_WEIGHT` sweep and the figure must belong to the
    allocation beneath it.

    `None` for the mean-variance family: their reading is already the
    volatility, expected return and Sharpe columns, and inventing a fourth
    would be a second name for a number already on the card.
    """
    from ramos.analytics.metrics import historical_cvar
    from ramos.comparison.relative import active_returns, tracking_error

    if not objective.reads_return_matrix or not matrix:
        return None

    def path(weights: Sequence[float]) -> list[float]:
        return solver.portfolio_path(list(weights), matrix)

    if objective is Objective.MIN_CVAR:
        confidence = float(params[PARAM_CVAR_CONFIDENCE])
        return ObjectiveReading(
            label=f"CVaR at {confidence:.4g}",
            # DAILY, and said so. The Risk screen reports this figure daily
            # too, and an expected shortfall does not scale by the square root
            # of time the way a standard deviation does -- so there is nothing
            # to annualize it with that would not be an invention.
            basis="daily",
            provided=historical_cvar(path(provided), confidence),
            proposed=historical_cvar(path(proposed), confidence),
            note=(
                "The average loss on the worst days in this window, at "
                "constant weights rebalanced each session. A daily figure: do "
                "not read it beside an annual volatility."
            ),
        )

    if objective is Objective.MIN_TRACKING_ERROR:
        if not benchmark:
            return None
        return ObjectiveReading(
            label="Tracking error",
            basis="annual",
            provided=tracking_error(
                active_returns(path(provided), list(benchmark)), periods
            ),
            proposed=tracking_error(
                active_returns(path(proposed), list(benchmark)), periods
            ),
            note=(
                "Annualized standard deviation of the difference from the "
                "benchmark, at constant weights. It measures the size of the "
                "difference and says nothing about its direction."
            ),
        )

    if objective is Objective.MAX_GROWTH:

        def growth(weights: Sequence[float]) -> float | None:
            series = path(weights)
            if any(1.0 + r <= solver.LOG_DOMAIN_FLOOR for r in series):
                # Undefined, not very negative. `None` renders as a marked
                # absence; a floor here would print a growth rate for a book
                # that was wiped out.
                return None
            mean_log = math.fsum(math.log(1.0 + r) for r in series) / len(series)
            # Annualized ONCE, by the state's own convention.
            return mean_log * periods

        return ObjectiveReading(
            label="Growth rate",
            basis="annual",
            provided=growth(provided),
            proposed=growth(proposed),
            note=(
                "Annualized mean log growth over this window, at constant "
                "weights rebalanced each session. Realised and in-sample: it "
                "is the best mix for the window it was fitted to, which is not "
                "a forecast."
            ),
        )

    return None


def config_hash(
    objective: Objective,
    rules: Constraints,
    expected: ExpectedReturns | None,
    risk_free_rate: float,
    stamp: Mapping[str, object],
    parameters: Mapping[str, float] | None = None,
    *,
    benchmark: Sequence[float] | None = None,
) -> str:
    """Everything that changes the answer, in one identifier.

    Includes the expected-return *values*, not merely their source: two max-Sharpe
    runs differing only in an assumption must not share a hash, or the stamp would
    say two different proposals were the same computation.
    """
    payload = {
        "optimizer_version": OPTIMIZER_VERSION,
        "objective": objective.value,
        "constraints": rules.as_dict(),
        "risk_free_rate": round(risk_free_rate, 10),
        "parameters": {
            k: round(float(v), 10) for k, v in sorted((parameters or {}).items())
        },
        "expected_source": expected.source.value if expected else None,
        "expected": (
            {k: round(v, 10) for k, v in sorted(expected.values.items())}
            if expected
            else None
        ),
        "risk_config_hash": stamp.get("risk_config_hash", ""),
        "window": [stamp.get("window_start", ""), stamp.get("window_end", "")],
        "observations": stamp.get("observations", 0),
        # **The benchmark's own values, digested.** Without this two
        # tracking-error runs against two different indices share a hash, and
        # the hash is what the adopt note and the form carry -- so the stamp
        # would say two different proposals were the same computation. The
        # series is digested rather than listed because it is thousands of
        # numbers and a hash is what this function returns anyway.
        "benchmark": (
            None
            if not benchmark
            else hashlib.sha256(
                ",".join(f"{r:.10g}" for r in benchmark).encode("utf-8")
            ).hexdigest()[:16]
        ),
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:32]
