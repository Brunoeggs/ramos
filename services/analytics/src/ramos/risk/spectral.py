"""Symmetric eigendecomposition, and the risk concentration read off it.

Pure Python, builtin floats, no numpy — the same rule the rest of this engine
follows, and here it is a measured choice rather than an inherited one. The costs
were timed before the decision: for a thirty-position book over 4,894 sessions the
covariance matrix takes ~161 ms and this decomposition ~18 ms, both paid once per
risk state; the only thing that runs per slider movement is a quadratic form at
~0.06 ms. numpy would buy nothing a reader could not already afford, and would
introduce the one class of bug `CLAUDE.md` singles out — a numpy scalar that
survives every arithmetic check and then fails at `json.dumps`.

The algorithm is **cyclic Jacobi rotation**, which is the right choice here for a
reason beyond convenience. It is unconditionally stable for real symmetric
matrices, it computes small eigenvalues to high relative accuracy — precisely the
ones that matter when asking whether a covariance matrix is near-singular — and
every step is a plane rotation a reader can check by hand. A QR iteration would be
faster asymptotically and none of those three things.

**Eigenvectors are sign-indeterminate.** `v` and `-v` are the same principal
component, so nothing here may depend on a sign, and neither may any test. The
convention applied at the end — flip each vector so its largest-magnitude entry is
positive — exists to make output *stable across runs*, not to make it meaningful.
It is a display convention and is documented as one.

**A principal component is not a factor.** PC1 is the direction of greatest
variance in this sample, which is frequently market-like and is never guaranteed to
be. Nothing in this module names a component, and the screen does not either.
Attaching "market" or "growth" to a PC requires a factor model with factor
returns, which is not what an eigendecomposition of a covariance matrix is.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from ramos.analytics.types import finite

#: Cyclic sweeps before giving up. Jacobi converges quadratically once the
#: off-diagonal mass is small, so a symmetric matrix of any size this engine will
#: ever see converges in well under ten; sixty is a runaway guard, not a budget.
MAX_SWEEPS = 60

#: Off-diagonal mass below which the matrix is diagonal enough to stop. Compared
#: against the sum of squared off-diagonal entries, scaled by the matrix norm so
#: the test means the same thing for a covariance matrix of daily returns (entries
#: ~1e-4) as for a correlation matrix (entries ~1).
CONVERGENCE = 1e-18


@dataclass(frozen=True, slots=True)
class Eigen:
    """A symmetric matrix's spectrum, ordered by descending eigenvalue.

    `vectors[k]` is the eigenvector for `values[k]`, as a row. Column-major would
    match the linear-algebra convention and read worse everywhere it is used here.
    """

    values: tuple[float, ...]
    vectors: tuple[tuple[float, ...], ...]
    #: Sweeps actually performed. Equal to `MAX_SWEEPS` means it did not converge.
    sweeps: int = 0
    converged: bool = True

    @property
    def order(self) -> int:
        return len(self.values)


def symmetric_eigen(matrix: Sequence[Sequence[float]]) -> Eigen | None:
    """Eigenvalues and eigenvectors of a real symmetric matrix, largest first.

    `None` when the matrix is empty, ragged, or holds a value that is not finite —
    a caller that has already checked validity will never see it, and one that has
    not should not get a spectrum for a matrix that has no numbers in it.

    The input is **not** symmetrized. A caller passing a matrix whose upper and
    lower triangles disagree has a bug upstream, and quietly averaging the two
    would hide it; `matrix.validity` is where that is caught and reported.
    """
    n = len(matrix)
    if n == 0:
        return None
    for row in matrix:
        if len(row) != n:
            return None
        for value in row:
            if not isinstance(value, (int, float)) or not math.isfinite(value):
                return None

    # Working copies. The input is read-only as far as this function is concerned.
    a = [[float(x) for x in row] for row in matrix]
    v = [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]

    scale = math.fsum(a[i][i] ** 2 for i in range(n)) or 1.0
    sweeps = 0
    converged = n == 1

    for sweep in range(MAX_SWEEPS):
        sweeps = sweep + 1
        off = math.fsum(a[i][j] ** 2 for i in range(n) for j in range(i + 1, n))
        if off <= CONVERGENCE * scale:
            converged = True
            break
        for p in range(n - 1):
            for q in range(p + 1, n):
                apq = a[p][q]
                if apq == 0.0:
                    continue
                # The rotation that zeroes a[p][q]. Written in the numerically
                # stable form: taking `t` as the smaller root keeps |t| <= 1, so
                # the rotation angle stays under 45 degrees and cancellation
                # cannot amplify. The textbook tan(2θ) form loses precision
                # exactly where the two diagonal entries are close, which for a
                # covariance matrix is the near-degenerate case that matters most.
                theta = (a[q][q] - a[p][p]) / (2.0 * apq)
                if math.isinf(theta):
                    t = 0.0
                else:
                    denominator = abs(theta) + math.sqrt(theta * theta + 1.0)
                    t = math.copysign(1.0, theta) / denominator
                c = 1.0 / math.sqrt(t * t + 1.0)
                s = t * c

                for r in range(n):
                    arp, arq = a[r][p], a[r][q]
                    a[r][p] = c * arp - s * arq
                    a[r][q] = s * arp + c * arq
                for r in range(n):
                    apr, aqr = a[p][r], a[q][r]
                    a[p][r] = c * apr - s * aqr
                    a[q][r] = s * apr + c * aqr
                for r in range(n):
                    vrp, vrq = v[r][p], v[r][q]
                    v[r][p] = c * vrp - s * vrq
                    v[r][q] = s * vrp + c * vrq
    else:
        converged = False

    pairs = [(a[i][i], [v[r][i] for r in range(n)]) for i in range(n)]
    # Descending by eigenvalue, then by the vector itself, so a matrix with two
    # identical eigenvalues still produces one stable order rather than whichever
    # the rotation happened to reach first. Determinism is the point: a risk
    # screen that reshuffles its components between two identical runs is one
    # nobody can quote.
    pairs.sort(key=lambda pair: (-pair[0], pair[1]))

    values = tuple(finite(value) or 0.0 for value, _ in pairs)
    vectors = tuple(tuple(_oriented(vector)) for _, vector in pairs)
    return Eigen(values=values, vectors=vectors, sweeps=sweeps, converged=converged)


def _oriented(vector: list[float]) -> list[float]:
    """Flip a vector so its largest-magnitude entry is positive.

    A **display convention only**. `v` and `-v` are the same principal component,
    so this changes nothing about the mathematics; it exists so two runs of the
    same analysis print the same loadings instead of arbitrarily opposite ones.
    Nothing may read meaning into the resulting signs, and no test may assert one
    without also accepting its negation.
    """
    if not vector:
        return vector
    pivot = max(range(len(vector)), key=lambda i: (abs(vector[i]), -i))
    if vector[pivot] < 0.0:
        return [-x for x in vector]
    return vector


@dataclass(frozen=True, slots=True)
class Concentration:
    """How much of a book's modeled variance lives in how few directions.

    The question this answers is the one a holdings count cannot: *is this
    portfolio diversified by ticker but still dominated by one statistical risk
    direction?* Twenty positions that all move together have twenty names and one
    direction, and only the spectrum shows it.
    """

    #: Descending, in the units of the matrix decomposed.
    eigenvalues: tuple[float, ...] = ()
    #: Each eigenvalue over their total. Sums to 1 by construction.
    explained: tuple[float, ...] = ()
    #: Running total of `explained`.
    cumulative: tuple[float, ...] = ()
    #: The share in the largest direction — the headline number.
    first: float | None = None
    #: The share in the largest three, or in all of them if there are fewer.
    top_three: float | None = None
    #: Components needed to reach `EFFECTIVE_THRESHOLD` of variance.
    components_for_90: int | None = None
    #: The participation ratio: `(Σλ)² / Σλ²`. Reads as "this book behaves like
    #: roughly this many independent risk directions" — 1.0 when one direction
    #: explains everything, and equal to the order when every direction is equal.
    effective_dimensions: float | None = None
    #: Loadings for the largest component, keyed by ticker. Signs are a display
    #: convention (see `_oriented`) and carry no meaning on their own.
    first_loadings: tuple[tuple[str, float], ...] = ()
    #: Which matrix was decomposed. Never inferred at read time — a concentration
    #: from a correlation matrix and one from a covariance matrix are different
    #: numbers and the difference is invisible without this.
    basis: str = "covariance"
    #: Whether those eigenvalues are in annual or periodic units. Every *ratio*
    #: here is scale-free, so this changes no derived figure — but `eigenvalues`
    #: is a raw quantity and a reader cannot tell 252× from 1× by looking.
    scale: str = "annualized"
    observations: int = 0
    available: bool = False
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "eigenvalues": list(self.eigenvalues),
            "explained": list(self.explained),
            "cumulative": list(self.cumulative),
            "first": self.first,
            "top_three": self.top_three,
            "components_for_90": self.components_for_90,
            "effective_dimensions": self.effective_dimensions,
            "first_loadings": [
                {"ticker": t, "loading": v} for t, v in self.first_loadings
            ],
            "basis": self.basis,
            "scale": self.scale,
            "observations": self.observations,
            "available": self.available,
            "note": self.note,
        }


#: The share of variance `components_for_90` counts up to.
EFFECTIVE_THRESHOLD = 0.90


def concentration(
    matrix: Sequence[Sequence[float]],
    tickers: Sequence[str],
    *,
    basis: str = "covariance",
    scale: str = "annualized",
    observations: int = 0,
) -> Concentration:
    """Decompose a symmetric matrix and describe how concentrated it is.

    `basis` is recorded, not inspected — the caller decides which matrix to pass
    and the answer is stamped with which one it was. The architecture specifies
    covariance for this, and the difference matters: a correlation matrix gives
    every security equal weight regardless of how volatile it is, which answers a
    different question than "where is this book's variance".
    """
    n = len(matrix)
    if n == 0 or len(tickers) != n:
        return Concentration(
            basis=basis,
            observations=observations,
            note="Concentration needs a square matrix with one label per row.",
        )

    spectrum = symmetric_eigen(matrix)
    if spectrum is None:
        return Concentration(
            basis=basis,
            observations=observations,
            note=(
                "This matrix holds a value that is not a finite number, so it has "
                "no spectrum to describe."
            ),
        )
    if not spectrum.converged:
        return Concentration(
            basis=basis,
            observations=observations,
            note=(
                "The decomposition did not settle within its iteration limit, so "
                "no concentration is reported rather than an unconverged one."
            ),
        )

    values = list(spectrum.values)

    # Eigenvalues of a covariance matrix are non-negative in exact arithmetic. In
    # floating point the smallest ones land just below zero when two holdings are
    # nearly identical, which is information about the book rather than an error —
    # `matrix.validity` reports it. Here they are clamped only for the share
    # arithmetic, because a negative share of variance is not a thing a reader can
    # act on, and the clamping is bounded by the tolerance validity already applied.
    clamped = [max(0.0, v) for v in values]
    total = math.fsum(clamped)
    if total <= 0.0:
        return Concentration(
            eigenvalues=tuple(values),
            basis=basis,
            observations=observations,
            note=(
                "Every direction in this matrix has zero variance, so there is no "
                "concentration to describe. Nothing here moved."
            ),
        )

    explained = [v / total for v in clamped]
    cumulative: list[float] = []
    running = 0.0
    for share in explained:
        running += share
        cumulative.append(min(1.0, running))

    reached = next(
        (i + 1 for i, c in enumerate(cumulative) if c >= EFFECTIVE_THRESHOLD), None
    )

    # Participation ratio. Equals 1 when one eigenvalue carries everything and n
    # when all n are equal, which is the reading a person wants: "this book has
    # twelve names and behaves like three bets."
    sum_squares = math.fsum(v * v for v in clamped)
    dimensions = (total * total) / sum_squares if sum_squares > 0.0 else None

    loadings = tuple(
        (tickers[i], finite(spectrum.vectors[0][i]) or 0.0) for i in range(n)
    )
    loadings = tuple(sorted(loadings, key=lambda pair: (-abs(pair[1]), pair[0])))

    return Concentration(
        eigenvalues=tuple(finite(v) or 0.0 for v in values),
        explained=tuple(finite(v) or 0.0 for v in explained),
        cumulative=tuple(finite(v) or 0.0 for v in cumulative),
        first=finite(explained[0]),
        top_three=finite(math.fsum(explained[:3])),
        components_for_90=reached,
        effective_dimensions=finite(dimensions),
        first_loadings=loadings,
        basis=basis,
        observations=observations,
        available=True,
        note=(
            "Eigenvalues of the "
            f"{basis} matrix, largest first. The share in the largest direction is "
            "how much of this book's modeled variance moves as one thing. "
            "Component signs are a display convention: a direction and its "
            "opposite are the same component, so only the relative signs within "
            "one component mean anything."
        ),
    )
