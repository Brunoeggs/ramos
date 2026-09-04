"""Scaffolding for the Phase 4 risk tests.

Builds `RiskState`s the way the pipeline does — through the real covariance,
correlation and validity path — so a test compares the same object the screen
renders. Nothing here stubs the matrix.

Return generators are seeded and deterministic. Every test that asserts a number
either computes it by hand from a tiny matrix, or checks an identity that must hold
for any input; none of them assert a figure that came out of a previous run.
"""

from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence
from datetime import date, timedelta

from ramos.risk.matrix import correlation_matrix, covariance_matrix, validity
from ramos.risk.types import RiskConventions, RiskState

START = date(2015, 1, 1)


def sessions(n: int, start: date = START) -> list[date]:
    """`n` consecutive weekdays, matching the Phase 3 helper."""
    out: list[date] = []
    day = start
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


def state_from(
    columns: Mapping[str, Sequence[float]],
    weights: Mapping[str, float],
    *,
    cash: float = 0.0,
    days: Sequence[date] | None = None,
    conventions: RiskConventions | None = None,
) -> RiskState:
    """A risk state built through the real matrix path.

    `weights` is keyed by ticker and may omit a security, which then carries zero
    weight — useful for a state that holds an instrument only so its returns are
    in the matrix.
    """
    tickers = tuple(sorted(columns))
    length = len(next(iter(columns.values()))) if columns else 0
    cov = covariance_matrix(columns, tickers)
    return RiskState(
        tickers=tickers,
        days=tuple(days or sessions(length)),
        columns={t: tuple(columns[t]) for t in tickers},
        weights=tuple(float(weights.get(t, 0.0)) for t in tickers),
        cash_weight=float(cash),
        covariance=cov,
        correlation=correlation_matrix(cov) if cov else None,
        validity=validity(cov) if cov else None,  # type: ignore[arg-type]
        conventions=conventions or RiskConventions(),
    )


def factor_returns(n: int, *, sigma: float = 0.010, seed: int = 7) -> list[float]:
    rng = random.Random(seed)
    return [rng.gauss(0.0, sigma) for _ in range(n)]


def loaded_on(
    factor: Sequence[float], beta: float, *, noise: float = 0.006, seed: int = 1
) -> list[float]:
    """A security that loads on `factor` with a known beta plus known noise."""
    rng = random.Random(seed)
    return [beta * f + rng.gauss(0.0, noise) for f in factor]


def fixed_weight_series(state: RiskState) -> list[float]:
    """`Σ wᵢ rᵢ(t)` computed independently of the engine.

    The second path every modeled-volatility assertion is checked against. Written
    out longhand here on purpose: importing the engine's own helper would make the
    check a tautology.
    """
    return [
        math.fsum(
            state.weights[i] * state.columns[state.tickers[i]][t]
            for i in range(state.order)
        )
        for t in range(state.observations)
    ]


#: A covariance matrix small enough to verify by hand.
#:
#:     Σ = [[0.04, 0.006],
#:          [0.006, 0.09]]
#:
#: With w = (0.5, 0.5):
#:     wᵀΣw = 0.25(0.04) + 2(0.25)(0.006) + 0.25(0.09) = 0.01 + 0.003 + 0.0225
#:          = 0.0355
#:     σₚ   = 0.188414...
#:     (Σw)₁ = 0.5(0.04) + 0.5(0.006) = 0.023
#:     (Σw)₂ = 0.5(0.006) + 0.5(0.09) = 0.048
#:     MCTR₁ = 0.023 / 0.188414 = 0.122072...
#:     MCTR₂ = 0.048 / 0.188414 = 0.254758...
#:     CCTR₁ = 0.061036...,  CCTR₂ = 0.127379...
#:     Σ CCTR = 0.188414... = σₚ  ✓
HAND_MATRIX = ((0.04, 0.006), (0.006, 0.09))
HAND_WEIGHTS = (0.5, 0.5)
HAND_VARIANCE = 0.0355
HAND_VOLATILITY = math.sqrt(0.0355)
