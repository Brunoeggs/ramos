"""Monte Carlo goal projection. Modeled, seeded, and never a measurement.

This is the one Phase 7 module that produces numbers no data supports, and it is
allowed to only because **every input is stated by the person asking**. Nothing
here reads a Phase 2 return, a Phase 4 volatility or a Phase 5 score:

* §42 forbids a realized CAGR standing in for an expected return. A twenty-year
  CAGR of 17% is what happened; using it as an assumption asserts it will happen
  again, and the assertion would be invisible once it was a number on a chart.
* §46 forbids the Phase 5 1-99 score entering the mathematics. It is a reading of
  a six-month probable decline on a bounded axis; it is not a volatility and
  cannot be one.
* §41 forbids inventing the investor's goal. The questionnaire captures a horizon
  *bucket* used to cap risk tolerance; it does not know what the money is for, and
  reading a goal out of it would be a fabrication dressed as personalisation.

So a projection is unavailable until someone supplies the assumptions, which is
the honest state of a system that has never been told the goal. What it does with
them:

**The process.** Geometric Brownian motion, i.i.d. log-normal steps, calibrated
so that the expected wealth multiple over `T` years is exactly `(1 + μ)^T`:

    ν = ln(1 + μ) − σ²/2                      annual log drift
    log rₜ = ν·Δt + σ·√Δt · Z,   Z ~ N(0,1)   one step

Stated plainly rather than implied, because the alternative calibration — using μ
directly as the log drift — quietly turns a stated 7% expectation into a 7%
*median* and a higher mean, and nobody reading the output would know which had
been meant. §45's instruction is to say what the process is and what it is not:
this one has no fat tails, no volatility clustering, no mean reversion, no
correlation with anything, and no regime. Real markets have all five. A
distribution this shape understates the frequency of very bad decades, and that
limitation belongs next to the percentile band rather than in a footnote.

**Reproducibility.** `random.Random(seed)` — an explicitly seeded instance, never
the module-level global, whose Mersenne Twister stream is stable across CPython
versions. Normals come from Box-Muller written out here over `.random()` rather
than from `random.gauss`, which keeps a cached spare value between calls: with a
cache, the numbers a path receives depend on how many draws happened before it,
so refactoring a loop would silently change every result. Pairs are consumed
whole, so the stream position is a pure function of the step count. Same inputs
plus same seed give an identical payload, which is what makes a projection
quotable in a report at all.

**Depletion is absorbing.** A path whose wealth reaches zero stays at zero. It
does not go negative and it does not recover, because a portfolio cannot fund a
withdrawal it does not have and modelling an overdraft would let a failed plan
report a positive median.
"""

from __future__ import annotations

import math
import random
import time
from collections.abc import Sequence

from ramos.deliverables.types import (
    GoalInputs,
    GoalProjection,
    GoalStatus,
    WealthBand,
    percentile,
)

#: Defaults, both explicit in the payload so a reader never has to assume them.
#: 2,000 paths at monthly steps is enough that the reported percentiles are stable
#: to well under a percentage point of wealth, and fast enough to run inside a
#: request — measured, not guessed.
DEFAULT_SIMULATIONS = 2000
DEFAULT_STEPS_PER_YEAR = 12
DEFAULT_SEED = 20260819

MAX_SIMULATIONS = 20000
MAX_STEPS_PER_YEAR = 12

#: Band points are recorded at year boundaries. Capped so a hundred-year horizon
#: does not put a hundred rows into every payload that carries a projection.
MAX_BANDS = 40

_LIMITATION = (
    "Log-normal independent steps: no fat tails, no volatility clustering, no "
    "mean reversion and no regimes. Real markets have all four, so this "
    "distribution understates how often a very bad decade happens."
)


def project(
    inputs: GoalInputs,
    *,
    seed: int = DEFAULT_SEED,
    simulations: int = DEFAULT_SIMULATIONS,
    steps_per_year: int = DEFAULT_STEPS_PER_YEAR,
) -> GoalProjection:
    """Run the simulation. Pure apart from a wall-clock read for `compute_ms`."""
    status, problems = inputs.validate()
    if status is not GoalStatus.AVAILABLE:
        return GoalProjection(
            status=status,
            inputs=inputs,
            seed=seed,
            simulations=simulations,
            steps_per_year=steps_per_year,
            problems=problems,
            notes=(_LIMITATION,),
        )

    sims = max(1, min(int(simulations), MAX_SIMULATIONS))
    per_year = max(1, min(int(steps_per_year), MAX_STEPS_PER_YEAR))

    started = time.perf_counter()

    mu = float(inputs.expected_return)
    sigma = float(inputs.expected_volatility)
    if 1.0 + mu <= 0.0:
        return GoalProjection(
            status=GoalStatus.INPUTS_INVALID,
            inputs=inputs,
            seed=seed,
            simulations=sims,
            steps_per_year=per_year,
            problems=("expected_return: a total loss every year has no log drift",),
            notes=(_LIMITATION,),
        )

    dt = 1.0 / per_year
    drift = (math.log1p(mu) - 0.5 * sigma * sigma) * dt
    shock = sigma * math.sqrt(dt)
    steps = max(1, int(round(float(inputs.horizon_years) * per_year)))

    # The goal is stated in today's money. Comparing it against wealth measured in
    # the money of the horizon date would flatter the plan by whatever inflation
    # was assumed, so the goal is carried forward instead of the wealth being
    # discounted back — same comparison, and the number the reader typed stays
    # visible beside the one it is being tested against.
    real_goal = float(inputs.goal_amount) * (1.0 + float(inputs.inflation)) ** float(
        inputs.horizon_years
    )

    # Which steps end a year, for the band rows.
    band_steps = _band_steps(steps, per_year)
    band_values: dict[int, list[float]] = {s: [] for s in band_steps}

    endings: list[float] = []
    depleted = 0

    rng = random.Random(seed)
    normals = _Normals(rng)

    contribution_0 = float(inputs.annual_contribution) / per_year
    withdrawal = float(inputs.annual_withdrawal) / per_year
    growth = float(inputs.contribution_growth)

    for _ in range(sims):
        wealth = float(inputs.starting_wealth)
        died = False
        for step in range(1, steps + 1):
            if wealth > 0.0:
                wealth *= math.exp(drift + shock * normals.next())
            else:
                # Absorbing: consume a draw anyway so the random stream stays a
                # function of the step count and not of which paths survived.
                normals.next()
            year_index = (step - 1) // per_year
            flow = contribution_0 * ((1.0 + growth) ** year_index) - withdrawal
            wealth += flow
            if wealth <= 0.0:
                wealth = 0.0
                died = True
            if step in band_values:
                band_values[step].append(wealth)
        endings.append(wealth)
        if died:
            depleted += 1

    endings.sort()
    reached = sum(1 for w in endings if w >= real_goal)
    shortfalls = sorted(real_goal - w for w in endings if w < real_goal)

    bands = tuple(
        WealthBand(
            year=step / per_year,
            p5=percentile(sorted(vals), 0.05),
            p25=percentile(sorted(vals), 0.25),
            p50=percentile(sorted(vals), 0.50),
            p75=percentile(sorted(vals), 0.75),
            p95=percentile(sorted(vals), 0.95),
        )
        for step, vals in sorted(band_values.items())
        if vals
    )

    notes = [_LIMITATION]
    if inputs.inflation:
        notes.append(
            f"The {inputs.goal_amount:,.0f} goal is stated in today's money and "
            f"tested against {real_goal:,.0f} at the horizon, after "
            f"{inputs.inflation * 100:.1f}% inflation a year."
        )
    if depleted:
        notes.append(
            f"{depleted} of {sims} paths ran out of money before the horizon. A "
            "median line cannot show that, which is why the count is reported."
        )
    notes.append(
        "Every figure is a percentile of a simulated distribution, not a "
        "forecast and not an observation. No path here happened."
    )

    return GoalProjection(
        status=GoalStatus.AVAILABLE,
        inputs=inputs,
        seed=seed,
        simulations=sims,
        steps_per_year=per_year,
        probability_of_goal=reached / sims,
        median_ending_wealth=percentile(endings, 0.50),
        mean_ending_wealth=math.fsum(endings) / sims,
        percentiles={
            "p5": percentile(endings, 0.05),
            "p10": percentile(endings, 0.10),
            "p25": percentile(endings, 0.25),
            "p50": percentile(endings, 0.50),
            "p75": percentile(endings, 0.75),
            "p90": percentile(endings, 0.90),
            "p95": percentile(endings, 0.95),
        },
        bands=bands,
        median_shortfall=percentile(shortfalls, 0.50) if shortfalls else None,
        worst_shortfall=shortfalls[-1] if shortfalls else None,
        shortfall_paths=len(shortfalls),
        depleted_paths=depleted,
        real_goal_amount=real_goal,
        notes=tuple(notes),
        compute_ms=(time.perf_counter() - started) * 1000.0,
    )


def _band_steps(steps: int, per_year: int) -> list[int]:
    """Year boundaries, thinned to at most `MAX_BANDS`, always including the end."""
    years = steps // per_year
    if years <= 0:
        return [steps]
    stride = max(1, math.ceil(years / MAX_BANDS))
    out = [y * per_year for y in range(stride, years + 1, stride)]
    if steps not in out:
        out.append(steps)
    return sorted(set(out))


class _Normals:
    """Standard normals by Box-Muller, two per pair of uniforms.

    Written out rather than taken from `random.gauss` because that method caches
    a spare value on the instance: the draw a given step receives would then
    depend on how many draws the surrounding code had made, so a refactor that
    changed the loop structure would change every projection while leaving the
    seed untouched. Here the stream position is exactly two uniforms per two
    normals, and nothing else can perturb it.
    """

    __slots__ = ("_rng", "_spare", "_has_spare")

    def __init__(self, rng: random.Random) -> None:
        self._rng = rng
        self._spare = 0.0
        self._has_spare = False

    def next(self) -> float:
        if self._has_spare:
            self._has_spare = False
            return self._spare
        # `1 - random()` so the argument to log is in (0, 1] and never zero.
        u1 = 1.0 - self._rng.random()
        u2 = self._rng.random()
        radius = math.sqrt(-2.0 * math.log(u1))
        angle = 2.0 * math.pi * u2
        self._spare = radius * math.sin(angle)
        self._has_spare = True
        return radius * math.cos(angle)


def deterministic(values: Sequence[float]) -> bool:
    """Whether every value is the same, to floating-point tolerance.

    Used by the zero-volatility test: with `sigma = 0` the shock term vanishes
    and every path must be identical, which is the cheapest possible check that
    the drift and the randomness have not been accidentally coupled.
    """
    if not values:
        return True
    first = values[0]
    return all(abs(v - first) <= 1e-9 * max(1.0, abs(first)) for v in values)
