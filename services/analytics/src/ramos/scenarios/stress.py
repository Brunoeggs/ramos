"""Stressed volatility and stressed correlation. Risk only, never return.

**The distinction this module must not blur.** Raising a covariance matrix says
the book *could move more*. It says nothing whatever about which direction. Turning
a raised covariance into a portfolio loss would be inventing a return nobody
supplied, and it is the easiest mistake in this phase to make and the hardest to
notice, because the resulting number looks exactly like a scenario loss. The type
system carries the rule: `RiskStress` has no field a loss could be written into.

**Volatility scales; covariance scales by the square.** If every security's
volatility is multiplied by `m` and correlations are held, then

    Sigma' = D' R D'  where  D' = m D,  so  Sigma' = m^2 Sigma

A multiplier of 2 is a covariance multiplier of 4. Writing `2 x` on a covariance
and calling it a doubling of volatility understates the stress by half, and the
error survives every test that does not specifically look for it.

**Correlation stress converges toward a single factor; it does not add a number.**
The naive transformation — add 0.2 to every off-diagonal — breaks two things at
once: it can push a cell past 1, and it routinely destroys positive
semi-definiteness, producing a "correlation matrix" describing no possible set of
random variables. Measured here: adding 0.60 to the off-diagonals of an ordinary
3x3 correlation matrix gives a smallest eigenvalue of -0.19.

Instead:

    R' = (1 - lambda) R + lambda E     where E is the all-ones matrix

which is a convex combination of two positive semi-definite matrices — `R`, and
`E = 1 1^T`, which is rank one with eigenvalues `(n, 0, ..., 0)`. A convex
combination of PSD matrices is PSD, so **validity is preserved by construction,
for every lambda in [0, 1], with nothing repaired afterwards.** The diagonal is
exactly 1 because `(1-lambda) + lambda = 1`, and every cell stays inside
`[2*lambda - 1, 1]`, hence inside `[-1, 1]`.

This honours Phase 4's rule that matrix validity is measured and never silently
repaired: there is no nearest-PSD projection here because none is needed. The
result is still measured — `validity()` runs on the stressed matrix and its status
is reported — but for this transformation the measurement is a confirmation rather
than a gate.

`lambda` is *correlation convergence*: the fraction of the way from the measured
correlation structure to a world with a single common factor. Zero returns the
matrix untouched, bit for bit. One is total diversification collapse. Negative
correlations converge upward too, which is the point — a hedge that stops working
is what stress means.
"""

from __future__ import annotations

import math

from ramos.risk.matrix import RiskMatrix, correlation_matrix, validity
from ramos.risk.types import RiskState


def volatilities(covariance: RiskMatrix) -> list[float]:
    """Per-security volatility from the covariance diagonal, in the matrix's units.

    A zero diagonal means the security did not move in the window. It stays zero:
    a security with no measured variance has none, and substituting a floor would
    assert a risk the sample does not show.
    """
    return [math.sqrt(max(0.0, covariance.cells[i][i])) for i in range(len(covariance.tickers))]


def converge_correlation(correlation: RiskMatrix, convergence: float) -> RiskMatrix:
    """`R' = (1-lambda) R + lambda E`. PSD-preserving by construction.

    `convergence` of 0 returns cells identical to the input — not merely equal
    within tolerance, but the same floats, because `1.0 * x + 0.0 * 1.0` is exact
    in IEEE arithmetic for finite `x`. A test asserts it.
    """
    lam = float(convergence)
    if lam == 0.0:
        return correlation
    keep = 1.0 - lam
    n = len(correlation.tickers)
    cells = tuple(
        tuple(
            1.0 if i == j else keep * correlation.cells[i][j] + lam
            for j in range(n)
        )
        for i in range(n)
    )
    return RiskMatrix(
        tickers=correlation.tickers,
        cells=cells,
        basis="correlation",
        annualized=correlation.annualized,
        periods_per_year=correlation.periods_per_year,
        observations=correlation.observations,
    )


def rebuild_covariance(
    correlation: RiskMatrix,
    sigmas: list[float],
    *,
    annualized: bool,
    periods_per_year: int,
    observations: int,
) -> RiskMatrix:
    """`Sigma_ij = rho_ij * sigma_i * sigma_j`.

    The inverse of `risk.matrix.correlation_matrix`, which the codebase did not
    have because nothing before Phase 6 needed to go back the other way. The
    diagonal is written as `sigma_i^2` directly rather than as `rho_ii * sigma_i *
    sigma_j`, so a correlation matrix whose diagonal drifted from exactly 1 cannot
    quietly rescale the variances.
    """
    n = len(correlation.tickers)
    cells = tuple(
        tuple(
            (sigmas[i] * sigmas[i]) if i == j else correlation.cells[i][j] * sigmas[i] * sigmas[j]
            for j in range(n)
        )
        for i in range(n)
    )
    return RiskMatrix(
        tickers=correlation.tickers,
        cells=cells,
        basis="covariance",
        annualized=annualized,
        periods_per_year=periods_per_year,
        observations=observations,
    )


def stressed_covariance(
    covariance: RiskMatrix,
    *,
    volatility_multiplier: float = 1.0,
    correlation_convergence: float = 0.0,
) -> RiskMatrix | None:
    """One stressed covariance, built from stressed volatilities and correlations.

    Composed rather than applied in sequence: the stressed matrix is
    `D' R' D'` computed in one step from both assumptions, so there is no order in
    which volatility is applied "before" or "after" correlation and therefore no
    order that could change the answer. Independently mutating covariance cells to
    achieve the same thing would let the two assumptions interfere.
    """
    if covariance is None or not covariance.tickers:
        return None
    m = float(volatility_multiplier)
    lam = float(correlation_convergence)
    if not math.isfinite(m) or not math.isfinite(lam):
        return None
    if m <= 0.0 or not 0.0 <= lam <= 1.0:
        return None

    if m == 1.0 and lam == 0.0:
        return covariance

    correlation = correlation_matrix(covariance)
    if correlation is None:
        return None

    sigmas = [v * m for v in volatilities(covariance)]
    stressed_correlation = converge_correlation(correlation, lam)
    return rebuild_covariance(
        stressed_correlation,
        sigmas,
        annualized=covariance.annualized,
        periods_per_year=covariance.periods_per_year,
        observations=covariance.observations,
    )


def stress_state(
    base: RiskState,
    *,
    volatility_multiplier: float = 1.0,
    correlation_convergence: float = 0.0,
) -> RiskState | None:
    """Derive a stressed child state. **The base is never touched.**

    Follows the Phase 4 what-if pattern exactly: build a new state sharing what did
    not change, replace what did, and leave the parent as it was. `with_weights`
    could not be reused because what changes here is the matrix rather than the
    weights, so the state is rebuilt directly — with `derived_from` stamped so a
    reader of the child can tell it is not a measurement.
    """
    import dataclasses

    covariance = base.covariance
    if covariance is None:
        return None
    stressed = stressed_covariance(
        covariance,
        volatility_multiplier=volatility_multiplier,
        correlation_convergence=correlation_convergence,
    )
    if stressed is None:
        return None

    stressed_correlation = correlation_matrix(stressed)
    measured = validity(stressed)

    conventions = dataclasses.replace(
        base.conventions,
        what_if_funding=None,
    )
    return dataclasses.replace(
        base,
        covariance=stressed,
        correlation=stressed_correlation,
        validity=measured,
        conventions=conventions,
        derived_from="risk_stress",
    )
