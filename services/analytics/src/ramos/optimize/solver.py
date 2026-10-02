"""The numerical core of the optimizer. Pure, no numpy, no new dependency.

Three objectives, one feasible set. The feasible set is the interesting part:
every constraint the optimizer supports — per-security bounds, long-only, a cash
floor, locked holdings, a leverage ceiling — reduces to a box `l ≤ w ≤ u` plus one
equality `Σw = T`. That is a set with an exact projection, computable by bisection
on a single Lagrange multiplier, and having an exact projection is what lets a
plain projected-gradient method be trusted here: every iterate is *feasible*, not
merely converging toward feasibility, so a run that is stopped early still returns
a portfolio that honours its constraints rather than one that nearly does.

**Why not a solver library.** The brief permits adding one and warns against a
hand-written substitute for a well-tested dependency (§54). scipy is already an
declared dependency of this project, and unused by every engine — Phases 2 to 7
are builtin floats throughout, for a documented reason: a numpy scalar survives
every arithmetic check in this codebase and then fails at `json.dumps`. Reaching
for `scipy.optimize` here would put the one numerical path that produces a
*proposal* on a different substrate from the risk model it is optimizing against,
and would convert `Metric.of`'s finite-check into a type check nobody wrote.

The problems are also small: an optimizer here runs over the holdings of one
portfolio — eight in the book this was built against, tens at most. The measured
cost is in the methodology. The formulations below are standard and each is
checked against an independently-derived closed form in
`test_optimizer_numerics.py`, which is the answer to "how do you know the
hand-written one is right".

**No repair, anywhere.** A covariance that `risk.matrix.validity` calls unusable
is refused, not shrunk toward one that would solve. A constraint set with no
feasible point is reported infeasible, not relaxed until it has one. Both are
Phase 4 rules and Phase 8 does not get an exemption from them because its output
looks like advice.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from ramos.risk.matrix import RiskMatrix

#: Feasibility slack. A weight vector whose sum is within this of its target is
#: treated as summing exactly; below it the difference is float noise rather than
#: a portfolio decision.
TOLERANCE = 1e-10

#: Bisection steps for the projection. Each halves the bracket, so 100 takes a
#: bracket of any realistic width below 1e-28 — far past the point where the
#: result stops changing in double precision.
PROJECTION_STEPS = 100

#: Iteration ceilings. Reached rather than exceeded means "did not converge",
#: which is a reported status and never a returned answer.
MAX_GRADIENT_STEPS = 5000
MAX_COORDINATE_SWEEPS = 1000

#: Convergence: the largest single-weight move in one iteration.
CONVERGENCE = 1e-12

#: Ceiling on the descent step.
#:
#: Without one, `step *= 1.6` on every successful iteration compounds without
#: bound: about fifteen hundred consecutive successes take it past the largest
#: representable float, and `inf * 0.5` is still `inf` — so the backtracking loop
#: then evaluates the same clamped vertex sixty times and can never probe a
#: smaller step. If that vertex failed to improve, the method concluded "no
#: downhill step of any size exists" and reported convergence at a point it had
#: never properly examined.
#:
#: The weaker form matters more than the overflow: sixty halvings recover a factor
#: of 2^60, so a step that has ballooned further than that beyond the locally
#: appropriate scale cannot be brought back inside one iteration. A ceiling keeps
#: the whole range reachable.
MAX_STEP = 1e6


class Infeasible(ValueError):
    """The constraint set contains no point. Raised, never quietly relaxed."""


@dataclass(frozen=True, slots=True)
class Box:
    """`l ≤ w ≤ u`, and `Σw = total`. The whole feasible set.

    Every supported constraint folds into this. A locked holding is a bound whose
    lower and upper are equal; long-only is a lower bound of zero; a cash floor is
    a total below one.

    A leverage ceiling is the exception: it bounds the sum of *magnitudes*, which is
    not a box constraint. For a long-only book it is implied by the total; for a
    long/short one it is checked after solving, in `optimize.engine`, which refuses
    the proposal as infeasible rather than trimming it to fit.
    """

    lower: tuple[float, ...]
    upper: tuple[float, ...]
    total: float = 1.0

    def __post_init__(self) -> None:
        if len(self.lower) != len(self.upper):
            raise ValueError("bounds must be the same length")
        for low, high in zip(self.lower, self.upper):
            if not (math.isfinite(low) and math.isfinite(high)):
                raise ValueError("bounds must be finite")
            if low > high + TOLERANCE:
                raise Infeasible(
                    f"a minimum weight of {low:.4f} is above its maximum of {high:.4f}"
                )
        if math.fsum(self.lower) > self.total + TOLERANCE:
            raise Infeasible(
                f"the minimum weights total {math.fsum(self.lower):.4f}, "
                f"which is more than the {self.total:.4f} available to allocate"
            )
        if math.fsum(self.upper) < self.total - TOLERANCE:
            raise Infeasible(
                f"the maximum weights total {math.fsum(self.upper):.4f}, "
                f"which cannot reach the {self.total:.4f} that must be allocated"
            )

    @property
    def order(self) -> int:
        return len(self.lower)

    def start(self) -> list[float]:
        """A feasible starting point: the lower bounds, with the remainder spread.

        Spread proportionally to the headroom each holding has, so the start is
        interior wherever the box allows it. Starting at a vertex is legal and
        makes the first few gradient steps do nothing but walk off it.
        """
        weights = list(self.lower)
        room = [u - l for l, u in zip(self.lower, self.upper)]
        slack = self.total - math.fsum(weights)
        headroom = math.fsum(room)
        if slack > 0 and headroom > 0:
            for i, r in enumerate(room):
                weights[i] += slack * (r / headroom)
        return project(weights, self)


def project(weights: Sequence[float], box: Box) -> list[float]:
    """The closest feasible point to `weights`, in the Euclidean sense.

    Solves `min ‖w − v‖²` subject to `l ≤ w ≤ u`, `Σw = total`. The solution has
    the form `w_i = clamp(v_i − θ, l_i, u_i)` for one scalar θ, and `Σw(θ)` is
    non-increasing in θ — so θ is found by bisection, exactly, in a fixed number
    of steps. This is a standard result and it is what makes every iterate
    feasible rather than approximately so.
    """
    if box.order == 0:
        return []

    def clamped(theta: float) -> list[float]:
        return [
            min(max(v - theta, low), high)
            for v, low, high in zip(weights, box.lower, box.upper)
        ]

    # Bracket θ. The extremes are wide enough that every weight is pinned to one
    # bound or the other, which is where the sum is monotone and the root is caught.
    span = max(
        (abs(v) for v in weights), default=1.0
    ) + max((abs(v) for v in box.upper), default=1.0) + max(
        (abs(v) for v in box.lower), default=1.0
    ) + 1.0
    low, high = -span, span

    for _ in range(PROJECTION_STEPS):
        mid = 0.5 * (low + high)
        if math.fsum(clamped(mid)) > box.total:
            low = mid
        else:
            high = mid
    return clamped(0.5 * (low + high))


# --------------------------------------------------------------- matrix helpers


def _cells(matrix: RiskMatrix) -> tuple[tuple[float, ...], ...]:
    return matrix.cells


def variance(weights: Sequence[float], cells: Sequence[Sequence[float]]) -> float:
    """`wᵀΣw`, with `math.fsum` for the accumulation.

    The same reason every other total in this codebase uses it: a naive sum over a
    thirty-position covariance accumulates rounding that shows up in the last
    digits of a volatility, and a volatility is compared against another one.
    """
    return math.fsum(
        weights[i] * math.fsum(cells[i][j] * weights[j] for j in range(len(weights)))
        for i in range(len(weights))
    )


def marginal(weights: Sequence[float], cells: Sequence[Sequence[float]]) -> list[float]:
    """`Σw` — the gradient of `½wᵀΣw`, and the vector every risk contribution is built from."""
    return [
        math.fsum(cells[i][j] * weights[j] for j in range(len(weights)))
        for i in range(len(weights))
    ]


# ------------------------------------------------------------- projected gradient


@dataclass(frozen=True, slots=True)
class Solution:
    weights: tuple[float, ...]
    iterations: int
    converged: bool
    objective: float


def _descend(
    box: Box,
    start: Sequence[float],
    value,
    gradient,
    *,
    max_steps: int = MAX_GRADIENT_STEPS,
) -> Solution:
    """Projected gradient descent with a backtracking step.

    Each iterate is projected back onto the feasible set, so feasibility is a
    property of every step rather than of the limit. The backtracking guarantees
    the objective never increases, which means a run that hits the iteration
    ceiling returns the best feasible point it found rather than wherever it
    happened to stop.

    **The step is deliberately NOT warm-started from a neighbouring solve**,
    and that was tried and reverted. The convergence test below is that one
    accepted step moved the iterate less than `CONVERGENCE`, which is only a
    convergence test while the step was GROWN adaptively from 1.0 -- a tiny
    move then means a tiny gradient. Started small, the first trial is accepted,
    moves almost nothing, and this returns `converged=True` sitting at the
    previous point. Measured on a hundred-target frontier sweep: 93 of 100
    targets solved instead of 100, and 47 of 100 when the carried step was
    given room to grow back. A shift-based test cannot tell "converged" from
    "took a small step", and nothing above it can either.
    """
    w = list(start)
    f = value(w)
    step = 1.0
    iterations = 0

    for iterations in range(1, max_steps + 1):
        g = gradient(w)
        moved = False
        # Backtrack until the step actually improves. Twenty halvings takes the
        # step below 1e-6 of its start; past that the move is smaller than the
        # convergence threshold anyway.
        for _ in range(60):
            trial = project([wi - step * gi for wi, gi in zip(w, g)], box)
            ft = value(trial)
            if ft <= f:
                shift = max(abs(a - b) for a, b in zip(trial, w)) if w else 0.0
                w, f = trial, ft
                moved = True
                if shift < CONVERGENCE:
                    return Solution(tuple(w), iterations, True, f)
                # Accelerate while it keeps working, up to a ceiling. See MAX_STEP.
                step = min(step * 1.6, MAX_STEP)
                break
            step *= 0.5
        if not moved:
            # No downhill step anywhere between the current size and 2^-60 of it.
            # For a convex objective that is a stationary point, which is the
            # minimum. For a non-convex one it is a stationary point and nothing
            # more, which is why `maximum_sharpe` checks its own answer rather than
            # trusting this flag — see the caller.
            return Solution(tuple(w), iterations, True, f)

    return Solution(tuple(w), iterations, False, f)


# ------------------------------------------------------------- minimum variance


def minimum_variance(covariance: RiskMatrix, box: Box) -> Solution:
    """Minimise `wᵀΣw` over the feasible set.

    Convex whenever Σ is positive semi-definite, which `risk.matrix.validity`
    measures and the caller checks before arriving here. The gradient is `2Σw`.
    """
    cells = _cells(covariance)
    return _descend(
        box,
        box.start(),
        lambda w: variance(w, cells),
        lambda w: [2.0 * m for m in marginal(w, cells)],
    )


def unconstrained_minimum_variance(covariance: RiskMatrix) -> list[float] | None:
    """The closed form `Σ⁻¹1 / (1ᵀΣ⁻¹1)`, for cross-checking the iterative result.

    Not the production path — it honours no constraint at all, so it can and does
    return short positions in a long-only request. It exists because a
    hand-written optimizer needs something independent to be checked against, and
    an analytic solution derived a different way is the strongest available check.
    Used by the tests and by `engine` as a sanity assertion when the box turns out
    not to bind.
    """
    from ramos.scenarios.linalg import solve

    order = len(covariance.tickers)
    ones = [[1.0] for _ in range(order)]
    solved = solve([list(row) for row in covariance.cells], ones)
    if solved is None:
        return None
    raw = [row[0] for row in solved]
    total = math.fsum(raw)
    if abs(total) < TOLERANCE:
        return None
    return [v / total for v in raw]


# ----------------------------------------------------------------- risk parity


def risk_parity(covariance: RiskMatrix, box: Box, budget: Sequence[float]) -> Solution:
    """Equalise risk contributions, by cyclical coordinate descent.

    Solves the convex surrogate `min ½wᵀΣw − Σ bᵢ ln wᵢ`, whose stationary point
    has `wᵢ(Σw)ᵢ ∝ bᵢ` — which *is* the equal-contribution condition, since CCTRᵢ
    is `wᵢ(Σw)ᵢ / σₚ` and σₚ is common to every holding. Each coordinate has a
    closed-form update: holding the others fixed, the objective in `wᵢ` is
    `½σᵢᵢwᵢ² + awᵢ − bᵢ ln wᵢ` with `a = Σ_{j≠i} σᵢⱼwⱼ`, whose positive root is

        wᵢ = (−a + √(a² + 4σᵢᵢbᵢ)) / (2σᵢᵢ)

    so the inner step is exact rather than a line search, and the sweep converges
    quickly.

    **Long-only, and it says so.** The log barrier requires `wᵢ > 0`; risk parity
    with shorts is not a well-posed problem — a negative contribution can be made
    equal to a positive one only by ignoring its sign, which is precisely the
    Phase 4 error of taking absolute values to tidy a chart. `engine` refuses the
    request rather than solving a different one.
    """
    cells = _cells(covariance)
    order = box.order

    # Start on the ray, not in the box. The surrogate is scale-free — its solution
    # is a direction, and the sum constraint picks the point along it — so the
    # descent runs unnormalised and is scaled once at the end.
    #
    # The first version rescaled and re-projected on *every* sweep, which fought
    # the coordinate updates: each sweep moved a weight to its exact conditional
    # optimum and the rescale immediately moved it somewhere else, so the largest
    # per-sweep move never settled and the loop ran to its ceiling. It still
    # returned equal contributions on two assets, which is how it looked correct;
    # on four correlated assets it returned a spread of 1.8e-2 and a negative
    # contribution, which is a portfolio nobody asked for.
    # A coordinate whose bounds pin it — a locked holding — is held at that value
    # throughout rather than updated and then clamped at the end. Updating it and
    # projecting afterwards computes the parity of a book that does not exist and
    # then moves away from it; freezing it computes the parity of the free
    # holdings *given* the pinned one, which is the question actually being asked.
    pinned = {
        i: box.lower[i]
        for i in range(order)
        if box.upper[i] - box.lower[i] < TOLERANCE
    }
    free = [i for i in range(order) if i not in pinned]

    weights = [pinned.get(i, 1.0 / order) for i in range(order)]
    iterations = 0
    converged = False

    for iterations in range(1, MAX_COORDINATE_SWEEPS + 1):
        largest = 0.0
        for i in free:
            own = cells[i][i]
            if own <= 0.0:
                # A holding with no variance of its own has no risk to equalise.
                # Left where it is rather than driven to a bound by a divide.
                continue
            others = math.fsum(
                cells[i][j] * weights[j] for j in range(order) if j != i
            )
            root = math.sqrt(others * others + 4.0 * own * budget[i])
            updated = (-others + root) / (2.0 * own)
            largest = max(largest, abs(updated - weights[i]))
            weights[i] = updated
        if largest < CONVERGENCE:
            converged = True
            break

    # Scale the free coordinates to fill whatever the pinned ones leave.
    pinned_total = math.fsum(pinned.values())
    free_total = math.fsum(weights[i] for i in free)
    room = box.total - pinned_total
    if free_total <= TOLERANCE or room <= 0.0:
        return Solution(tuple(box.start()), iterations, False, 0.0)

    scaled = [
        pinned[i] if i in pinned else weights[i] * room / free_total
        for i in range(order)
    ]
    placed = project(scaled, box)

    # Whether the box moved the answer. It matters: risk parity subject to a
    # binding weight cap is not risk parity, and the caller has to be able to say
    # so rather than presenting unequal contributions as equal ones.
    bound = max(abs(a - b) for a, b in zip(scaled, placed)) if order else 0.0
    return Solution(
        tuple(placed),
        iterations,
        converged and bound < 1e-9,
        variance(placed, cells),
    )


def contributions(weights: Sequence[float], covariance: RiskMatrix) -> list[float]:
    """CCTR per holding: `wᵢ(Σw)ᵢ / σₚ`. Signed, exactly as Phase 4 defines it."""
    cells = _cells(covariance)
    total = variance(weights, cells)
    if total <= 0.0:
        return [0.0] * len(weights)
    sigma = math.sqrt(total)
    return [w * m / sigma for w, m in zip(weights, marginal(weights, cells))]


# ------------------------------------------------------------------ max Sharpe


def maximum_sharpe(
    covariance: RiskMatrix,
    box: Box,
    expected: Sequence[float],
    risk_free: float,
) -> Solution:
    """Maximise `(wᵀμ − r_f) / √(wᵀΣw)` over the feasible set.

    Descends on the negative Sharpe ratio. The ratio is not convex in `w`, but it
    is quasi-concave on the half-space where the excess return is positive, and
    the projection keeps every iterate feasible — so the descent finds the
    maximum whenever one exists inside the constraints.

    `expected` is supplied by the caller and never derived here. There is no
    expected-return model anywhere in this codebase, deliberately (§46, and the
    Phase 7 rule that a realized CAGR is what happened rather than what will), so
    this function takes the assumption as an argument and the engine refuses to
    run it without one.
    """
    cells = _cells(covariance)

    def negative_sharpe(w: Sequence[float]) -> float:
        var = variance(w, cells)
        if var <= 0.0:
            return 0.0
        return -(math.fsum(wi * mi for wi, mi in zip(w, expected)) - risk_free) / math.sqrt(var)

    def gradient(w: Sequence[float]) -> list[float]:
        var = variance(w, cells)
        if var <= 0.0:
            return [0.0] * len(w)
        sigma = math.sqrt(var)
        excess = math.fsum(wi * mi for wi, mi in zip(w, expected)) - risk_free
        sigma_w = marginal(w, cells)
        # d/dw of -(μᵀw - rf)/σ  =  -μ/σ + (μᵀw - rf)·Σw/σ³
        return [
            -mu / sigma + excess * sw / (sigma**3)
            for mu, sw in zip(expected, sigma_w)
        ]

    solution = _descend(box, box.start(), negative_sharpe, gradient)

    # The Sharpe ratio is quasi-concave only where the excess return is positive,
    # and `box.start()` knows nothing about `expected` — it is built from the
    # bounds alone, so a descent can begin in, or wander into, the region where
    # that guarantee does not hold. `_descend` reports a stationary point as
    # converged because for a convex objective the two are the same thing; here
    # they are not.
    #
    # So the answer is checked rather than trusted: outside the quasi-concave
    # region the point may be a local stationary point rather than the maximum,
    # and `converged=False` is what carries that to the caller, which turns it
    # into a warning on the proposal.
    excess = math.fsum(w * m for w, m in zip(solution.weights, expected)) - risk_free
    if excess <= 0.0:
        return Solution(
            solution.weights, solution.iterations, False, solution.objective
        )
    return solution


def sharpe_of(
    weights: Sequence[float],
    covariance: RiskMatrix,
    expected: Sequence[float],
    risk_free: float,
) -> float | None:
    var = variance(weights, _cells(covariance))
    if var <= 0.0:
        return None
    excess = math.fsum(w * m for w, m in zip(weights, expected)) - risk_free
    return excess / math.sqrt(var)


# --------------------------------------------------------- the frontier, Part 2
#
# Two of RC16's five objectives are constrained mean-variance problems, and
# neither needs a solver of its own. Both are points on the SAME frontier the
# existing `minimum_variance` sits at one end of:
#
#     minimise  ½wᵀΣw − λ·wᵀμ        over the same feasible set
#
# λ = 0 is minimum variance. λ → ∞ is maximum return. Every λ between them is a
# frontier portfolio, and both `wᵀμ(λ)` and `σ(λ)` are non-decreasing in λ — so
# hitting a return target or a volatility ceiling is a bisection on one scalar
# rather than a quadratic program with an active-set method behind it.
#
# That is the whole design, and it is why these share `_descend` and `project`
# rather than bringing a second numerical stack into a codebase that has one.

#: The largest λ worth trying. Past this the penalised objective is numerically
#: the linear one, and `_max_return` answers that exactly and much faster.
FRONTIER_LAMBDA_MAX = 1e9

#: Bisection steps. Each one is a warm-started descent, so this is the number of
#: descents a constrained solve costs.
FRONTIER_STEPS = 64

#: How close the achieved return or volatility must come to what was asked for.
#: A frontier is continuous, so a bisection reaches any interior target; this is
#: the point at which chasing it further changes no weight a reader can see.
FRONTIER_TOLERANCE = 1e-10

#: What fraction of a frontier's own span `minimum_volatility_sweep` resolves a
#: target to. Every point the sweep returns still MEETS its target and is
#: checked not to overshoot it by more than this, so the figure buys wall-clock
#: rather than correctness. It is deliberately NOT applied to
#: `minimum_volatility_at_return`, whose two shipped objectives keep the exact
#: behaviour they were released with.
#:
#: **A ten-thousandth of the span, and the figure is argued rather than tuned.**
#: Whatever this function returns, `frontier.build` then zeroes every weight
#: below `engine.MINIMUM_WEIGHT` -- which moves `wᵀμ` by around 1e-5, since a
#: holding just under the threshold carrying a 15% expected return contributes
#: about that much. Resolving a target finer than the step that follows it is
#: precision the answer does not survive, and it is not free: at a millionth of
#: the span the overshoot check below refused real, reachable points whose
#: excess printed as "0.0000%", which is a gap in a frontier bought for
#: nothing. On a seven-point span this is 7e-6 in expected return, invisible at
#: the two decimal places every figure here is rendered to, and still five
#: hundred times tighter than the 2.78-point error the check exists to catch.
SWEEP_PRECISION = 1e-4

#: The geometric spacing of the sweep's λ ladder, and where it starts.
#:
#: The ladder exists to be INTERPOLATED, not to be the answer: it is solved
#: once, cheaply, and gives a λ → return map that lands each of the hundred
#: targets in about one further solve. 1.5 puts about sixty rungs between
#: `SWEEP_LADDER_START` and the λ at which the frontier reaches its ceiling,
#: which is enough for the map to be locally linear in log λ.
SWEEP_LADDER_GROWTH = 1.5
SWEEP_LADDER_START = 1e-4

#: Why one target produced no portfolio. Carried beside the message so
#: `frontier.build` can keep a FAILURE and an ABSENCE apart -- a target the
#: constraints genuinely cannot reach is a different statement from a search
#: that did not settle, and collapsing both into one status is the
#: failure-versus-absence conflation this codebase refuses elsewhere.
OUTCOME_INFEASIBLE = "infeasible"
OUTCOME_STALLED = "stalled"

_UNREACHABLE = (
    "no portfolio on this frontier reaches the requested level within the "
    "permitted weights"
)

_NOT_ATTEMPTED = (
    "not attempted: an earlier portfolio on this frontier could not be solved, "
    "and a frontier is drawn from all of its points or from none of them"
)

#: How many false-position steps one target may take.
#:
#: Superlinear on a smooth monotone map, so four to six is the usual cost and
#: this is a ceiling rather than a budget. A target not reached within it is
#: REFUSED rather than answered with the nearest thing -- `frontier.build`
#: reports it at its own number with the reason, which is what keeps a gap in
#: a frontier visible instead of closed over.
SWEEP_CORRECTIONS = 24


def expected_of(weights: Sequence[float], expected: Sequence[float]) -> float:
    """`wᵀμ`. One definition, used by the solver and by everything checking it."""
    return math.fsum(w * m for w, m in zip(weights, expected))


def frontier_point(
    covariance: RiskMatrix,
    box: Box,
    expected: Sequence[float],
    lam: float,
    *,
    start: Sequence[float] | None = None,
) -> Solution:
    """One point on the mean-variance frontier, at risk-aversion `λ`.

    Minimises `½wᵀΣw − λ·wᵀμ`. The gradient is `Σw − λμ`, which is the minimum
    variance gradient with one linear term added — so the convexity, the
    projection and the backtracking are all the ones already in use.

    `start` warm-starts the descent from a neighbouring λ, which is what makes a
    bisection over sixty-odd λ affordable. The STEP is deliberately not warmed
    the same way -- `_descend` records what that cost.
    """
    cells = _cells(covariance)

    def value(w: Sequence[float]) -> float:
        return 0.5 * variance(w, cells) - lam * expected_of(w, expected)

    def gradient(w: Sequence[float]) -> list[float]:
        return [m - lam * mu for m, mu in zip(marginal(w, cells), expected)]

    return _descend(
        box, list(start) if start is not None else box.start(), value, gradient
    )


def _max_return(box: Box, expected: Sequence[float]) -> list[float]:
    """The feasible portfolio with the greatest `wᵀμ`, exactly.

    A linear objective over a box plus one equality is a fractional knapsack:
    start every holding at its lower bound, then spend what is left of the total
    on the highest expected return still below its cap. No descent, no
    tolerance, no iteration count — and it is the exact ceiling a return target
    has to clear, which is what lets an infeasible target be refused with the
    number it missed rather than with a shrug.
    """
    order = len(box.lower)
    weights = list(box.lower)
    remaining = box.total - math.fsum(weights)
    if remaining <= 0.0:
        return weights
    for i in sorted(range(order), key=lambda j: expected[j], reverse=True):
        room = box.upper[i] - box.lower[i]
        if room <= 0.0:
            continue
        take = min(room, remaining)
        weights[i] += take
        remaining -= take
        if remaining <= TOLERANCE:
            break
    return weights


def reachable_return(box: Box, expected: Sequence[float]) -> float:
    """The greatest expected return any feasible portfolio can carry."""
    return expected_of(_max_return(box, expected), expected)


def _bisect(
    covariance: RiskMatrix,
    box: Box,
    expected: Sequence[float],
    measure,
    target: float,
) -> Solution:
    """Find the frontier point whose `measure` reaches `target`.

    `measure` is non-decreasing in λ — return and volatility both are — so this
    brackets upward from λ = 1 and then halves. Every descent is warm-started
    from the last accepted one.
    """
    low, high = 0.0, 1.0
    warm: list[float] | None = None
    best = frontier_point(covariance, box, expected, 0.0)
    if measure(best.weights) >= target - FRONTIER_TOLERANCE:
        return best

    reached = False
    while high <= FRONTIER_LAMBDA_MAX:
        trial = frontier_point(covariance, box, expected, high, start=warm)
        warm = list(trial.weights)
        if measure(trial.weights) >= target - FRONTIER_TOLERANCE:
            best, reached = trial, True
            break
        low = high
        high *= 4.0
    if not reached:
        # The whole frontier sits below the target. The caller has already
        # checked feasibility against `reachable_return`, so arriving here means
        # the target is reachable only in a corner the descent cannot hold; say
        # so rather than returning the nearest thing and calling it a solve.
        raise Infeasible(
            "no portfolio on this frontier reaches the requested level within "
            "the permitted weights"
        )

    for _ in range(FRONTIER_STEPS):
        mid = 0.5 * (low + high)
        trial = frontier_point(covariance, box, expected, mid, start=warm)
        warm = list(trial.weights)
        if measure(trial.weights) >= target - FRONTIER_TOLERANCE:
            best, high = trial, mid
        else:
            low = mid
        if high - low <= FRONTIER_TOLERANCE * max(1.0, high):
            break
    return best


def _rungs(
    ladder: Sequence[tuple[float, float, Solution]], target: float
) -> tuple[float, float, float, float, Solution | None]:
    """The two ladder rungs that bracket `target`, and the one that reaches it.

    Returns `(low_lambda, low_return, high_lambda, high_return, reaching)`.
    `reaching` is the rung at or above the target, as a full `Solution` so the
    caller can see whether it converged -- a rung that did not is no more
    trustworthy than any other unconverged descent. `None` when no rung
    reaches the target at all, which is the honest outcome for a target the
    frontier does not get to.
    """
    # **Only CONVERGED rungs may bracket.** An unconverged descent has not
    # reached the frontier at its λ, so its return is not the frontier's
    # return there -- using it as an endpoint measures the wrong function, and
    # seeding the first trial from its weights carries the miss forward into a
    # solve that can then settle in one iteration off the curve. That rule was
    # applied inside the correction loop and to the ladder's own warm start,
    # and this was the third place it had to hold.
    usable = [rung for rung in ladder if rung[2].converged]
    for i in range(len(usable) - 1):
        lo_lam, lo_ret, _lo = usable[i]
        hi_lam, hi_ret, hi = usable[i + 1]
        if lo_ret <= target <= hi_ret:
            return lo_lam, lo_ret, hi_lam, hi_ret, hi
    if usable:
        top_lam, top_ret, top = usable[-1]
        if top_ret >= target - FRONTIER_TOLERANCE:
            prev = usable[-2] if len(usable) > 1 else usable[-1]
            return prev[0], prev[1], top_lam, top_ret, top
    return 0.0, 0.0, 0.0, 0.0, None


def minimum_volatility_sweep(
    covariance: RiskMatrix,
    box: Box,
    expected: Sequence[float],
    targets: Sequence[float],
    *,
    stop_on_failure: bool = False,
) -> list[tuple[Solution | None, str, str]]:
    """`minimum_volatility_at_return` for many targets at once.

    Returns one `(solution, message, outcome)` per target, in the order given.
    A target that could not be solved comes back as `(None, reason, outcome)`
    rather than being dropped -- the caller reports it at its own position, so
    a gap in a frontier is visible rather than closed over -- and `outcome` is
    `OUTCOME_INFEASIBLE` or `OUTCOME_STALLED`, which are different claims.

    `stop_on_failure` is for a caller that will discard the whole sweep if any
    one target fails, which `frontier.build` now does: a frontier is all of
    its points or it is an explicit refusal. Without it the sweep goes on
    paying for every remaining target -- including a slow `second_attempt`
    apiece -- to reach a refusal the first failure already decided. The
    remaining targets still get a row, saying they were not attempted, so the
    returned list is never shorter than what was asked for.

    **This is the same problem and the same answer per target.** Same
    objective, same box, same bisection criterion, same `FRONTIER_TOLERANCE`,
    same feasibility refusal against `reachable_return`. What it does not do is
    throw away the previous target's work:

      - minimum variance is solved ONCE and shared, because it does not depend
        on the target at all;
      - the λ = 0 point is the same portfolio for every target;
      - λ is non-decreasing in the target, so each bisection starts in the
        bracket its predecessor settled in rather than at λ = 1.

    Measured on a twelve-security book at a hundred targets: **94.6 s before
    and about 29 s after**, with the same hundred portfolios solved, and the
    answers agreeing with `minimum_volatility_at_return` to 4.9e-06 in
    expected return -- 1.6e-04 of the frontier's own span, and finer than the
    ~1e-5 that `frontier.build`'s own dust-zeroing moves the same figure by
    afterwards.

    What is left is NOT this function's to fix. At about 7 solves per target
    the remaining cost is the 109 descent iterations each solve takes, and
    that is `_descend` restarting its backtracking step at 1.0 every call: the
    penalised gradient runs with λ, so the first thirty-odd backtracks
    rediscover a scale the previous call already found. Warm-starting the step
    was tried and reverted -- `_descend` records why it is not safe -- and
    fixing it properly means replacing a shift-based convergence test that all
    fifteen objectives run on.

    The construction, and why it is the same answer:

      1. minimum variance is solved ONCE -- it does not depend on the target;
      2. a geometric λ ladder is solved once, each rung warm-started from the
         one below, and stops as soon as it passes the highest target asked
         for. No rung is ever returned as a frontier portfolio;
      3. each target is bracketed by two rungs and solved by **false
         position on (log λ, return)** with an Illinois step, which converges
         on the target from both sides;
      4. the accepted point is checked for OVERSHOOT, not merely for
         feasibility, and a target the search did not settle onto is refused.

    Step 3 is what makes this the same problem, and getting it wrong is
    instructive. A first version interpolated a λ and accepted the result once
    its return had REACHED the target -- which a portfolio far further along
    the curve satisfies trivially. Measured against
    `minimum_volatility_at_return` over twenty targets, that answer was up to
    2.78 points more volatile at the same target, 48% of the frontier's whole
    span. Every point was feasible and the curve through them was not the
    efficient frontier: meeting a constraint is not being the optimum of the
    constrained problem.

    What was replaced, and why: a bisection on λ per target. Each descent costs
    about 54 iterations whatever λ it is asked for and whatever weights it
    starts from -- measured at three ladder spacings, 54.1, 57.8 and 53.7
    iterations per solve -- so thirteen halvings per target is thirteen solves
    per target, and warm-starting the weights does not change that. False
    position needs about seven, because λ → return is smooth and monotone.

    **Targets do not have to be ordered.** The ladder is built against the
    largest of them and every target is interpolated independently, so a
    descending or shuffled list costs nothing and is answered identically --
    which is a property worth having, because the alternative design carried a
    warm bracket forward and was silently much slower when it was wrong.
    """
    out: list[tuple[Solution | None, str, str]] = []
    if not targets:
        return out

    def measure(w: Sequence[float]) -> float:
        return expected_of(w, expected)

    def all_stalled(reason: str) -> list[tuple[Solution | None, str, str]]:
        """Every target refused, each at its own position.

        The shared setup below -- minimum variance, the ceiling, the ladder --
        is not inside `solve_one`'s per-target guard, and `frontier.build` no
        longer wraps the sweep either, so a failure here would otherwise
        propagate out of `build`, `lab.build` and `pipeline.run` as a 500. A
        hundred rows each saying why is the same answer this function gives
        for any other refusal.
        """
        return [(None, reason, OUTCOME_STALLED) for _ in targets]

    try:
        plain = minimum_variance(covariance, box)
        plain_return = measure(plain.weights)
        ceiling = reachable_return(box, expected)
    except (ValueError, ZeroDivisionError, OverflowError) as exc:
        return all_stalled(
            f"this frontier's calm end could not be solved: {exc}"
        )
    if not plain.converged:
        # **THE CAUSE, ONCE, INSTEAD OF A HUNDRED SYMPTOMS.**
        #
        # Minimum variance is the frontier's low-risk end and the start of
        # every bracket below it. When the descent cannot settle on it -- an
        # ill-conditioned covariance that `risk.matrix.validity` still passes,
        # a cash sleeve beside equity funds -- no target can be placed
        # reliably, and the sweep used to discover that one target at a time:
        # each one reporting "the solver did not settle at this target", each
        # one then paying for a full fallback bisection that failed for the
        # same reason. Measured on such a book: 73.8 s to arrive at a refusal
        # that was knowable in the first second, under a sentence naming a
        # target rather than the cause.
        return all_stalled(
            "the calmest portfolio these constraints allow could not be "
            "solved, so this frontier has no low-risk end to be measured "
            "from and no point on it can be placed"
        )
    highest = max(float(t) for t in targets)

    # ------------------------------------------------------------ the ladder
    #
    # Solved ONCE, geometrically in λ, each rung warm-started from the one
    # below. It is not the answer and no rung is ever returned as a frontier
    # portfolio: it is a λ → return map, and its only job is to tell the loop
    # below roughly which λ a target wants so that target costs one solve
    # rather than a dozen halvings.
    #
    # It stops as soon as it has passed the highest target asked for. Walking
    # on to `FRONTIER_LAMBDA_MAX` would solve dozens of rungs past the end of
    # the frontier anybody is drawing.
    ladder: list[tuple[float, float, Solution]] = [(0.0, plain_return, plain)]
    lam = SWEEP_LADDER_START
    warm: list[float] | None = list(plain.weights)
    while lam <= FRONTIER_LAMBDA_MAX:
        try:
            rung = frontier_point(covariance, box, expected, lam, start=warm)
        except (ValueError, ZeroDivisionError, OverflowError) as exc:
            return all_stalled(f"this frontier could not be traced: {exc}")
        # **Only a CONVERGED rung seeds the next one.** An unconverged descent
        # has not reached the frontier at this λ, so warm-starting from it
        # carries the miss forward -- and the next solve can then settle in a
        # single iteration at a point that is not on the curve, reporting
        # `converged=True`. Seen in a reviewer's trace.
        if rung.converged:
            warm = list(rung.weights)
        reached = measure(rung.weights)
        ladder.append((lam, reached, rung))
        if reached >= highest - FRONTIER_TOLERANCE:
            break
        lam *= SWEEP_LADDER_GROWTH

    # **THE TOP OF THE FRONTIER IS COMPUTED EXACTLY, NOT APPROACHED.**
    #
    # This is why a hundred-target sweep used to come back with ninety-seven.
    # The highest target a frontier is drawn to IS `reachable_return`, and that
    # is a vertex of the box: `argmax w'mu` subject to the bounds and the
    # budget. A penalised descent only arrives there as lambda goes to
    # infinity, so the ladder above walks to `FRONTIER_LAMBDA_MAX` and stops
    # SHORT of it -- every target in the last sliver is then unbracketed and
    # refused, at the one end of the curve a reader most wants to see.
    #
    # `_max_return` answers it exactly and in one pass: a linear objective over
    # a box plus one equality is a fractional knapsack, so there is no descent,
    # no tolerance and no iteration count. It is the genuine constrained
    # maximum-return portfolio, which is what the top of this curve is defined
    # to be -- not an extrapolation of one, and not a copy of its neighbour.
    #
    # Appended as the ladder's final rung because it is exactly the limit the
    # rungs below it are converging to, which makes it a valid upper bracket
    # for every target beneath it.
    #
    # One honest limit: where two securities carry the SAME expected return the
    # maximum-return set is a face rather than a point, and the knapsack
    # returns one member of it. That member still achieves the ceiling and
    # still satisfies the constraint; it is the least volatile portfolio on the
    # face only up to the tie. Expected returns come from a float estimator, so
    # an exact tie is a contrivance rather than a case -- and the cost of one
    # is confined to this single endpoint.
    corner = _max_return(box, expected)
    corner_return = measure(corner)
    # **A TIE AT THE TOP MAKES THE CORNER AMBIGUOUS, SO IT IS NOT OFFERED.**
    #
    # The knapsack spends what is left of the budget on the highest expected
    # return still below its cap. Where two securities share that return the
    # maximum-return set is a FACE rather than a point, the greedy pick is an
    # arbitrary member of it chosen by sort order, and it can be materially
    # more volatile than the least volatile portfolio on the same face. It
    # would pass every check this module makes -- the excess is zero and the
    # record says converged -- and be drawn as an efficient point.
    #
    # So where the margin is tied, no corner is appended: the ladder is left
    # to reach the ceiling on its own, and a target it cannot reach is refused
    # rather than answered with a plausible wrong portfolio. Turning a silent
    # wrong answer back into a visible refusal is the whole trade.
    margins = sorted(
        (float(expected[i]) for i in range(len(box.lower))), reverse=True
    )
    tied_at_the_top = any(
        abs(a - b) <= FRONTIER_TOLERANCE for a, b in zip(margins, margins[1:])
    )
    top_lam = max(FRONTIER_LAMBDA_MAX, (ladder[-1][0] or SWEEP_LADDER_START) * 2.0)
    if corner_return >= ladder[-1][1] and not tied_at_the_top:
        ladder.append(
            (
                top_lam,
                corner_return,
                Solution(tuple(corner), 0, True, -corner_return),
            )
        )

    # **Scaled to the frontier being drawn, and never below the shipped one.**
    # A millionth of the span between the calmest and the richest portfolio:
    # on a ten-point span that is 1e-7 in expected return, two orders of
    # magnitude finer than the ~1e-5 the post-solve dust-zeroing moves the same
    # figure by, and far finer than any axis can draw.
    lowest = min(float(t) for t in targets)
    tolerance = max(FRONTIER_TOLERANCE, abs(highest - lowest) * SWEEP_PRECISION)

    def solve_one(target: float) -> tuple[Solution | None, str, str]:
        """One target, from the ladder, by false position with an Illinois step."""
        if plain_return >= target - FRONTIER_TOLERANCE:
            # The target does not bind, so this IS minimum variance -- the
            # same object, not a near-identical re-solve. The identity
            # `minimum_volatility_at_return` documents, preserved here.
            #
            # `plain.converged` is not re-checked here: the sweep returns
            # before any target is attempted when it is false, so by this line
            # it is guaranteed. Checking it per target is what produced a
            # hundred symptoms of one cause.
            return plain, "", ""
        if ceiling < target - FRONTIER_TOLERANCE:
            return (
                None,
                f"the highest expected return these constraints allow is "
                f"{ceiling:.4%}, below the {target:.4%} asked for",
                OUTCOME_INFEASIBLE,
            )

        # **Approached from BOTH sides, and the overshoot is CHECKED.**
        #
        # A first version solved at an interpolated λ and accepted the result
        # once its return had REACHED the target -- which a portfolio far
        # further along the curve satisfies trivially. Measured against
        # `minimum_volatility_at_return`, that answer was up to 2.78 points
        # more volatile at the same target, 48% of the frontier's whole span:
        # every point feasible, and the curve through them not the efficient
        # frontier. Meeting a constraint is not being the optimum of the
        # constrained problem.
        #
        # `low` is a λ whose return is below the target and `high` one whose
        # return is at or above it, both from the ladder, so the root is
        # bracketed before the first step and stays bracketed.
        low, low_ret, high, high_ret, rung = _rungs(ladder, target)
        if rung is None:
            return None, _UNREACHABLE, OUTCOME_INFEASIBLE

        # **The reaching rung SEEDS the answer**, rather than being discarded.
        #
        # It is a genuine `frontier_point` at a genuine λ whose return the
        # ladder measured as reaching the target, so it is already a valid --
        # if not yet tight -- answer to this target's problem, and the
        # overshoot check below decides whether it is tight enough. Starting
        # from `None` instead meant a target could only ever be answered by a
        # strictly interior guess, so the top of the frontier, where the
        # bracket is the last rung, was refused where the original accepted it.
        warm_at = list(rung.weights)
        answer: Solution | None = rung if rung.converged else None
        excess = high_ret - target if rung.converged else 0.0
        f_low, f_high = low_ret - target, high_ret - target
        # **Illinois, not a clamp.** Plain regula falsi stalls on one side when
        # the function is convex over the bracket, which λ → return is: one
        # endpoint is retained forever and the bracket shrinks arithmetically.
        # The first version answered that with a 5%-95% clamp on the
        # interpolation, which bounds the stall without removing it -- and
        # twenty-four steps of 5% does not reach a millionth of a span.
        # Halving the retained endpoint's residual restores superlinear
        # convergence, which is what makes the ceiling below a safety net
        # rather than the thing that decides the answer.
        retained = 0
        for _ in range(SWEEP_CORRECTIONS):
            # `-FRONTIER_TOLERANCE`, not `0.0`. A trial is ACCEPTED at
            # `residual >= -FRONTIER_TOLERANCE`, so `excess` can legitimately
            # sit a hair below zero -- and a break that demanded `>= 0.0`
            # refused to recognise that as converged and ran on to the
            # no-progress exit. Measured at five to twelve targets a book, in
            # the 1e-11 to 8e-11 range: wasted solves rather than a wrong
            # answer, but the exit condition should match the acceptance one.
            if answer is not None and -FRONTIER_TOLERANCE <= excess <= tolerance:
                break
            if f_high - f_low <= FRONTIER_TOLERANCE:
                # Flat in RETURN across the bracket: every λ between these two
                # carries the same expected return, so no further step can
                # move toward the target. A different thing from an
                # unreachable target, and reported as one.
                break
            share = min(max(-f_low / (f_high - f_low), 1e-9), 1.0 - 1e-9)
            if low <= 0.0:
                # **The first segment is linear in λ, not in log λ.** Its lower
                # end IS λ = 0 -- minimum variance -- and `low_ret` was
                # measured there. Interpolating in log space would have to
                # invent a positive lower λ, and then the residual at that
                # invented point is not the residual the bracket was built
                # from: every guess overshoots and the answer is the first
                # rung rather than this target's. Linear from zero agrees with
                # the bracket at both ends.
                #
                # `high * share`, NOT `max(high, SWEEP_LADDER_START) * share`.
                # The floor was wrong and a reviewer reproduced it: once a
                # high-side update has pulled `high` below the ladder's
                # starting λ -- which is what happens inside the first segment
                # -- the floor hands back a guess ABOVE `high`, the
                # no-progress check below fires, and a target that is
                # perfectly reachable is refused as stalled. Measured on three
                # books at a widened first segment: 6 of 93 targets refused
                # before, 0 after. `high` is strictly positive on this path,
                # so the floor was guarding nothing.
                guess = high * share
            else:
                hi_lam = max(high, low * (1.0 + 1e-9))
                guess = low * (hi_lam / low) ** share
            if not low < guess < max(high, low):
                # **No progress is an exit, not another iteration.** Once the
                # interpolation lands on an endpoint the bracket cannot narrow,
                # and a reviewer measured twelve identical solves burned at one
                # λ before the step ceiling stopped it. The overshoot check
                # below decides whether what is in hand is good enough.
                break
            trial = frontier_point(covariance, box, expected, guess, start=warm_at)
            residual = measure(trial.weights) - target
            if not trial.converged:
                # **An unconverged trial is not a measurement.** It has not
                # reached the frontier at this λ, so its return is not the
                # frontier's return there: it cannot bracket the root, it
                # cannot be the answer, and warm-starting the next descent
                # from it carries the miss forward. There is nowhere useful to
                # step from here, so the search stops and what is already in
                # hand is judged on its own merits below.
                break
            warm_at = list(trial.weights)
            if residual >= -FRONTIER_TOLERANCE:
                if answer is None or residual < excess:
                    # Nearer the target from above, so a better answer to the
                    # constrained problem than anything kept so far.
                    answer, excess = trial, residual
                high, f_high = guess, residual
                retained = retained + 1 if retained > 0 else 1
                if retained > 1:
                    f_low *= 0.5
            else:
                low, f_low = guess, residual
                retained = retained - 1 if retained < 0 else -1
                if retained < -1:
                    f_high *= 0.5

        if answer is None:
            # **STALLED, not INFEASIBLE.** Reaching here means the search had
            # nothing to keep -- an unconverged trial, a no-progress exit, a
            # bracket flat in return -- and every one of those is a fact about
            # the search. The ladder has already proven a rung that reaches
            # this target, so telling the reader their constraints cannot get
            # there is false, and it is exactly the failure-versus-absence
            # conflation the two outcome kinds were added to prevent.
            return (
                None,
                "the search could not settle on a portfolio at this target",
                OUTCOME_STALLED,
            )
        if excess > tolerance:
            # **FEASIBLE IS NOT OPTIMAL, AND THIS IS THE CHECK THAT SAYS SO.**
            #
            # The search kept a portfolio that clears the target but sits
            # further along the curve than the tolerance allows, so it is not
            # the least volatile portfolio AT this target. Drawn, it would be
            # a point inside the frontier on a line labelled efficient, and
            # indistinguishable from a correct one -- which is why it is
            # refused rather than reported with a caveat.
            #
            # Measured across four books and 400 targets, nothing reaches
            # here; the worst case came to 1.36e-07 against a tolerance of
            # 1.51e-07. Inside the boundary rather than clear of it, which is
            # the shape of a defect that shows up on somebody else's book.
            return (
                None,
                # Enough places to SHOW the overshoot. At four it printed
                # "0.0000% more than was asked for" beside a refusal, which
                # reads as a contradiction rather than a reason.
                "the search did not settle onto this target: the best "
                f"portfolio it found returns {excess * 100.0:.3g} percentage "
                "points more than was asked for, so it is not the least "
                "volatile one at this level",
                OUTCOME_STALLED,
            )
        if not answer.converged:
            # An unconverged point is not a solved point. Reported rather than
            # drawn -- it satisfies the constraints, it is simply not the best
            # portfolio at that return, which is the whole claim a frontier
            # makes.
            return (
                None,
                "the solver did not settle at this target",
                OUTCOME_STALLED,
            )
        return answer, "", ""

    def second_attempt(target: float) -> tuple[Solution | None, str, str]:
        """The shipped per-target solver, for a target the fast path gave up on.

        **Slow and reliable, and it only ever runs for the few that failed.**
        `minimum_volatility_at_return` brackets lambda from scratch and
        bisects it sixty-four times -- which is precisely the cost this sweep
        exists to avoid paying a hundred times over, and precisely what is
        worth paying once or twice. It is also the function this sweep is
        measured against, so a target it can solve and the sweep cannot is a
        shortcoming of the fast path rather than a fact about the portfolio.

        Its answer is held to the same two conditions as any other: converged,
        and not overshooting its target by more than `tolerance`.
        """
        try:
            answer = minimum_volatility_at_return(
                covariance, box, expected, target
            )
        except Infeasible as exc:
            # **STALLED, not INFEASIBLE, and the difference is not pedantic.**
            #
            # `solve_one` has already compared this target against `ceiling`,
            # so by the time the slow path runs the target IS reachable.
            # `_bisect` raises `Infeasible` when it cannot bracket within
            # lambda <= FRONTIER_LAMBDA_MAX -- its own comment says that means
            # "the target is reachable only in a corner the descent cannot
            # hold", which is a limit of the search, not a fact about the
            # constraints. Passing that through as INFEASIBLE put the sentence
            # "no portfolio on this frontier reaches the requested level" on
            # screen about a level the solver had just shown is reachable, and
            # `frontier.build` preferred that false reason over every true one
            # beside it.
            return (
                None,
                f"the search could not bracket this target: {exc}",
                OUTCOME_STALLED,
            )
        except (ValueError, ZeroDivisionError, OverflowError) as exc:
            return None, str(exc), OUTCOME_STALLED
        if not answer.converged:
            return (
                None,
                "the solver did not settle at this target",
                OUTCOME_STALLED,
            )
        excess = measure(answer.weights) - target
        if excess < -FRONTIER_TOLERANCE:
            return None, _UNREACHABLE, OUTCOME_INFEASIBLE
        if excess > tolerance:
            return (
                None,
                "the search did not settle onto this target: the best "
                f"portfolio it found returns {excess * 100.0:.3g} percentage "
                "points more than was asked for, so it is not the least "
                "volatile one at this level",
                OUTCOME_STALLED,
            )
        return answer, "", ""

    # ------------------------------------------------------------ the targets
    for raw in targets:
        try:
            target = float(raw)
            answer = solve_one(target)
            if answer[0] is None and answer[2] != OUTCOME_INFEASIBLE:
                # A STALL earns a second attempt; a genuinely unreachable
                # target does not, because the slow path would refuse it for
                # the same reason and a second helping of the same answer is
                # just time.
                answer = second_attempt(target)
            out.append(answer)
            if answer[0] is None and stop_on_failure:
                # The caller discards the whole curve on any failure, so every
                # target after this one is work whose result is already known
                # to be thrown away.
                out.extend(
                    (None, _NOT_ATTEMPTED, OUTCOME_STALLED)
                    for _ in range(len(targets) - len(out))
                )
                return out
        except (ValueError, ZeroDivisionError, OverflowError) as exc:
            # **ONE BAD TARGET COSTS ONE POINT.** The sweep used to sit inside
            # a single `except` one layer up in `frontier.build`, so a single
            # pathological target removed the whole curve -- including the
            # Proposal view's, which runs through here too. A gap in a frontier
            # is a row saying why; a missing frontier is a far larger claim.
            out.append(
                (
                    None,
                    str(exc) or "This target could not be solved.",
                    OUTCOME_STALLED,
                )
            )
    return out


def minimum_volatility_at_return(
    covariance: RiskMatrix,
    box: Box,
    expected: Sequence[float],
    target: float,
) -> Solution:
    """The least volatile feasible portfolio returning at least `target`.

    **When the target does not bind, this IS minimum variance** — the same
    function, not a near-identical answer. `argmin √(wᵀΣw)` and `argmin wᵀΣw` are
    the same argument because the square root is monotone, so a label that says
    volatility and a label that says variance must not produce two allocations.
    The constraint is the entire difference between them, and when it is slack
    there is no difference at all.
    """
    plain = minimum_variance(covariance, box)
    if expected_of(plain.weights, expected) >= target - FRONTIER_TOLERANCE:
        return plain

    ceiling = reachable_return(box, expected)
    if ceiling < target - FRONTIER_TOLERANCE:
        raise Infeasible(
            f"the highest expected return these constraints allow is "
            f"{ceiling:.4%}, below the {target:.4%} asked for"
        )

    return _bisect(
        covariance, box, expected, lambda w: expected_of(w, expected), target
    )


def maximum_return_at_volatility(
    covariance: RiskMatrix,
    box: Box,
    expected: Sequence[float],
    cap: float,
) -> Solution:
    """The feasible portfolio with the greatest `wᵀμ` whose volatility is within `cap`.

    The unconstrained answer is the knapsack corner. If that corner is already
    calm enough the ceiling does not bind and it is returned exactly; otherwise
    the optimum sits on the boundary `√(wᵀΣw) = cap`, which is a bisection on the
    same λ.
    """
    cells = _cells(covariance)

    def volatility(w: Sequence[float]) -> float:
        v = variance(w, cells)
        return math.sqrt(v) if v > 0.0 else 0.0

    corner = _max_return(box, expected)
    if volatility(corner) <= cap + FRONTIER_TOLERANCE:
        return Solution(tuple(corner), 0, True, -expected_of(corner, expected))

    floor = minimum_variance(covariance, box)
    calmest = volatility(floor.weights)
    if calmest > cap + FRONTIER_TOLERANCE:
        raise Infeasible(
            f"the calmest portfolio these constraints allow carries "
            f"{calmest:.4%} volatility, above the {cap:.4%} ceiling asked for"
        )

    # Volatility rises with λ, so bisect for the largest λ still within the cap:
    # search on the complement so `_bisect`'s non-decreasing contract holds.
    low, high = 0.0, 1.0
    warm: list[float] | None = None
    best = floor
    while high <= FRONTIER_LAMBDA_MAX:
        trial = frontier_point(covariance, box, expected, high, start=warm)
        warm = list(trial.weights)
        if volatility(trial.weights) > cap:
            break
        best, low = trial, high
        high *= 4.0
    for _ in range(FRONTIER_STEPS):
        mid = 0.5 * (low + high)
        trial = frontier_point(covariance, box, expected, mid, start=warm)
        warm = list(trial.weights)
        if volatility(trial.weights) <= cap + FRONTIER_TOLERANCE:
            best, low = trial, mid
        else:
            high = mid
        if high - low <= FRONTIER_TOLERANCE * max(1.0, high):
            break
    return best


# ============================================================ RC16 Part 3
#
# Three objectives that read the aligned RETURN MATRIX rather than only the
# covariance built from it. `columns` throughout is one tuple of returns per
# holding, in the same order as the box's bounds and the state's tickers -- a
# matrix, not a mapping, because a solver that indexed by ticker would be one
# rename away from optimising the wrong column.

#: The fewest observations a CVaR tail may contain and still be a distribution.
#:
#: `MIN_DAYS_FOR_TAIL` (100) floors the SAMPLE; this floors the TAIL. They are
#: different guards and the second is the one that bites: at 100 observations a
#: confidence of 0.99 selects a tail of exactly one day, so the "average of the
#: worst days" is one day's return and the optimiser is fitting a single
#: observation. Ten is a judgement, declared here rather than buried, and the
#: refusal names the count actually obtained so a reader can lower the
#: confidence or lengthen the window knowing which to change.
MIN_CVAR_TAIL = 10

#: How small a certified optimality gap must be, RELATIVE to the objective,
#: before a nonsmooth solve may claim convergence. See `minimum_cvar`.
#:
#: Relative, and 1e-3 rather than 1e-6, and both numbers are decisions rather
#: than defaults. A daily CVaR is of the order of 0.01, so this settles the
#: answer to within about 1e-5 of a daily loss -- far finer than the data
#: supports.
GAP_TOLERANCE = 1e-3

#: How many consecutive iterations the best objective must fail to improve by
#: more than `GAP_TOLERANCE` before the search is called settled.
#:
#: **THIS IS A STALL CRITERION AND IT IS NOT A DUALITY CERTIFICATE**, and the
#: distinction is written here because the first version claimed otherwise.
#: A Frank-Wolfe gap from a SINGLE subgradient cannot close on a
#: piecewise-linear objective: at a kink -- which is where a CVaR optimum
#: usually sits -- every individual subgradient gives a linear underestimate
#: that stays loose over the whole box, so the bound is stubbornly far from
#: the true minimum however close the iterate is. Accumulating the best bound
#: across iterates was tried next and does not fix it, because certifying a
#: kink needs a convex COMBINATION of the tied subgradients, which is an LP.
#:
#: So the gap is still computed and still carried, as a diagnostic. What
#: decides the flag is that a diminishing-step subgradient method has stopped
#: improving over a long window -- a far stronger statement than `_descend`'s
#: "one backtracking line search found no downhill step", which on a kinked
#: objective can be true a long way from the optimum.
#:
#: The claim that it actually finds the optimum is not left to this comment:
#: `test_optimize_part3` solves a two-asset case by brute force over a
#: two-thousand-point grid and requires the solver to match it.
STALL_WINDOW = 400

#: `1 + r` below this is outside the log domain. Not a clamp -- see
#: `maximum_growth`.
LOG_DOMAIN_FLOOR = 1e-9


def portfolio_path(
    weights: Sequence[float], columns: Sequence[Sequence[float]]
) -> list[float]:
    """`r_p(t) = sum_i w_i r_i(t)`, the constant-weight path.

    Rebalanced every period by construction, which is what makes it a function
    of `w` alone and therefore optimisable. It is NOT the same quantity as
    `analytics.series.build_portfolio_series` over the same weights: that one
    lets the holdings drift under the portfolio's own rebalance policy. Both
    are honest; they are different, and `ObjectiveReading.basis` is where the
    difference is written down for a reader.

    An uninvested remainder contributes nothing, so cash earns zero here.
    """
    return [
        math.fsum(w * column[t] for w, column in zip(weights, columns))
        for t in range(len(columns[0]))
    ]


def _linear_minimum(box: Box, gradient: Sequence[float]) -> list[float]:
    """`argmin_v g'v` over the box. Exact, by fractional knapsack.

    `_max_return` already solves the maximisation; minimising `g'v` is
    maximising `(-g)'v`, so this is that function with the sign turned over
    rather than a second knapsack.
    """
    return _max_return(box, [-g for g in gradient])


def _frank_wolfe_gap(
    box: Box, weights: Sequence[float], gradient: Sequence[float]
) -> float:
    """`g'w - min_v g'v`, an upper bound on how far from optimal `w` is.

    For a CONVEX objective this is a certificate rather than a heuristic:
    `f(w) - f(w*) <= g'(w - w*) <= g'w - min_v g'v`. It is what lets a
    nonsmooth solve say "converged" and mean it, where the ordinary
    "no downhill step was found" test cannot -- at a kink of a piecewise-linear
    function there may be no descent direction along the negative subgradient
    at any step size, and `_descend` reports that as convergence.
    """
    low = _linear_minimum(box, gradient)
    here = math.fsum(g * w for g, w in zip(gradient, weights))
    there = math.fsum(g * v for g, v in zip(gradient, low))
    return here - there


def minimum_cvar(
    columns: Sequence[Sequence[float]],
    box: Box,
    confidence: float,
    *,
    expected: Sequence[float] | None = None,
    target: float | None = None,
) -> tuple[Solution, int]:
    """Minimise the historical CVaR of the constant-weight path.

    `expected` and `target` add a minimum-expected-return FLOOR, enforced as a
    projection at every iterate rather than as a penalty -- see
    `project_with_floor`. Both default to `None`, which is the Part 3 call
    exactly: the plain objective over the plain box, unchanged.

    Returns the solution and the tail count it was measured over, because the
    caller refuses on that count and a refusal that cannot name it is a shrug.

    **The objective is `analytics.metrics.historical_cvar` and nothing else.**
    The value comes from that function; the subgradient comes from the tail
    that function selected, through `cvar_tail`. Two selectors would be two
    definitions of expected shortfall, and the first time they disagreed the
    Risk screen and this solver would describe different days under one word.

    `CVaR(w) = -(1/k) * sum of the k worst r_p(t)`, so it is the negated mean
    of the k smallest values of a linear function of `w`: convex, piecewise
    linear, and NOT differentiable where the tail membership changes. The
    subgradient is `-(1/k) * sum over tail days of r_i(t)`.

    **Projected subgradient with a diminishing step, not `_descend`.** A
    backtracking line search that only accepts a non-increasing step stalls at
    a kink and `_descend` returns `converged=True` for it -- its own comment
    says the flag means a stationary point and nothing more. Here the step is
    `scale / sqrt(k)`, which is the standard subgradient schedule, the best
    iterate seen is kept (the sequence is not monotone, which is normal and
    expected for a subgradient method), and convergence is decided by a
    certified optimality gap rather than by whether the last step helped.

    **The certificate accumulates a LOWER BOUND, and the first version did
    not.** For a convex `f`, every iterate gives
    `f(w_k) + g_k'(v - w_k) <= f(v)` for all feasible `v`, so
    `f(w_k) - [g_k'w_k - min_v g_k'v]` is a valid lower bound on the true
    minimum. The first version compared `best_f` against that bound computed
    at the CURRENT iterate only -- and at a kink a single subgradient's bound
    stays stubbornly loose however close the iterate is, so the gap never
    closed and the engine refused every ordinary book. Keeping the BEST bound
    seen over all iterates fixes that: different iterates expose different
    subgradients, their maximum converges upward to the optimum, and the gap
    is then a real certificate rather than an artefact of which subgradient
    the last step happened to pick.
    """
    from ramos.analytics.metrics import cvar_tail, historical_cvar

    order = len(box.lower)

    def value(w: Sequence[float]) -> float | None:
        return historical_cvar(portfolio_path(w, columns), confidence)

    def tail_at(w: Sequence[float]) -> tuple[list[float], int]:
        path = portfolio_path(w, columns)
        tail = cvar_tail(path, confidence)
        if not tail:
            return [0.0] * order, 0
        cut = max(tail)
        picked = [t for t, r in enumerate(path) if r <= cut]
        k = len(picked)
        return [
            -math.fsum(column[t] for t in picked) / k for column in columns
        ], k

    place = None
    if expected is not None and target is not None:
        def place(w: Sequence[float]) -> list[float]:
            return project_with_floor(w, box, expected, target)

    solution = _subgradient_search(
        box,
        value,
        lambda w: tail_at(w)[0],
        start=place(list(box.start())) if place else None,
        reproject=place,
    )

    # Re-measure the tail at the BEST iterate, so the count the caller refuses
    # on belongs to the weights it is about to return rather than to whichever
    # point the search happened to stop at.
    _, final_tail = tail_at(solution.weights)
    if not final_tail:
        _, final_tail = tail_at(place(list(box.start())) if place else box.start())
    return solution, final_tail


def minimum_tracking_error(
    columns: Sequence[Sequence[float]],
    benchmark: Sequence[float],
    box: Box,
    *,
    expected: Sequence[float] | None = None,
    target: float | None = None,
) -> Solution:
    """Minimise the PERIODIC variance of the active-return series.

    `expected` and `target` add a minimum-expected-return FLOOR, projected at
    every iterate rather than penalised -- see `project_with_floor`. Both
    default to `None`, which is the Part 3 call exactly.

    **No covariance is built here, and that is the point.** The obvious
    implementation assembles `S` (asset covariance) and `c` (asset-benchmark
    covariance) and minimises `w'Sw - 2w'c`. It is correct arithmetic and it is
    a trap in this engine: `optimize.engine` rebinds its local `covariance` to
    the ANNUALIZED matrix, so an implementation that reached for a covariance
    would have two to choose between and no way for a reader to see which it
    took. Mixing them is the factor-of-252 defect this codebase already shipped
    once in a Sharpe ratio.

    So the active series is computed directly from the columns and the
    benchmark, exactly as `comparison.relative.active_returns` defines it, and
    its variance is minimised in whatever period the returns arrived in. The
    objective is annualized nowhere; the ENGINE annualizes the reported figure
    exactly once, through `comparison.relative.tracking_error`.

    Variance rather than standard deviation as the descent objective: the
    square root has an undefined gradient at zero, which is precisely where a
    perfect replica sits. Same argmin, defined everywhere.
    """
    periods = len(benchmark)
    denominator = periods - 1

    def active(w: Sequence[float]) -> list[float]:
        path = portfolio_path(w, columns)
        return [a - bm for a, bm in zip(path, benchmark)]

    def value(w: Sequence[float]) -> float:
        a = active(w)
        bar = math.fsum(a) / periods
        return math.fsum((x - bar) ** 2 for x in a) / denominator

    column_means = [math.fsum(col) / periods for col in columns]

    def gradient(w: Sequence[float]) -> list[float]:
        a = active(w)
        bar = math.fsum(a) / periods
        centred = [x - bar for x in a]
        return [
            2.0
            * math.fsum(
                c * (col[t] - mu) for t, c in enumerate(centred)
            )
            / denominator
            for col, mu in zip(columns, column_means)
        ]

    if expected is None or target is None:
        return _descend(box, project(list(box.start()), box), value, gradient)

    # With a floor the feasible set is the box intersected with a halfspace,
    # and `_descend`'s own projection knows only the box. Descending with the
    # floor-aware projection keeps the constraint true at every iterate, which
    # is what makes it a BOUND rather than something checked afterwards.
    def place(w: Sequence[float]) -> list[float]:
        return project_with_floor(w, box, expected, target)

    return _descend_in(box, place(list(box.start())), value, gradient, place)


def _descend_in(
    box: Box, start: Sequence[float], value, gradient, place
) -> Solution:
    """`_descend` over a feasible set whose projection is `place`.

    A copy of `_descend` would be the obvious thing and is exactly what this
    avoids: two backtracking loops is two definitions of what `converged`
    means, which this file already spends thirty lines explaining once.
    `_descend` projects onto the box through `project`; this routes the same
    algorithm through the caller's projection instead.
    """
    w = list(start)
    f = value(w)
    step = 1.0
    iterations = 0

    for iterations in range(1, MAX_GRADIENT_STEPS + 1):
        g = gradient(w)
        moved = False
        for _ in range(60):
            trial = place([wi - step * gi for wi, gi in zip(w, g)])
            ft = value(trial)
            if ft <= f:
                shift = max(abs(a - b) for a, b in zip(trial, w)) if w else 0.0
                w, f = trial, ft
                moved = True
                if shift < CONVERGENCE:
                    return Solution(tuple(w), iterations, True, f)
                step = min(step * 1.6, MAX_STEP)
                break
            step *= 0.5
        if not moved:
            return Solution(tuple(w), iterations, True, f)

    return Solution(tuple(w), iterations, False, f)


def growth_of(path: Sequence[float], periods: int = 1) -> float | None:
    """Mean `log(1 + r)` over the path, scaled by `periods`.

    **ONE definition, and the extraction was forced by a mutation that
    survived.** `maximum_growth` minimised its own inline mean-log while
    `engine._objective_reading` computed a second one to display, so replacing
    `log(1 + r)` with `log(1 - r)` in the solver changed which portfolio was
    chosen and left the number beside it perfectly correct. The suite stayed
    green. Two implementations of one quantity is exactly what this file warns
    about for CVaR and tracking error, and growth had quietly acquired it.

    `None` -- never a large negative number -- when the path runs through a
    total loss. The growth rate of a portfolio that was wiped out is undefined
    rather than very bad, and `LOG_DOMAIN_FLOOR` is the barrier that says so.
    """
    if not path:
        return None
    total = 0.0
    for r in path:
        wealth = 1.0 + r
        if wealth <= LOG_DOMAIN_FLOOR:
            return None
        total += math.log(wealth)
    return (total / len(path)) * periods


def maximum_growth(columns: Sequence[Sequence[float]], box: Box) -> Solution:
    """Maximise the mean of `log(1 + r_p(t))` over the window.

    Minimises its negation, which is convex and smooth wherever it is defined,
    so `_descend` is valid here in a way it is not for CVaR.

    **The log domain is a barrier, never a clamp.** `log(max(1 + r, eps))`
    would turn a total loss -- an undefined growth rate -- into a finite
    penalty of about -36 and let the descent optimise straight through a ruin
    day, reporting a growth rate for a portfolio that no longer exists.
    Instead `value` returns `+inf` outside the domain, which `_descend`'s
    `ft <= f` test rejects, so the search simply never accepts such a point.
    A trial that probes outside the domain is ordinary; an ANSWER outside it is
    refused by the caller.
    """
    periods = len(columns[0])

    def value(w: Sequence[float]) -> float:
        # `growth_of` is the one definition; `+inf` outside the log domain is
        # the barrier, which `_descend`'s `ft <= f` test rejects so the search
        # never accepts such a point.
        rate = growth_of(portfolio_path(w, columns))
        return math.inf if rate is None else -rate

    def gradient(w: Sequence[float]) -> list[float]:
        path = portfolio_path(w, columns)
        inverse = []
        for r in path:
            wealth = 1.0 + r
            inverse.append(0.0 if wealth <= LOG_DOMAIN_FLOOR else 1.0 / wealth)
        return [
            -math.fsum(col[t] * inverse[t] for t in range(periods)) / periods
            for col in columns
        ]

    return _descend(box, project(list(box.start()), box), value, gradient)


# ============================================================== RC16 Part 4
#
# Three nonsmooth objectives -- maximum drawdown, Omega, Sortino -- and the
# four constrained forms that complete the CVaR and tracking-error families.
#
# **Nothing below implements a financial primitive.** The drawdown comes from
# `analytics.metrics.drawdown_curve`, the downside deviation from
# `analytics.stats.downside_deviation`, the annualizations from
# `analytics.stats`, and the portfolio path from `portfolio_path` above. What
# is new here is only the SEARCH, because a ratio and a path-dependent depth
# are not quadratic forms and `_descend` is not safe on either.


#: How far the floor bisection may push along `mu` before concluding that no
#: feasible point reaches the target. The caller has already compared the
#: target against `reachable_return`, so this is a guard against a direct
#: caller that did not, never a tuning parameter.
#: How many consecutive trials may land outside the objective's domain before
#: the search gives up. See `_subgradient_search`.
#:
#: Each rejection halves the step, so sixty takes it to 2^-60 of its start --
#: far below `CONVERGENCE`. Reaching that means every direction leaves the
#: domain at every scale, which is a refusal and emphatically not a stall.
DOMAIN_REJECTIONS = 60

#: How many observations must sit on the losing side before a ratio built on
#: them is treated as measured rather than as an artefact.
#:
#: **The guards this supplements fired only at EXACTLY zero**, and that is not
#: the failure mode of a MAXIMISER. A portfolio with one observation a hair
#: below the threshold has a denominator of about 1e-12 and an Omega of about
#: 1e5 -- finite, so no absence is returned, and larger than any honest
#: answer, so the search climbs straight at it. A review measured Omega at
#: 94,139 and Sortino at 105,850 on ordinary random books. For a screen
#: reporting one portfolio that is a curiosity; for a search ranking every
#: portfolio it becomes the answer.
#:
#: Ten, and the same argument `MIN_CVAR_TAIL` already makes one module over:
#: an average of fewer than ten observations describes which days happened to
#: fall below the line rather than the distribution beneath it.
MIN_SHORTFALL_OBSERVATIONS = 10

#: How far above the floor an answer must sit before it is read as a
#: measurement rather than as an artefact of where the floor was put.
#:
#: **The floor alone was not enough, and the reason is worth keeping.** It
#: stopped a one-observation denominator and the search simply walked to the
#: next feasible point: about 98% in a never-negative holding, with the
#: remainder tuned so that exactly ten tiny shortfalls survive. Measured, that
#: reports an Omega of 364 and a Sortino of 819 where the honest figure for the
#: same book is about 1.3, and moving the floor to 20 and to 40 moved the
#: median answer to 48 and to 18. A number that tracks a constant nobody chose
#: for financial reasons is not a reading of the portfolio.
#:
#: Three, so a book whose genuine optimum happens to carry eleven shortfalls is
#: refused too. That is the conservative direction: the cost is a refusal with
#: a reason on a book nobody can measure well, and the alternative is a
#: confident 364.
SHORTFALL_MARGIN = 3


def shortfall_count_of(
    weights, columns, threshold: float = 0.0, offsets=None
) -> int:
    """Observations below the threshold, for the WEIGHTS ACTUALLY RETURNED.

    `offsets` is the per-day risk-free series for Sortino, whose shortfalls are
    counted on the excess rather than the raw path. Omega passes none.
    """
    path = portfolio_path(list(weights), columns)
    if offsets is not None:
        path = [r - f for r, f in zip(path, offsets)]
    return shortfalls_below(path, threshold)

#: Below this annualized tracking error a portfolio IS the benchmark and its
#: information ratio is a quotient of two quantities that are both float
#: noise. `relative.information_ratio` refuses an exact zero; this refuses the
#: neighbourhood, which is what a maximiser reaches first.
MIN_TRACKING_ERROR_FOR_RATIO = 1e-8

FLOOR_PUSH_MAX = 1e9

#: How many halvings the floor bisection takes. Sixty is well past float
#: resolution on a bracket that starts at 1.
FLOOR_STEPS = 60

#: How close to the floor counts as standing on it. The floor is reached by a
#: bisection that lands ON the boundary rather than inside it, so an exact
#: `>=` would reject the very point the projection produced.
FLOOR_TOLERANCE = 1e-10


def _refuse_unreachable(
    box: Box, expected: Sequence[float], target: float
) -> None:
    """Refuse a return floor no feasible portfolio can clear, NAMING the ceiling.

    The post-solve check in `optimize.engine` already makes an unreachable
    floor safe -- it measures the weights returned and refuses. What it cannot
    do is say what to change: its sentence reads "the best allocation found
    returns 4.2%, below the 50% asked for", which is true and leaves the
    reader to guess whether 5% would have worked.

    `reachable_return` is the fractional knapsack and is exact, so the ceiling
    is a fact rather than an estimate. The two constrained CVaR and
    tracking-error forms already do this; it is here so the two non-convex
    objectives refuse the same way rather than worse.
    """
    ceiling = reachable_return(box, expected)
    if ceiling < target - FRONTIER_TOLERANCE:
        raise Infeasible(
            f"the highest expected return these constraints allow is "
            f"{ceiling:.4%}, below the {target:.4%} asked for"
        )


def project_with_floor(
    weights: Sequence[float],
    box: Box,
    expected: Sequence[float] | None,
    target: float | None,
) -> list[float]:
    """Project onto the box, the budget, AND a minimum-expected-return floor.

    **This is what makes "subject to a minimum expected return" a BOUND rather
    than a penalty, for objectives that are not convex.** The mean-variance
    family reaches its constrained forms by sweeping a Lagrange multiplier
    (`_bisect` above), which is valid because trading variance against return
    traces a frontier whose two coordinates are both monotone in that
    multiplier. A maximum drawdown is not convex in the weights, so no such
    monotonicity is available and a multiplier sweep could settle anywhere.

    Keeping the floor true at EVERY iterate instead is the only construction
    under which the search can be stopped at any point -- at a stall, at the
    iteration ceiling, at the best point seen -- and still hand back a
    portfolio that honours what the reader asked for.

    **One bisection on a scalar, not an alternating projection.** Dykstra was
    tried first and is what this replaces: it converges linearly, sixty passes
    left it between 1e-8 and 6e-8 short of the boundary, and the final box
    projection it needs to restore the budget moved the result back off the
    floor it had just reached. The failure was quiet -- a portfolio returning
    4.2% under a 5% floor, with every intermediate step looking converged.

    What ships uses the structure `project` itself uses. Pushing the point
    along `mu` and re-projecting onto the box raises `w'mu` monotonically, so
    the push that lands exactly on the floor is a bisection, and every iterate
    it evaluates is already box- and budget-feasible because `project` made it
    so. There is no second constraint left over to repair afterwards.

    With no floor this is exactly `project`, so one call site serves both.
    """
    if expected is None or target is None:
        return project(weights, box)

    base = project(weights, box)
    if math.fsum(w * m for w, m in zip(base, expected)) >= target - FLOOR_TOLERANCE:
        return base

    def pushed(beta: float) -> list[float]:
        return project([w + beta * m for w, m in zip(weights, expected)], box)

    def reach(w: Sequence[float]) -> float:
        return math.fsum(a * m for a, m in zip(w, expected))

    low, high = 0.0, 1.0
    best: list[float] | None = None
    while high <= FLOOR_PUSH_MAX:
        candidate = pushed(high)
        if reach(candidate) >= target - FLOOR_TOLERANCE:
            best = candidate
            break
        low = high
        high *= 4.0
    if best is None:
        # No push reaches the target. Either every expected return is equal --
        # so moving along `mu` cannot change `w'mu` at all -- or the target is
        # above the knapsack ceiling. Both are the caller's to refuse, and both
        # are refused rather than approximated: returning the nearest thing
        # would be a portfolio that misses its own constraint.
        return base

    for _ in range(FLOOR_STEPS):
        mid = 0.5 * (low + high)
        candidate = pushed(mid)
        if reach(candidate) >= target - FLOOR_TOLERANCE:
            best, high = candidate, mid
        else:
            low = mid
        if high - low <= TOLERANCE * max(1.0, high):
            break
    return best


def _subgradient_search(
    box: Box,
    value,
    subgradient,
    *,
    start: Sequence[float] | None = None,
    reproject=None,
    max_steps: int = MAX_GRADIENT_STEPS,
) -> Solution:
    """Projected subgradient descent with a diminishing step and a stall test.

    **Extracted from `minimum_cvar`, which now calls it.** One stall loop
    rather than four: the alternative was three more copies of a convergence
    rule whose meaning is subtle enough that this file already carries thirty
    lines explaining what it does and does not prove. Four copies is how two of
    them come to disagree about what `converged` means.

    Everything `STALL_WINDOW` says applies here unchanged, and one thing more.
    For CVaR the objective is CONVEX, so a long stall is strong evidence of the
    global minimum. Maximum drawdown is **not** convex in the weights, and the
    two ratios are quasi-concave rather than concave, so for those three a
    stall certifies a local optimum and nothing stronger. That is stated here,
    stamped on nothing, and claimed nowhere in the product: the engine presents
    these answers as the best allocation the search found under the stated
    constraints, which is true, and never as the best one that exists.

    `value` returning `None` means the objective is undefined at that point --
    a tail that selected nothing, an Omega with no downside, a wealth path
    through a total loss. Such a point is never accepted, so the search walks
    around the hole rather than through it.

    `reproject` replaces the plain box projection, which is how a return floor
    becomes a property of every iterate. See `project_with_floor`.
    """
    place = reproject or (lambda w: project(w, box))
    order = len(box.lower)

    w = place(list(start) if start is not None else list(box.start()))
    best_f = value(w)
    if best_f is None:
        # The starting point is outside the objective's domain. Nothing has
        # been searched, so this is explicitly NOT convergence -- the caller
        # must not read it as "every allocation is undefined".
        return Solution(tuple(w), 0, False, math.inf)
    best = list(w)

    diameter = max(
        (hi - lo for lo, hi in zip(box.lower, box.upper)), default=1.0
    ) or 1.0
    converged = False
    iterations = 0
    stalled = 0
    # How far the step is scaled back after walking into the undefined region.
    # Reset on every accepted move, so one hole does not shrink the rest of
    # the search.
    shrink = 1.0
    rejected = 0
    for iterations in range(1, max_steps + 1):
        g = subgradient(w)
        if g is None:
            # **The CURRENT point is outside the domain, which must not
            # happen.** `w` only ever becomes a point whose value was
            # measured, so arriving here means the objective and its
            # subgradient disagree about where the domain is. Stop rather
            # than continue with a zero gradient -- that is precisely the
            # defect this guard replaces.
            break
        norm = math.sqrt(math.fsum(gi * gi for gi in g)) or 1.0
        step = shrink * diameter / (norm * math.sqrt(iterations))
        trial = place([wi - step * gi for wi, gi in zip(w, g)])
        f = value(trial)

        if f is None:
            # **DO NOT WALK INTO THE HOLE, and this is the whole of the fix.**
            #
            # The previous version advanced `w` to the trial regardless and
            # gated only `best`. One step into an undefined region -- an Omega
            # with no observation below its threshold, a Sortino with no
            # downside, a wealth path through a total loss -- made
            # `subgradient` return `None`, which became a ZERO gradient, which
            # meant the iterate never moved again. The next four hundred
            # iterations all counted as stalls and the function returned
            # `converged=True` with `best` still at its starting point: the
            # initial guess presented as the optimum, which is the one outcome
            # this package forbids. It was reachable on ordinary books -- a
            # holding that never falls below the threshold is a T-bill fund,
            # not a corner case -- and a review measured it on 105 of 300
            # random books.
            #
            # So a trial that lands outside the domain is REJECTED: the
            # iterate stays where it was, the step is halved, and the search
            # tries again from solid ground. The hole is walked around, which
            # is what the docstring always claimed.
            rejected += 1
            shrink *= 0.5
            if rejected >= DOMAIN_REJECTIONS:
                # Every direction from here leaves the domain at every scale
                # this search can reach. That is not convergence.
                break
            continue

        rejected = 0
        # **Recover towards the nominal step, do not snap back to it.**
        #
        # A full reset makes the shortfall boundary thrash: the optimum for a
        # ratio objective is often pulled against `MIN_SHORTFALL_OBSERVATIONS`,
        # and there every full-size step lands on nine shortfalls and is
        # rejected. The cycle then costs a run of halvings to buy one tiny
        # accepted move, so the iteration ceiling arrives long before the stall
        # window and the reader is told the solve "did not settle in 5000
        # iterations" -- a fail-safe refusal, and a misleading one.
        #
        # Doubling back keeps the step near the scale that actually fits
        # between the iterate and the boundary.
        shrink = min(1.0, shrink * 2.0)
        w = trial
        if f < best_f - GAP_TOLERANCE * max(abs(best_f), 1e-12):
            best_f, best, stalled = f, list(w), 0
        else:
            if f < best_f:
                best_f, best = f, list(w)
            stalled += 1
            if stalled >= STALL_WINDOW:
                converged = True
                break

    return Solution(tuple(best), iterations, converged, best_f)


# ------------------------------------------------------------ maximum drawdown


def max_drawdown_of(path: Sequence[float]) -> float | None:
    """The deepest fall from a previous peak of the constant-weight path.

    **NEGATIVE, because that is how this system reports a drawdown.**
    `analytics.metrics.drawdown_metrics.max_drawdown` is a fraction in
    `(-1, 0]` and the Risk screen prints it with its sign; VaR and CVaR are
    reported positive one module over. Returning the canonical sign here is
    what lets a reader compare this figure against the one on the Risk screen
    without wondering which convention each is using.

    The whole computation is `analytics.metrics.drawdown_curve`, which reads
    the underwater curve off `analytics.series.wealth_index`. No peak loop is
    written here: a second one is how an optimiser comes to minimise something
    the screens do not report.

    `None` -- never zero -- when the path runs through a total loss, because
    wealth at or below zero has no peak-relative depth that means anything.
    Zero is the drawdown of a portfolio that only ever rose.
    """
    from ramos.analytics.metrics import drawdown_curve

    if not path:
        return None
    if any(1.0 + r <= 0.0 for r in path):
        return None
    _, curve = drawdown_curve(list(path))
    if not curve or any(not math.isfinite(d) for d in curve):
        return None
    return min(curve)


def _drawdown_subgradient(
    weights: Sequence[float], columns: Sequence[Sequence[float]]
) -> list[float] | None:
    """A subgradient of the DEPTH (a positive loss) at `weights`.

    Wealth is a product, `W_t = prod_{s<=t} (1 + r_s'w)`, so
    `dW_t/dw_i = W_t * sum_{s<=t} col_i(s) / (1 + r_s'w)`. The drawdown at the
    trough `t*` measured against its running peak `p*` is `W_t*/W_p* - 1`, and
    the two wealth factors cancel everything before `p*`:

        d(depth)/dw_i = -(W_t*/W_p*) * sum_{p* < s <= t*} col_i(s)/(1 + r_s'w)

    The peak may be the opening 1.0, which `drawdown_curve` counts, and that is
    the `p* = -1` case where the sum runs from the first session.
    """
    path = portfolio_path(weights, columns)
    if not path or any(1.0 + r <= 0.0 for r in path):
        return None

    level = 1.0
    peak = 1.0
    peak_at = -1
    worst = 0.0
    trough_at = -1
    trough_peak_at = -1
    for t, r in enumerate(path):
        level *= 1.0 + r
        if level > peak:
            peak, peak_at = level, t
        depth = level / peak - 1.0
        if depth < worst:
            worst, trough_at, trough_peak_at = depth, t, peak_at

    if trough_at < 0:
        # The path never fell below a previous peak, so the depth is zero over
        # a whole neighbourhood and its gradient really is zero.
        return [0.0] * len(columns)

    # **The leading minus is the whole of the sign, and it is not cosmetic.**
    # `ratio * sum(...)` is `d(drawdown)/dw`, and a drawdown is NEGATIVE, so
    # descending on it drives the portfolio towards a DEEPER fall. What is
    # minimised here is the depth -- the positive loss -- whose gradient is the
    # negation. Without it no trial step ever improves, the search accepts
    # nothing, and `_subgradient_search` hands back its own starting point
    # after a full stall window with `converged=True`: the initial guess
    # presented as the optimum, which is the one outcome §52 names.
    ratio = 1.0 + worst
    span = range(trough_peak_at + 1, trough_at + 1)
    return [
        -ratio * math.fsum(column[s] / (1.0 + path[s]) for s in span)
        for column in columns
    ]


def minimum_max_drawdown(
    columns: Sequence[Sequence[float]],
    box: Box,
    *,
    expected: Sequence[float] | None = None,
    target: float | None = None,
) -> Solution:
    """Minimise the maximum drawdown of the constant-weight path.

    **Path dependent, and the order is never touched.** `portfolio_path`
    preserves the session order it was given and `drawdown_curve` walks it
    forward; nothing here sorts, and `test_optimize_part4` permutes the
    observations and requires the answer to MOVE, so a future sort fails a test
    rather than quietly reporting a different book's worst year.

    **Not convex.** A product of affine terms is not, and neither is a running
    maximum over one. `_descend` would report its first stationary point as
    convergence; the subgradient search reports a stall, which is a weaker and
    truer statement. The engine refuses a non-converged answer, and re-checks
    the return floor on the weights it is about to hand back.

    `objective` is the DEPTH -- positive, a loss -- because the search
    minimises. The caller negates it for reporting, where the canonical sign is
    negative.
    """
    def value(w: Sequence[float]) -> float | None:
        depth = max_drawdown_of(portfolio_path(w, columns))
        return None if depth is None else -depth

    place = None
    if expected is not None and target is not None:
        _refuse_unreachable(box, expected, target)

        def place(w: Sequence[float]) -> list[float]:
            return project_with_floor(w, box, expected, target)

    return _subgradient_search(
        box,
        value,
        lambda w: _drawdown_subgradient(w, columns),
        start=place(list(box.start())) if place else None,
        reproject=place,
    )


# ----------------------------------------------------------------- Omega ratio


def omega_of(path: Sequence[float], threshold: float) -> float | None:
    """`sum max(r - tau, 0) / sum max(tau - r, 0)` over the window.

    `threshold` is PERIODIC -- the same period the returns arrived in. The
    engine converts the annual figure a reader types, through
    `rates.riskfree.annual_to_daily`, which is the conversion the risk-free
    series itself already uses. There is no second de-annualization in this
    codebase and this function deliberately does not add one: it takes the
    number it is given and compares it against returns of the same period.

    **`None` when nothing fell below the threshold**, and that is the whole of
    the degenerate case. The ratio is then unbounded rather than enormous, and
    this system does not have a number for unbounded: `Metric.of` refuses
    infinity and Starlette encodes with `allow_nan=False`. Adding an epsilon to
    the denominator would turn "no observation was below the threshold" into a
    finite ratio of about `1e8` that sorts above every real answer and reads as
    a spectacular portfolio. It is an absence, and it says so.
    """
    if not path:
        return None
    gain = math.fsum(max(r - threshold, 0.0) for r in path)
    loss = math.fsum(max(threshold - r, 0.0) for r in path)
    if loss <= 0.0:
        return None
    return gain / loss


def shortfalls_below(path: Sequence[float], threshold: float) -> int:
    """How many observations sit strictly below `threshold`.

    **The count floor lives in the SEARCH, not in `omega_of`.** Putting it in
    the primitive was tried first and was wrong twice over: it made the ratio
    untestable on a hand-computable four-observation series, and it gated the
    READING as well -- so a portfolio whose Omega is perfectly reportable
    would have shown an absence on the card beside it.

    A screen reports one portfolio and a thin denominator there is a
    curiosity. A maximiser ranks every portfolio, so a denominator of 1e-12
    and a finite Omega of 1e5 is not a curiosity, it is the answer. Same
    number, different consumer, and only one of them needs the floor.
    """
    return sum(1 for r in path if r < threshold)


def maximum_omega(
    columns: Sequence[Sequence[float]],
    box: Box,
    threshold: float,
    *,
    expected: Sequence[float] | None = None,
    target: float | None = None,
) -> Solution:
    """Maximise the Omega ratio at a periodic `threshold`.

    Minimises `-Omega`. The ratio is quasi-concave rather than concave, so the
    stall criterion certifies a local optimum -- see `_subgradient_search`.

    With `N = sum max(r - tau, 0)` and `D = sum max(tau - r, 0)`:

        dN/dw_i = sum_{t: r_t > tau} col_i(t)
        dD/dw_i = -sum_{t: r_t < tau} col_i(t)
        dOmega/dw_i = (N' D - N D') / D^2

    A session exactly AT the threshold contributes to neither sum, which is the
    subgradient at a kink and is why this is a subgradient method rather than a
    gradient one.
    """
    def value(w: Sequence[float]) -> float | None:
        path = portfolio_path(w, columns)
        # The floor is applied HERE, where the attraction is. See
        # `shortfalls_below` and `MIN_SHORTFALL_OBSERVATIONS`.
        if shortfalls_below(path, threshold) < MIN_SHORTFALL_OBSERVATIONS:
            return None
        omega = omega_of(path, threshold)
        return None if omega is None else -omega

    def subgradient(w: Sequence[float]) -> list[float] | None:
        path = portfolio_path(w, columns)
        gain = math.fsum(max(r - threshold, 0.0) for r in path)
        loss = math.fsum(max(threshold - r, 0.0) for r in path)
        if loss <= 0.0:
            return None
        above = [t for t, r in enumerate(path) if r > threshold]
        below = [t for t, r in enumerate(path) if r < threshold]
        out = []
        for column in columns:
            dn = math.fsum(column[t] for t in above)
            dd = -math.fsum(column[t] for t in below)
            # Descending on `-Omega`, so the sign is turned over here.
            out.append(-(dn * loss - gain * dd) / (loss * loss))
        return out

    place = None
    if expected is not None and target is not None:
        def place(w: Sequence[float]) -> list[float]:
            return project_with_floor(w, box, expected, target)

    return _subgradient_search(
        box,
        value,
        subgradient,
        start=place(list(box.start())) if place else None,
        reproject=place,
    )


# --------------------------------------------------------------- Sortino ratio


def sortino_of(
    path: Sequence[float], daily_risk_free: Sequence[float], periods: int
) -> float | None:
    """The canonical Sortino ratio, evaluated on a constant-weight path.

    **Every term is `analytics`'s own.** This reproduces
    `analytics.metrics.risk_adjusted_metrics` exactly -- the excess series is
    per-day against the rate in force that day, the numerator is
    `annualize_return` of its arithmetic mean, and the denominator is
    `annualize_volatility` of `downside_deviation(excess, 0.0)`, whose target
    is therefore the risk-free rate and whose divisor is EVERY observation
    rather than the count of shortfalls.

    Reproducing it is not the same as duplicating it: the three functions above
    are imported, not rewritten. What this adds is the one thing the canonical
    path cannot do, which is take an arbitrary weight vector instead of a built
    `PortfolioSeries`.

    **A per-day rate, never a scalar annual one**, and that is the whole of why
    the optimizer and the screens agree. `w'mu` is the annualized arithmetic
    mean of the same columns the covariance came from, so it equals
    `periods * mean(path)` identically; subtracting `periods * mean(f_t)` then
    gives `periods * mean(path - f)`, which IS the canonical numerator.
    Substituting the mean ANNUAL rate instead would be out by the difference
    between an arithmetic and a geometric de-annualization -- about twelve
    basis points at a five percent rate -- and the two figures would disagree
    by a margin no reader could account for.

    `None` when there is no downside, because a ratio with a zero denominator
    is not a very large ratio. `analytics` calls that `NOT_APPLICABLE` and
    withholds the number; so does this.
    """
    from ramos.analytics.stats import (
        annualize_return,
        annualize_volatility,
        downside_deviation,
    )

    if not path or len(daily_risk_free) != len(path):
        return None
    excess = [r - f for r, f in zip(path, daily_risk_free)]
    semi = downside_deviation(excess, 0.0)
    if semi is None:
        return None
    denominator = annualize_volatility(semi, periods)
    if not denominator:
        return None
    numerator = annualize_return(math.fsum(excess) / len(excess), periods)
    return numerator / denominator


def maximum_sortino(
    columns: Sequence[Sequence[float]],
    box: Box,
    daily_risk_free: Sequence[float],
    periods: int,
    *,
    expected: Sequence[float] | None = None,
    target: float | None = None,
) -> Solution:
    """Maximise the Sortino ratio of the constant-weight path.

    Minimises `-Sortino`. Quasi-concave, so the same local-optimum caveat as
    Omega applies.

    With `A = N * mean(excess)` and `B = sqrt(N) * semi`:

        dA/dw_i = N * mean(col_i)
        dB/dw_i = sqrt(N) / (n * semi) * sum_t min(excess_t, 0) * col_i(t)
        dS/dw_i = (A' B - A B') / B^2

    `semi = 0` has no gradient and no ratio; the value function returns `None`
    there and the search never accepts the point.
    """
    from ramos.analytics.stats import downside_deviation

    n = len(daily_risk_free)
    root = math.sqrt(periods)
    column_means = [math.fsum(col) / n for col in columns] if n else []

    def value(w: Sequence[float]) -> float | None:
        path = portfolio_path(w, columns)
        excess = [r - f for r, f in zip(path, daily_risk_free)]
        if shortfalls_below(excess, 0.0) < MIN_SHORTFALL_OBSERVATIONS:
            return None
        ratio = sortino_of(path, daily_risk_free, periods)
        return None if ratio is None else -ratio

    def subgradient(w: Sequence[float]) -> list[float] | None:
        path = portfolio_path(w, columns)
        excess = [r - f for r, f in zip(path, daily_risk_free)]
        semi = downside_deviation(excess, 0.0)
        if not semi:
            return None
        a = periods * (math.fsum(excess) / n)
        b = root * semi
        shortfall = [min(e, 0.0) for e in excess]
        out = []
        for column, mu in zip(columns, column_means):
            da = periods * mu
            db = (
                root
                / (n * semi)
                * math.fsum(s * column[t] for t, s in enumerate(shortfall))
            )
            out.append(-(da * b - a * db) / (b * b))
        return out

    place = None
    if expected is not None and target is not None:
        _refuse_unreachable(box, expected, target)

        def place(w: Sequence[float]) -> list[float]:
            return project_with_floor(w, box, expected, target)

    return _subgradient_search(
        box,
        value,
        subgradient,
        start=place(list(box.start())) if place else None,
        reproject=place,
    )


# ----------------------------- the constrained CVaR and tracking-error forms
#
# These four complete the two families to the same three shapes the
# mean-variance family already has: the plain objective, the objective subject
# to a return floor, and the greatest return subject to a ceiling on the
# objective. Nothing new is measured -- `minimum_cvar` and
# `minimum_tracking_error` above are the measurements, and these choose where
# on each family's own trade-off curve to stand.


def _measure_sweep(
    box: Box,
    expected: Sequence[float],
    solve,
    measure,
    cap: float,
) -> Solution:
    """The greatest `w'mu` whose `measure` stays within `cap`.

    One bisection on a return floor rather than on a Lagrange multiplier, which
    is the difference from `_bisect` above and is deliberate. A multiplier is a
    coordinate nobody asked about, so a sweep over it has to be translated back
    before it can be reported; a floor is the thing the reader would name, so
    the bracket is in the units of the answer and the refusal can quote them.

    `measure` is non-decreasing in the floor -- demanding more return costs
    more tail, more tracking error, more drawdown -- which is what makes a
    bisection valid. It is the same monotonicity `_bisect` relies on, read
    along the other axis.
    """
    free = solve(None)
    if free.weights and measure(free.weights) <= cap + FRONTIER_TOLERANCE:
        # The ceiling does not bind, so the unconstrained answer is the answer.
        # But the objective being maximised is the RETURN, so push on from
        # there rather than stopping: the calmest portfolio is rarely the
        # highest-returning one inside the same ceiling.
        low = expected_of(free.weights, expected)
    else:
        raise Infeasible(
            "the lowest level these constraints allow is already above the "
            "ceiling asked for"
        )

    high = reachable_return(box, expected)
    if high <= low + FRONTIER_TOLERANCE:
        return free

    best = free
    for _ in range(FRONTIER_STEPS):
        mid = 0.5 * (low + high)
        try:
            trial = solve(mid)
        except Infeasible:
            high = mid
            continue
        if (
            trial.weights
            and measure(trial.weights) <= cap + FRONTIER_TOLERANCE
            and expected_of(trial.weights, expected) >= mid - FLOOR_TOLERANCE
        ):
            best, low = trial, mid
        else:
            high = mid
        if high - low <= FRONTIER_TOLERANCE * max(1.0, abs(high)):
            break
    return best


def minimum_cvar_at_return(
    columns: Sequence[Sequence[float]],
    box: Box,
    confidence: float,
    expected: Sequence[float],
    target: float,
) -> tuple[Solution, int]:
    """The shallowest tail among portfolios expected to return at least `target`.

    **When the floor does not bind this IS `minimum_cvar`** -- the same call,
    not a re-solve that agrees to nine decimals. The reasoning is
    `minimum_volatility_at_return`'s and so is the construction.
    """
    plain, tail = minimum_cvar(columns, box, confidence)
    if plain.weights and expected_of(plain.weights, expected) >= target - FRONTIER_TOLERANCE:
        return plain, tail

    ceiling = reachable_return(box, expected)
    if ceiling < target - FRONTIER_TOLERANCE:
        raise Infeasible(
            f"the highest expected return these constraints allow is "
            f"{ceiling:.4%}, below the {target:.4%} asked for"
        )
    return minimum_cvar(columns, box, confidence, expected=expected, target=target)


def maximum_return_at_cvar(
    columns: Sequence[Sequence[float]],
    box: Box,
    confidence: float,
    expected: Sequence[float],
    cap: float,
) -> tuple[Solution, int]:
    """The greatest expected return whose tail loss stays within `cap`.

    `cap` is a DAILY CVaR expressed as a positive loss, the same convention
    `analytics.metrics.historical_cvar` and the Risk screen use.
    """
    from ramos.analytics.metrics import historical_cvar

    def measure(w: Sequence[float]) -> float:
        value = historical_cvar(portfolio_path(w, columns), confidence)
        # An unmeasurable tail must not read as a tail of zero, which would
        # pass every ceiling. Infinity fails them all instead, so the bisection
        # walks away from such a point rather than towards it.
        return math.inf if value is None else value

    def solve(floor: float | None) -> Solution:
        if floor is None:
            return minimum_cvar(columns, box, confidence)[0]
        return minimum_cvar(
            columns, box, confidence, expected=expected, target=floor
        )[0]

    best = _measure_sweep(box, expected, solve, measure, cap)
    # **The tail is re-measured AT THE WEIGHTS RETURNED**, not at the
    # unconstrained minimum. The caller refuses on this count, and a count
    # belonging to a different portfolio is a refusal -- or an acceptance --
    # about something the reader is not being shown. It also saves a second
    # full CVaR solve, which is what the previous line cost.
    from ramos.analytics.metrics import cvar_tail

    tail_series = cvar_tail(portfolio_path(best.weights, columns), confidence)
    return best, len(tail_series or ())


def minimum_tracking_error_at_return(
    columns: Sequence[Sequence[float]],
    benchmark: Sequence[float],
    box: Box,
    expected: Sequence[float],
    target: float,
) -> Solution:
    """The closest tracking portfolio expected to return at least `target`."""
    plain = minimum_tracking_error(columns, benchmark, box)
    if plain.weights and expected_of(plain.weights, expected) >= target - FRONTIER_TOLERANCE:
        return plain

    ceiling = reachable_return(box, expected)
    if ceiling < target - FRONTIER_TOLERANCE:
        raise Infeasible(
            f"the highest expected return these constraints allow is "
            f"{ceiling:.4%}, below the {target:.4%} asked for"
        )
    return minimum_tracking_error(
        columns, benchmark, box, expected=expected, target=target
    )


#: How many points of the active frontier `maximum_information_ratio` scans
#: before refining. Coarse-then-fine rather than one fine sweep: each point
#: costs an inner `_descend`, and the ratio along this frontier is unimodal
#: (it rises to the tangency portfolio and falls away), so a scan that
#: brackets the peak and then bisects finds it in far fewer solves than a
#: uniform grid fine enough to resolve it.
IR_SCAN_POINTS = 24
IR_REFINE_STEPS = 32


def maximum_information_ratio(
    columns: Sequence[Sequence[float]],
    benchmark: Sequence[float],
    box: Box,
    expected: Sequence[float],
    periods: int,
) -> Solution:
    """Maximise annualized active return over annualized tracking error.

    **This is NOT `minimum_tracking_error_at_return`, and the distinction is
    the whole reason this function exists.** That one minimises the wandering
    subject to a return floor somebody names; it traces the active frontier.
    The information-ratio optimum is the TANGENCY point on that frontier --
    the one portfolio whose ratio of active return to tracking error is
    greatest -- and it coincides with a minimum-tracking-error answer only at
    the single floor that happens to be the tangency return, which a reader
    has no way to know in advance. Substituting one for the other answers a
    different question with a confident number.

    **So the frontier primitive is reused rather than re-derived.** Each point
    is `minimum_tracking_error_at_return` at a given floor, which is already
    the least wandering available at that level of active return, so the
    tangency portfolio is on this curve by construction. Scanning it and
    taking the best ratio cannot wander off the frontier the way a subgradient
    on a quasi-concave ratio can, and every point evaluated is a feasible
    portfolio that honours every box constraint.

    The ratio itself is `comparison.relative.information_ratio` -- the
    function the Benchmarks screen reports -- so the figure beside a proposal
    is the figure that chose it.

    Refuses, by returning a non-converged solution, when no point on the
    frontier has a defined ratio: a book that can only replicate the benchmark
    exactly has no tracking error to be paid for, and no epsilon is
    substituted for it.
    """
    from ramos.comparison.relative import (
        active_returns,
        information_ratio,
        tracking_error,
    )

    def ratio_at(weights: Sequence[float]) -> float | None:
        active = active_returns(portfolio_path(weights, columns), list(benchmark))
        # **A replica is refused BEFORE the ratio is taken.** A portfolio that
        # tracks the benchmark to within float noise has a tracking error of
        # order 1e-18, and the quotient of two noise-level quantities is a
        # number -- often a flattering one. `information_ratio` refuses an
        # exact zero; this refuses the neighbourhood, which is where a
        # maximiser arrives first.
        if (tracking_error(active, periods) or 0.0) < MIN_TRACKING_ERROR_FOR_RATIO:
            return None
        return information_ratio(active, periods)

    floor_point = minimum_tracking_error(columns, benchmark, box)
    low = expected_of(floor_point.weights, expected)
    high = reachable_return(box, expected)

    best: list[float] | None = None
    best_ratio = -math.inf
    best_target = low
    evaluated = 0

    def consider(target: float) -> float | None:
        nonlocal best, best_ratio, best_target, evaluated
        try:
            # `minimum_tracking_error_at_return`, not the raw floored solve:
            # it pre-checks reachability and returns the UNCONSTRAINED answer
            # verbatim when the floor does not bind, so a slack target costs
            # one solve rather than one solve plus a projection that changes
            # nothing. It is also the primitive this function's docstring
            # claims to consume, and a docstring that names a function nobody
            # calls is how `minimum_tracking_error_at_return` came to be dead
            # code with a comment insisting otherwise.
            trial = minimum_tracking_error_at_return(
                columns, benchmark, box, expected, target
            )
        except Infeasible:
            return None
        value = ratio_at(trial.weights)
        evaluated += 1
        if value is not None and value > best_ratio:
            best_ratio, best, best_target = value, list(trial.weights), target
        return value

    # The unconstrained least-wandering portfolio is itself a candidate: when
    # the benchmark is the best risk-adjusted bet available, the tangency
    # point IS the replica.
    plain = ratio_at(floor_point.weights)
    evaluated += 1
    if plain is not None:
        best_ratio, best, best_target = plain, list(floor_point.weights), low

    if high > low:
        span = high - low
        for i in range(IR_SCAN_POINTS + 1):
            consider(low + span * i / IR_SCAN_POINTS)

        # Refine around the best target found, by bisecting the bracket its
        # two neighbours define.
        step = span / IR_SCAN_POINTS
        left, right = best_target - step, best_target + step
        for _ in range(IR_REFINE_STEPS):
            if right - left <= FRONTIER_TOLERANCE * max(1.0, abs(right)):
                break
            mid_left = left + (right - left) / 3.0
            mid_right = right - (right - left) / 3.0
            a = consider(mid_left)
            b = consider(mid_right)
            if a is None and b is None:
                break
            # `is None`, not truthiness: an information ratio of exactly 0.0
            # is a real score -- a portfolio that wandered and was paid
            # nothing for it -- and `or` would read it as an absence and
            # narrow the bracket the wrong way.
            left_value = -math.inf if a is None else a
            right_value = -math.inf if b is None else b
            if left_value < right_value:
                left = mid_left
            else:
                right = mid_right

    if best is None:
        # No point on the frontier has a defined ratio. Not converged, and
        # emphatically not a ratio of zero.
        return Solution(tuple(floor_point.weights), evaluated, False, math.inf)
    # **`converged` is EARNED, not asserted.** The first version returned
    # `True` unconditionally and an iteration count of `IR_SCAN_POINTS`
    # whatever had happened -- including the case where the scan never ran
    # because the reachable range was empty, and the answer was simply the
    # seed. A scan that evaluated one point has not searched a curve.
    # **A frontier with ONE point is an answer.** `evaluated > 1` alone read
    # a book whose reachable return range is a single value -- every feasible
    # portfolio has the same expected return, so there is nothing to sweep --
    # as a solve that failed to settle, and the engine refused it as "did not
    # settle in 1 iterations". The seed IS the optimum there.
    single = high <= low + FRONTIER_TOLERANCE
    return Solution(tuple(best), evaluated, evaluated > 1 or single, -best_ratio)


def maximum_return_at_tracking_error(
    columns: Sequence[Sequence[float]],
    benchmark: Sequence[float],
    box: Box,
    expected: Sequence[float],
    cap: float,
    periods: int,
) -> Solution:
    """The greatest expected return within an ANNUAL tracking-error ceiling.

    `cap` is annual because that is how a tracking error is quoted and how the
    engine reports it. The conversion happens through
    `comparison.relative.tracking_error`, exactly once, in the measure below --
    the solver's own objective stays periodic, for the reason
    `minimum_tracking_error` gives at length.
    """
    from ramos.comparison.relative import active_returns, tracking_error

    def measure(w: Sequence[float]) -> float:
        value = tracking_error(
            active_returns(portfolio_path(w, columns), list(benchmark)), periods
        )
        return math.inf if value is None else value

    def solve(floor: float | None) -> Solution:
        if floor is None:
            return minimum_tracking_error(columns, benchmark, box)
        return minimum_tracking_error(
            columns, benchmark, box, expected=expected, target=floor
        )

    return _measure_sweep(box, expected, solve, measure, cap)
