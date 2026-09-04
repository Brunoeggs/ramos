"""The one linear-algebra primitive Phase 6 needs and the codebase did not have.

Phase 4 got by on quadratic forms, a matrix-vector product and a Jacobi
eigensolver, none of which requires solving a system. Conditional propagation
does: `Sigma_SS x = s` has to be solved for `x` before anything can be
propagated. Nothing else in `services/analytics/src` solves a linear system, so
this is genuinely new rather than a reimplementation of something already here.

**Still no numpy.** The systems this solves are `k x k` where `k` is the number of
*directly shocked* securities — one to a handful, never the whole book. Gaussian
elimination on a 5x5 costs microseconds; the measured figures are in
`docs/scenario-methodology.md`.

**Partial pivoting, and a refusal rather than a repair.** The pivot is the
largest available magnitude in the column, which is what keeps elimination stable
when the shocked securities are merely similar rather than identical. When they
are close enough to identical that no usable pivot exists, `solve` returns `None`.
It does not add a ridge, it does not perturb the diagonal, and it does not fall
back to a pseudo-inverse: Phase 4's rule is that matrix validity is measured and
never silently repaired, and a propagated shock built on a repaired matrix would
arrive looking exactly as settled as one built on a sound matrix. See
`ScenarioStatus.ILL_CONDITIONED` for what the caller does with the refusal.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

#: Below this the pivot is treated as no pivot at all. Scaled by the magnitude of
#: the matrix so it means the same thing for a covariance in daily units (~1e-4)
#: as for one in annualized units (~1e-2) — an absolute floor would refuse every
#: daily covariance and accept every annualized one.
PIVOT_TOLERANCE = 1e-12


def solve(
    matrix: Sequence[Sequence[float]], rhs: Sequence[Sequence[float]]
) -> list[list[float]] | None:
    """Solve `matrix @ x = rhs` for `x`. `None` when the matrix is not usable.

    `matrix` is `k x k`, `rhs` is `k x m` (several right-hand sides at once), and
    the result is `k x m`. Returning `None` rather than raising is deliberate: a
    shocked set that turns out to be collinear is an ordinary thing for a user to
    ask for, not a programming error, and the caller answers it with a status.
    """
    k = len(matrix)
    if k == 0 or any(len(row) != k for row in matrix):
        return None
    if len(rhs) != k or not rhs or any(len(row) != len(rhs[0]) for row in rhs):
        return None

    width = len(rhs[0])
    work = [list(matrix[i]) + list(rhs[i]) for i in range(k)]
    if any(not math.isfinite(v) for row in work for v in row):
        return None

    scale = max((abs(v) for row in matrix for v in row), default=0.0)
    if scale <= 0.0:
        return None
    floor = PIVOT_TOLERANCE * scale

    for col in range(k):
        pivot = max(range(col, k), key=lambda r: abs(work[r][col]))
        if abs(work[pivot][col]) <= floor:
            # Singular to working precision. No jitter, no ridge, no pseudo-inverse.
            return None
        work[col], work[pivot] = work[pivot], work[col]

        divisor = work[col][col]
        work[col] = [v / divisor for v in work[col]]
        for row in range(k):
            if row == col:
                continue
            factor = work[row][col]
            if factor == 0.0:
                continue
            work[row] = [a - factor * b for a, b in zip(work[row], work[col])]

    out = [row[k : k + width] for row in work]
    if any(not math.isfinite(v) for row in out for v in row):
        return None
    return out


def condition_estimate(matrix: Sequence[Sequence[float]]) -> float | None:
    """Condition number from the spectrum, or `None` if it cannot be measured.

    Reuses Phase 4's Jacobi eigensolver rather than estimating a norm, so the
    number here means the same thing as the condition number `risk.matrix.validity`
    reports and the two cannot disagree about the same matrix.
    """
    from ramos.risk.spectral import symmetric_eigen

    spectrum = symmetric_eigen(matrix)
    if spectrum is None or not spectrum.converged or not spectrum.values:
        return None

    magnitudes = [abs(v) for v in spectrum.values]
    largest = max(magnitudes)
    if largest <= 0.0:
        return None
    smallest = min(magnitudes)
    if smallest <= 0.0:
        return math.inf
    return largest / smallest
