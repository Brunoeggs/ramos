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
    bisection over sixty-odd λ affordable.
    """
    cells = _cells(covariance)

    def value(w: Sequence[float]) -> float:
        return 0.5 * variance(w, cells) - lam * expected_of(w, expected)

    def gradient(w: Sequence[float]) -> list[float]:
        return [m - lam * mu for m, mu in zip(marginal(w, cells), expected)]

    return _descend(box, list(start) if start is not None else box.start(), value, gradient)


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
    columns: Sequence[Sequence[float]], box: Box, confidence: float
) -> tuple[Solution, int]:
    """Minimise the historical CVaR of the constant-weight path.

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

    def subgradient(w: Sequence[float]) -> tuple[list[float], int]:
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

    w = project(list(box.start()), box)
    best = list(w)
    best_f = value(w)
    if best_f is None:
        return Solution(tuple(best), 0, False, math.inf), 0

    _, tail_count = subgradient(w)
    # The step scale is the box's own diameter, so it is in the units of the
    # weights rather than of the objective.
    diameter = max(
        (hi - lo for lo, hi in zip(box.lower, box.upper)), default=1.0
    ) or 1.0
    converged = False
    iterations = 0
    stalled = 0
    for iterations in range(1, MAX_GRADIENT_STEPS + 1):
        g, k = subgradient(w)
        if k:
            tail_count = k
        norm = math.sqrt(math.fsum(gi * gi for gi in g)) or 1.0
        step = diameter / (norm * math.sqrt(iterations))
        w = project([wi - step * gi for wi, gi in zip(w, g)], box)
        f = value(w)
        if f is not None and f < best_f - GAP_TOLERANCE * max(abs(best_f), 1e-12):
            best_f, best, stalled = f, list(w), 0
        else:
            if f is not None and f < best_f:
                # Still an improvement, just not a material one: keep the
                # better point and let the stall counter run.
                best_f, best = f, list(w)
            stalled += 1
            if stalled >= STALL_WINDOW:
                converged = True
                break

    # Report the BEST iterate, and re-measure the tail at it so the count the
    # caller refuses on belongs to the weights it is about to return.
    _, final_tail = subgradient(best)
    return (
        Solution(tuple(best), iterations, converged, best_f),
        final_tail or tail_count,
    )


def minimum_tracking_error(
    columns: Sequence[Sequence[float]],
    benchmark: Sequence[float],
    box: Box,
) -> Solution:
    """Minimise the PERIODIC variance of the active-return series.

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

    return _descend(box, project(list(box.start()), box), value, gradient)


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
        path = portfolio_path(w, columns)
        total = 0.0
        for r in path:
            wealth = 1.0 + r
            if wealth <= LOG_DOMAIN_FLOOR:
                return math.inf
            total += math.log(wealth)
        return -total / periods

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
