"""Scaffolding for the Phase 6 tests.

Two kinds of helper.

`state(...)` builds a `RiskState` from a volatility vector and a correlation
matrix, which is the form a test wants to reason in: "two securities, one twice as
volatile, correlated 0.8" is a sentence, and the covariance matrix that expresses
it is not. Every fixture here is *checked for validity on construction* — an
earlier draft of these tests used a correlation matrix that was not positive
semi-definite (0.8 and 0.8 against a third name, which no three random variables
can satisfy) and the engine correctly refused it, which read as a bug in the
engine until the matrix was examined.

`returns(...)` builds hand-computable return columns, so a replay test can state
the answer it expects rather than recomputing the engine's arithmetic with the
engine's own code.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import date, timedelta

from ramos.risk.matrix import RiskMatrix, correlation_matrix, validity
from ramos.risk.types import RiskConventions, RiskState


def covariance(
    sigmas: Sequence[float], correlations: Sequence[Sequence[float]]
) -> list[list[float]]:
    """`Sigma_ij = rho_ij sigma_i sigma_j`, in whatever units `sigmas` carries."""
    n = len(sigmas)
    return [
        [correlations[i][j] * sigmas[i] * sigmas[j] for j in range(n)] for i in range(n)
    ]


def state(
    tickers: Sequence[str],
    weights: Sequence[float],
    sigmas: Sequence[float],
    correlations: Sequence[Sequence[float]],
    *,
    observations: int = 500,
    check: bool = True,
) -> RiskState:
    """A `RiskState` with a hand-specified covariance.

    `check` asserts the resulting matrix is one a covariance matrix could be. It
    defaults to on because a fixture that is not a valid covariance matrix tests
    the engine's refusal rather than the behaviour the test meant to exercise, and
    the failure looks identical to a defect.
    """
    cells = covariance(sigmas, correlations)
    matrix = RiskMatrix(
        tickers=tuple(tickers),
        cells=tuple(tuple(row) for row in cells),
        basis="covariance",
        observations=observations,
    )
    measured = validity(matrix)
    if check:
        assert measured.usable, (
            f"this fixture is not a valid covariance matrix "
            f"({measured.status.value}); the correlations cannot all hold at once"
        )
    days = tuple(date(2024, 1, 1) + timedelta(days=i) for i in range(observations))
    return RiskState(
        tickers=tuple(tickers),
        days=days,
        columns={t: tuple(0.0 for _ in range(observations)) for t in tickers},
        weights=tuple(weights),
        cash_weight=1.0 - math.fsum(weights),
        covariance=matrix,
        correlation=correlation_matrix(matrix),
        validity=measured,
        conventions=RiskConventions(),
    )


def independent(tickers: Sequence[str], weights: Sequence[float], sigma: float = 0.2):
    """A book whose holdings are uncorrelated. Direct-shock arithmetic is exact here."""
    n = len(tickers)
    identity = [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]
    return state(tickers, weights, [sigma] * n, identity)
