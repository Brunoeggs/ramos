"""The efficient frontier: analysis over the optimizer, never a second one.

RC16 Part 3.4. This module adds **no** mathematics. It sweeps
`solver.minimum_volatility_at_return` -- the primitive Part 2 already built and
already ships two objectives on -- across the same feasible set, the same
annualized covariance and the same expected-return vector the proposal beside
it was computed from. If any of those were rebuilt here the chart would be a
different picture wearing the same axes, which is the one failure a frontier
can produce that looks exactly like success.

---------------------------------------------------------------------------
HOW THE GATES ARE SHARED, AND WHY IT IS NOT A SECOND STACK
---------------------------------------------------------------------------

Every safety check that stands between a `RiskState` and a solve lives inside
`engine.optimize`: the state being usable at all, fewer than two holdings, a
singular or near-singular covariance, too few observations for the order, a
minimum weight combined with shorts, and an infeasible box. A module that
swept the solver directly would skip all six and would happily draw a frontier
over a covariance the optimizer itself refuses.

So this does not re-implement them. It **asks the engine**: one
`MIN_VARIANCE` run with the caller's own constraints, whose refusal is adopted
verbatim -- same status, same sentence -- and whose success is the frontier's
own low-volatility endpoint. The box comes from `engine._box`, which is the
one function that turns constraints into a feasible set, and the covariance is
`state.covariance.annualize()`, which is idempotent and is the same single
conversion the engine performs. Nothing here decides anything the optimizer
would decide differently.

---------------------------------------------------------------------------
WHAT IS DRAWN, AND WHAT IS REFUSED
---------------------------------------------------------------------------

**A point that fails is reported, not dropped.** Every requested target
appears in `points` carrying its own status, so a curve with a gap in it says
so rather than closing over the gap. A frontier with no successful point at
all is a refusal, because an empty chart under a legend reads as "this
portfolio has no frontier" rather than as "this did not work".

**Expected returns are required.** The y axis IS the expected return; without
one there is no axis, and a frontier plotted against zero would be a flat line
asserting that every allocation earns nothing.

**A named special point is only drawn when it was actually computed here.**
The maximum-Sharpe marker needs a risk-free rate and is absent without one --
never computed at an assumed zero, which would move the tangency point to
somewhere nobody's curve touches.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from ramos.optimize import solver
from ramos.optimize.types import (
    Constraints,
    ExpectedReturns,
    Objective,
    OptimizationStatus,
)

#: How many points the sweep requests between the two endpoints.
#:
#: Each one is a bisection over warm-started descents, so this is the whole
#: cost of the chart. Twenty-one is enough for a curve to read as a curve at
#: the width this renders at, and small enough that a frontier costs about
#: what one extra optimisation costs.
DEFAULT_POINTS = 21

#: How close two points must be, in expected return, before the second is
#: treated as the same point. Below `MINIMUM_WEIGHT`-scale differences the two
#: allocations are the same allocation and drawing both implies a resolution
#: the sweep does not have.
SAME_POINT = 1e-9


@dataclass(frozen=True, slots=True)
class FrontierPoint:
    """One requested return target, and what came back for it."""

    target: float
    status: OptimizationStatus
    expected_return: float | None = None
    volatility: float | None = None
    weights: tuple[float, ...] = ()
    converged: bool = True
    message: str = ""

    @property
    def ok(self) -> bool:
        return self.status is OptimizationStatus.OK

    def as_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "status": self.status.value,
            "expected_return": self.expected_return,
            "volatility": self.volatility,
            "converged": self.converged,
            "message": self.message,
        }


@dataclass(frozen=True, slots=True)
class FrontierMarker:
    """A named portfolio drawn against the curve.

    `inside` is whether it satisfies the very constraints the curve was drawn
    under. A provided portfolio often does not -- it may hold more than the cap
    now set, or carry a short -- and such a marker sits off the curve by
    construction. Saying so is the difference between a disclosure and what
    looks like a plotting bug.
    """

    key: str
    label: str
    expected_return: float | None = None
    volatility: float | None = None
    inside: bool = True
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "expected_return": self.expected_return,
            "volatility": self.volatility,
            "inside": self.inside,
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class Frontier:
    """The curve, its markers, and the identity of the analysis that made it."""

    status: OptimizationStatus
    message: str = ""
    points: tuple[FrontierPoint, ...] = ()
    markers: tuple[FrontierMarker, ...] = ()
    #: The stamp of the proposal this explains. A frontier whose hash differs
    #: from the proposal beside it was computed in a different analysis, and
    #: `pipeline.optimize.run` refuses to render the pair.
    context_hash: str = ""
    config_hash: str = ""
    return_source: str = ""
    #: **DERIVED FROM WHAT WAS CONSUMED, not echoed from the caller.**
    #:
    #: `context_hash` above is handed in and stored, so comparing it against
    #: the value that was handed in proves nothing -- a check that cannot fail
    #: is worse than no check, because it reads like one. These three are read
    #: off the `RiskState` this curve was actually built from, and
    #: `pipeline.optimize.run` compares them against the same three the ENGINE
    #: stamped on the proposal. Hand the frontier a different state and they
    #: disagree.
    risk_config_hash: str = ""
    window_start: str = ""
    window_end: str = ""

    @property
    def ok(self) -> bool:
        return self.status is OptimizationStatus.OK

    @property
    def drawn(self) -> tuple[FrontierPoint, ...]:
        return tuple(p for p in self.points if p.ok)

    @property
    def failed(self) -> tuple[FrontierPoint, ...]:
        return tuple(p for p in self.points if not p.ok)

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "message": self.message,
            "points": [p.as_dict() for p in self.points],
            "markers": [m.as_dict() for m in self.markers],
            "context_hash": self.context_hash,
            "config_hash": self.config_hash,
            "return_source": self.return_source,
        }


def _identity(state: Any) -> dict[str, str]:
    """The stamp of the risk model and window a curve was measured on.

    Read off the state, so it describes what was CONSUMED. The engine puts the
    same three on every proposal, which is what lets `pipeline.optimize.run`
    compare them and have the comparison mean something.
    """
    days = getattr(state, "days", ()) or ()
    return {
        "risk_config_hash": state.conventions.config_hash(),
        "window_start": days[0].isoformat() if days else "",
        "window_end": days[-1].isoformat() if days else "",
    }


def _refuse(
    status: OptimizationStatus, message: str, state: Any = None, **stamp: str
) -> Frontier:
    """A refusal that still carries its identity.

    **The stamp belongs on a refusal too**, and leaving it off was a defect:
    `run` compares the curve's identity against the proposal's, so a refusal
    with an empty stamp read as a curve from a different analysis and turned
    an ordinary, correct refusal -- no expected returns, say, which is the
    NORMAL case for the three objectives that need none -- into a crash on a
    page whose proposal was perfectly good.
    """
    return Frontier(
        status=status,
        message=message,
        **stamp,
        **(_identity(state) if state is not None else {}),
    )


def _inside(weights: Sequence[float], box: solver.Box) -> bool:
    if len(weights) != len(box.lower):
        return False
    if abs(math.fsum(weights) - box.total) > 1e-6:
        return False
    return all(
        low - 1e-9 <= w <= high + 1e-9
        for w, low, high in zip(weights, box.lower, box.upper)
    )


def volatility_of(
    weights: Sequence[float], cells: Sequence[Sequence[float]]
) -> float | None:
    """`sqrt(w'Sw)`, or `None` when the variance is not a number.

    **`max(0.0, nan)` IS `0.0` IN PYTHON**, so the obvious floor-at-zero guard
    turns an unmeasurable portfolio into the least volatile one on the chart --
    plotted at the origin, which is exactly where a reader looks for the best
    answer. `None` instead, which renders as a marked absence.

    Module level rather than a closure inside `build` precisely so this can be
    tested: the path is unreachable through `build` today, because `validity`
    refuses a non-finite covariance before any sweep starts, and a guard that
    no test can reach is a guard nobody can show works.
    """
    raw = solver.variance(list(weights), cells)
    if not math.isfinite(raw):
        return None
    return math.sqrt(max(0.0, raw))


def _post_solve(
    weights: Sequence[float],
    rules: Constraints,
    provided: Sequence[float] | None,
) -> str:
    """The checks a box cannot express, applied per frontier point.

    Returns the reason this point fails one, or `""`. Mirrors what
    `engine.optimize` does after its own solve: a leverage ceiling bounds the
    sum of MAGNITUDES, which is not a box constraint, and a turnover limit is
    measured against the book the reader already holds.
    """
    if rules.leverage_cap:
        gross = math.fsum(abs(w) for w in weights)
        if gross > rules.leverage_cap + 1e-6:
            return (
                f"Gross exposure {gross:.2f} is above the leverage ceiling "
                f"{rules.leverage_cap:.2f}."
            )
    if rules.turnover_limit and provided is not None and len(provided) == len(weights):
        moved = math.fsum(abs(a - b) for a, b in zip(weights, provided)) / 2.0
        if moved > rules.turnover_limit + 1e-6:
            return (
                f"Reaching this point moves {moved:.1%} of the book, above the "
                f"turnover limit {rules.turnover_limit:.1%}."
            )
    return ""


def build(
    state: Any,
    rules: Constraints | None = None,
    expected: ExpectedReturns | None = None,
    *,
    points: int = DEFAULT_POINTS,
    risk_free_rate: float | None = None,
    provided_weights: Sequence[float] | None = None,
    proposed_weights: Sequence[float] | None = None,
    proposed_label: str = "Proposed Portfolio",
    context_hash: str = "",
    config_hash: str = "",
) -> Frontier:
    """Sweep the frontier for one state, under one set of constraints."""
    # Imported here rather than at module scope: `engine` imports `solver` and
    # this module, imported from `engine`, would close the circle.
    from ramos.optimize import engine

    rules = rules or Constraints()

    stamp = {"context_hash": context_hash, "config_hash": config_hash}

    if expected is None:
        return _refuse(
            OptimizationStatus.MISSING_EXPECTED_RETURNS,
            "A frontier plots expected return against volatility, and no "
            "expected returns are available for this window. The axis would "
            "have to be invented.",
            state,
            **stamp,
        )

    # ------------------------------------------------ the gates, via the engine
    #
    # ONE `MIN_VARIANCE` run. Its refusal is this frontier's refusal, verbatim,
    # so there is no arrangement in which the chart draws a curve the optimizer
    # beside it would not solve. Its success is the low-volatility endpoint.
    floor = engine.optimize(state, Objective.MIN_VARIANCE, constraints=rules)
    if not floor.is_ok:
        return _refuse(floor.status, floor.message, state, **stamp)

    vector = expected.vector(state.tickers)
    if vector is None:
        missing = [t for t in state.tickers if t not in expected.values]
        return _refuse(
            OptimizationStatus.MISSING_EXPECTED_RETURNS,
            "No expected return for "
            + ", ".join(missing or list(state.tickers))
            + ". A blank is not a zero, and a frontier missing one asset's "
            "return is a frontier for a different universe.",
            state,
            **stamp,
        )

    box = engine._box(state, rules)
    # Idempotent, and the same single conversion `engine.optimize` performs.
    # The y axis is an ANNUAL expected return, so the x axis must be an annual
    # volatility; a periodic matrix here is the factor-of-252 defect this
    # codebase already shipped once in a Sharpe ratio.
    covariance = state.covariance.annualize()
    cells = [list(row) for row in covariance.cells]

    def vol_of(weights: Sequence[float]) -> float | None:
        return volatility_of(weights, cells)

    low_weights = [a.proposed_weight for a in floor.allocations]
    low_return = solver.expected_of(low_weights, vector)
    high_return = solver.reachable_return(box, vector)

    span = high_return - low_return
    requested = max(2, int(points))
    if span <= SAME_POINT:
        # Not a failure: every feasible portfolio carries the same expected
        # return, so the frontier is a single point and saying so is the
        # honest answer. Drawing twenty-one copies of it would imply a shape.
        targets = [low_return]
    else:
        targets = [
            low_return + span * i / (requested - 1) for i in range(requested)
        ]

    # **ONE SWEEP, NOT N INDEPENDENT SOLVES**, and it is the same solve.
    #
    # `minimum_volatility_sweep` answers exactly what
    # `minimum_volatility_at_return` answers for each target -- same objective,
    # same box, same bisection criterion, same tolerance, same refusal against
    # `reachable_return`. What it does not do is re-solve minimum variance and
    # re-derive a lambda bracket from scratch a hundred times over, which is
    # what made the hundred-point laboratory take 94.6 seconds on a twelve
    # security book. Targets are generated above in order, which is merely
    # interpolated independently against one shared ladder.
    # No `try` around the whole sweep. It isolates each target itself, so one
    # pathological point costs one point -- wrapping the lot would mean a
    # single bad target removed the entire curve, which is a far larger claim
    # than a gap in it.
    answers = solver.minimum_volatility_sweep(
        covariance,
        box,
        vector,
        targets,
        # This function discards the whole curve if any single target fails,
        # so there is nothing to be gained by solving the ones after it.
        stop_on_failure=True,
    )

    built: list[FrontierPoint] = []
    for target, (answer, refusal, outcome) in zip(targets, answers):
        if answer is None:
            # **A failure and an absence are different statuses**, and the
            # sweep says which this is rather than leaving the caller to guess.
            # Collapsing a numerical stall into INFEASIBLE would tell a reader
            # their constraints cannot reach a return that they can.
            built.append(
                FrontierPoint(
                    target=target,
                    status=(
                        OptimizationStatus.INFEASIBLE
                        if outcome == solver.OUTCOME_INFEASIBLE
                        else OptimizationStatus.SOLVER_FAILED
                    ),
                    converged=outcome != solver.OUTCOME_STALLED,
                    message=refusal or "This target could not be solved.",
                )
            )
            continue
        weights = [
            0.0 if abs(w) < engine.MINIMUM_WEIGHT else w for w in answer.weights
        ]
        if any(not math.isfinite(w) for w in weights):
            built.append(
                FrontierPoint(
                    target=target,
                    status=OptimizationStatus.SOLVER_FAILED,
                    message="The solver produced a weight that is not a number.",
                )
            )
            continue
        volatility = vol_of(weights)
        if volatility is None:
            built.append(
                FrontierPoint(
                    target=target,
                    status=OptimizationStatus.SOLVER_FAILED,
                    message="This point's volatility is not a number.",
                )
            )
            continue
        if not answer.converged:
            # **AN UNCONVERGED POINT IS NOT A SOLVED POINT.** It used to be
            # drawn on the curve and counted in "N of M points solved", under
            # a sentence promising every portfolio on the curve satisfies the
            # constraints. It satisfies them; it is simply not the best one at
            # that target, which is the whole claim a frontier makes.
            built.append(
                FrontierPoint(
                    target=target,
                    status=OptimizationStatus.SOLVER_FAILED,
                    converged=False,
                    message="The solver did not settle at this target.",
                )
            )
            continue
        broken = _post_solve(weights, rules, provided_weights)
        if broken:
            # The checks `engine.optimize` applies AFTER a solve, applied here
            # too. They are not box constraints -- a leverage ceiling bounds a
            # sum of magnitudes and a turnover limit is relative to the book
            # you started from -- so the sweep cannot honour them and can only
            # report which points miss them. Dropping such a point silently
            # while the screen claims the curve respects the proposal's
            # constraints is the disagreement this exists to prevent.
            built.append(
                FrontierPoint(
                    target=target,
                    status=OptimizationStatus.INFEASIBLE,
                    # Worded so the refusal above reads truthfully. This point
                    # WAS solved; what it failed is a limit a box cannot carry
                    # -- a leverage ceiling bounds a sum of magnitudes, and a
                    # turnover limit is measured against the book you hold --
                    # so calling it unsolved would be a false reason attached
                    # to a real portfolio.
                    message=f"it breaches a limit this frontier was drawn "
                    f"under: {broken.rstrip('. ')}",
                )
            )
            continue
        built.append(
            FrontierPoint(
                target=target,
                status=OptimizationStatus.OK,
                expected_return=solver.expected_of(weights, vector),
                volatility=volatility,
                weights=tuple(weights),
                converged=True,
            )
        )

    # ========================================================================
    # **A FRONTIER IS ALL OF ITS POINTS, OR IT IS NOT A FRONTIER.**
    #
    # This replaces reporting "97 solved, 3 refused" under a heading promising
    # a hundred. A curve with holes in it is not the constrained efficient
    # frontier; it is most of one, and a reader cannot tell which part is
    # missing or whether the shape they are reading across a gap is real. The
    # Transition Map makes that worse rather than better -- a missing column
    # is a portfolio that does not exist, and the composition either side of
    # it is not continuous across it.
    #
    # So the whole figure refuses, with the count and the reason, and the
    # reader gets an explicit unavailable state instead of a partial one
    # wearing a complete one's name. Nothing is interpolated, substituted,
    # duplicated or relaxed to reach the count.
    #
    # It applies to the twenty-one-point curve beside a proposal as well as to
    # the hundred-point laboratory. The argument does not depend on the number.
    unsolved = [p for p in built if not p.ok]
    if unsolved:
        # **THE FIRST ONE THAT FAILED, not the first of a preferred kind.**
        #
        # Preferring an INFEASIBLE point put the most alarming available
        # sentence on screen whichever point actually stopped the sweep -- and
        # since a stall could be mislabelled as infeasibility one layer down,
        # that was a false reason outranking a true one. The sweep stops at
        # the first failure, so the first unsolved point IS the cause.
        first = unsolved[0]
        # Messages here are sentences from several places and some already end
        # in a full stop. Embedding one mid-sentence gave "because The solver
        # did not settle at this target.. A curve drawn...".
        why = (first.message or "the solver gave no reason").rstrip(". ")
        why = why[:1].lower() + why[1:] if why else why
        if len(unsolved) == len(built):
            # Nothing solved at all, so there is no "rest" to describe and no
            # target worth singling out: one cause, stated once.
            message = f"This frontier could not be built: {why}."
        else:
            message = (
                f"This frontier could not be completed: {len(unsolved)} of "
                f"the {len(built)} portfolios it is drawn from could not be "
                f"solved, the first at a target of {first.target:.2%} because "
                f"{why}. A curve drawn from the rest would carry gaps that "
                "nothing on the chart could show, so none is drawn."
            )
        return _refuse(first.status, message, state, **stamp)


    if len(built) < requested:
        # The degenerate frontier: every feasible portfolio carries the same
        # expected return, so there is one point rather than a curve. Caught
        # here as well as above because that branch produces a SOLVED point,
        # and one solved point is not the hundred this was asked for.
        return _refuse(
            OptimizationStatus.SOLVER_FAILED,
            "The calmest portfolio these constraints allow and the "
            "highest-returning one carry the same expected return, so this "
            "frontier is a single position rather than a curve and no range "
            "of portfolios can be drawn along it. Usually that means every "
            "allowed portfolio earns the same; it also happens when one "
            "holding is both the calmest and the richest.",
            state,
            **stamp,
        )

    # **N POINTS MEANS N DIFFERENT PORTFOLIOS.**
    #
    # `SAME_POINT` guards the whole span, not the spacing between targets, so
    # a span just above it divides into steps finer than the solver's own
    # tolerance: every target then resolves to the same portfolio, each one
    # genuinely solved and genuinely counted, and the table shows a hundred
    # rows of one allocation under a heading promising a range. Counting is
    # not the same as distinguishing, and a count is what the caller checks.
    spread = {
        (
            round(p.expected_return or 0.0, 10),
            round(p.volatility or 0.0, 10),
        )
        for p in built
    }
    if len(spread) < len(built):
        return _refuse(
            OptimizationStatus.SOLVER_FAILED,
            f"Only {len(spread)} genuinely different portfolios lie on this "
            f"frontier, fewer than the {len(built)} it would be drawn from, "
            "so the range it covers is too narrow to divide that finely. "
            "Nothing is repeated to make up the count.",
            state,
            **stamp,
        )

    markers: list[FrontierMarker] = []
    if provided_weights is not None:
        markers.append(
            FrontierMarker(
                key="provided",
                label="Provided Portfolio",
                expected_return=solver.expected_of(list(provided_weights), vector),
                volatility=vol_of(provided_weights),
                inside=_inside(provided_weights, box),
                note=(
                    ""
                    if _inside(provided_weights, box)
                    else "Outside the limits this frontier was drawn under, so "
                    "it sits off the curve."
                ),
            )
        )
    if proposed_weights is not None:
        markers.append(
            FrontierMarker(
                key="proposed",
                label=proposed_label,
                expected_return=solver.expected_of(list(proposed_weights), vector),
                volatility=vol_of(proposed_weights),
                inside=_inside(proposed_weights, box),
            )
        )
    markers.append(
        FrontierMarker(
            key="min_variance",
            label="Minimum variance",
            expected_return=low_return,
            volatility=vol_of(low_weights),
        )
    )
    if risk_free_rate is not None:
        # **Only with a real rate.** The tangency point is a function of it, so
        # computing one at an assumed zero would put a named marker somewhere
        # no curve touches and label it the best risk-adjusted portfolio.
        try:
            tangency = solver.maximum_sharpe(
                covariance, box, vector, risk_free_rate
            )
        except (solver.Infeasible, ValueError, ZeroDivisionError, OverflowError):
            tangency = None
        if tangency is not None and tangency.converged:
            markers.append(
                FrontierMarker(
                    key="max_sharpe",
                    label="Maximum Sharpe",
                    expected_return=solver.expected_of(
                        list(tangency.weights), vector
                    ),
                    volatility=vol_of(tangency.weights),
                )
            )
        else:
            # **NAMED, NOT DROPPED.** A marker that simply vanishes is
            # indistinguishable from one nobody asked for, and this one is
            # the point a reader most expects to find on a frontier.
            markers.append(
                FrontierMarker(
                    key="max_sharpe",
                    label="Maximum Sharpe",
                    note="Could not be solved for this analysis.",
                )
            )

    return Frontier(
        status=OptimizationStatus.OK,
        points=tuple(built),
        markers=tuple(markers),
        context_hash=context_hash,
        config_hash=config_hash,
        return_source=expected.source.value if expected.source else "",
        **_identity(state),
    )
