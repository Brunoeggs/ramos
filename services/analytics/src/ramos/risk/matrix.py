"""The covariance matrix, the correlation matrix derived from it, and whether
either can be trusted.

**One matrix, built once.** Everything downstream — the risk decomposition, the
concentration spectrum, the what-if engine — reads the matrix this module built
from the constituent columns the risk state fixed. Nothing recomputes it from
returns it selected itself. A covariance matrix and an MCTR built over different
samples disagree silently and both look authoritative, which is the Phase 4
version of the failure Phase 2 and Phase 3 each exist to prevent.

Periodic and annualized are different types, not different opinions
---------------------------------------------------------------------------
`Σ_ann = Σ_daily × periods_per_year`, and a formula fed the wrong one is off by a
factor of 252 with nothing to show for it. So the scaling lives on the object:
`RiskMatrix.annualized` says which this is, `annualized()` produces the other, and
every consumer reads the flag rather than assuming. The canonical matrix a risk
state carries is **periodic**; annualization happens once, at the point a figure is
reported, exactly as Phase 2 annualizes a daily volatility rather than storing one.

Validity is inspected, not repaired
---------------------------------------------------------------------------
A covariance matrix built from real returns is positive-semidefinite in exact
arithmetic. In floating point its smallest eigenvalues land slightly below zero,
and *how far* below is the difference between rounding and a real fact about the
book. Two nearly-identical holdings produce a genuinely near-singular matrix; that
is information a reader should have, not an error to smooth away. So this module
measures — smallest eigenvalue, condition number, symmetry — and reports. It does
not project to the nearest PSD matrix, and it does not shrink. Either would change
every number downstream while leaving the screen looking the same.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
from types import MappingProxyType
from typing import Any

from ramos.analytics.stats import covariance, stdev, variance
from ramos.analytics.types import finite
from ramos.risk.spectral import symmetric_eigen

#: Below this, two rows are close enough to identical that the matrix is treated
#: as singular for inversion purposes. Nothing here inverts a matrix, so this is
#: reported rather than acted on — but a reader looking at a risk decomposition
#: over a near-singular matrix should know the decomposition is unstable.
SINGULAR_CONDITION = 1e12

#: How negative an eigenvalue may be, relative to the largest, before it stops
#: being floating-point noise and starts being a statement that the matrix is not
#: a covariance matrix. Jacobi rotations on a well-formed covariance matrix leave
#: residues around 1e-16 of the spectral norm; 1e-8 is many orders looser than
#: that and still far tighter than any real indefiniteness.
NEGATIVE_EIGENVALUE_TOLERANCE = 1e-8

#: Asymmetry beyond this is a construction bug, not rounding. Cells are computed
#: once per pair and mirrored, so in practice this is exactly zero.
SYMMETRY_TOLERANCE = 1e-15

#: Fewer paired observations than this and a covariance matrix is a description of
#: noise. Deliberately *not* inherited from Phase 3's `MIN_DAYS_FOR_RELATIVE`:
#: that number gates a single regression slope, where 60 observations is a
#: defensible floor. A k×k matrix estimates k(k+1)/2 parameters from the same
#: sample, so the requirement scales with the book — see `minimum_observations`.
MIN_OBSERVATIONS = 60


def minimum_observations(order: int) -> int:
    """How many paired sessions a matrix of this order needs to mean anything.

    A covariance matrix of `k` securities estimates `k(k+1)/2` parameters. Fitting
    that many from a sample barely larger is how a matrix comes out mathematically
    valid and statistically empty — every eigenvalue an artefact of the sample
    rather than a property of the book. The rule applied here is the conventional
    one: at least twice as many observations as securities, and never fewer than
    `MIN_OBSERVATIONS` however small the book.

    This is a floor on *reporting*, not a claim that anything above it is a good
    estimate. A 30-security matrix from 60 sessions is admissible here and still
    thin, which is why the observation count is stamped on the result and shown.
    """
    return max(MIN_OBSERVATIONS, 2 * order)


class MatrixStatus(str, Enum):
    """What a matrix is fit to be used for."""

    #: Symmetric, positive-semidefinite within tolerance, well conditioned.
    OK = "ok"
    #: Usable, but two or more holdings are nearly the same thing. The
    #: decomposition still adds up; the split between those holdings does not mean
    #: much, because the sample cannot tell them apart.
    NEAR_SINGULAR = "near_singular"
    #: An eigenvalue is negative by more than rounding can explain. Something
    #: upstream is wrong — misaligned columns, or a matrix not built pairwise.
    INDEFINITE = "indefinite"
    #: The matrix could not be built at all.
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True, slots=True)
class RiskMatrix:
    """A square symmetric matrix over a fixed, ordered set of securities.

    `tickers` is the row and column order and is authoritative. Every consumer
    indexes through it rather than through a dict, because a matrix whose rows are
    in one order and whose weight vector is in another produces a confident number
    from the wrong pairing — the shape of bug that survives every unit test.
    """

    tickers: tuple[str, ...]
    cells: tuple[tuple[float, ...], ...]
    #: `covariance` or `correlation`.
    basis: str = "covariance"
    #: Whether the cells are already scaled to a year.
    annualized: bool = False
    periods_per_year: int = 252
    observations: int = 0

    @property
    def order(self) -> int:
        return len(self.tickers)

    def index(self, ticker: str) -> int | None:
        try:
            return self.tickers.index(ticker)
        except ValueError:
            return None

    def at(self, a: str, b: str) -> float | None:
        i, j = self.index(a), self.index(b)
        if i is None or j is None:
            return None
        return self.cells[i][j]

    def diagonal(self) -> tuple[float, ...]:
        return tuple(self.cells[i][i] for i in range(self.order))

    def volatilities(self) -> tuple[float, ...]:
        """Per-security standard deviations, in the matrix's own units.

        Only meaningful for a covariance matrix; a correlation matrix's diagonal
        is ones and this would return ones with it.
        """
        return tuple(math.sqrt(max(0.0, v)) for v in self.diagonal())

    def annualize(self, periods_per_year: int | None = None) -> RiskMatrix:
        """The same matrix scaled to a year. A no-op if it already is one.

        Variance scales linearly with time, so covariance scales by the period
        count and the volatilities that fall out scale by its square root — which
        is the same `σ√252` Phase 2 applies to a daily standard deviation, applied
        one level lower down. Correlation is scale-free and is returned unchanged.
        """
        if self.annualized:
            return self
        factor = periods_per_year or self.periods_per_year
        if self.basis == "correlation":
            return RiskMatrix(
                tickers=self.tickers,
                cells=self.cells,
                basis=self.basis,
                annualized=True,
                periods_per_year=factor,
                observations=self.observations,
            )
        scaled = tuple(tuple(v * factor for v in row) for row in self.cells)
        return RiskMatrix(
            tickers=self.tickers,
            cells=scaled,
            basis=self.basis,
            annualized=True,
            periods_per_year=factor,
            observations=self.observations,
        )

    def as_dict(self, *, cells: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {
            "tickers": list(self.tickers),
            "basis": self.basis,
            "annualized": self.annualized,
            "periods_per_year": self.periods_per_year,
            "observations": self.observations,
            "order": self.order,
        }
        if cells:
            out["cells"] = [list(row) for row in self.cells]
        return out


@dataclass(frozen=True, slots=True)
class MatrixValidity:
    """Whether a matrix is what it claims to be, measured rather than assumed."""

    status: MatrixStatus = MatrixStatus.UNAVAILABLE
    symmetric: bool = True
    max_asymmetry: float = 0.0
    #: Extreme eigenvalues, in the matrix's own units.
    smallest_eigenvalue: float | None = None
    largest_eigenvalue: float | None = None
    #: `largest / smallest` over the positive part of the spectrum. `None` when
    #: the smallest is zero — an exactly singular matrix has no condition number,
    #: and reporting infinity invites something downstream to divide by it.
    condition_number: float | None = None
    #: Directions whose variance is indistinguishable from zero: holdings the
    #: sample cannot tell apart, or a security that never moved.
    zero_variance: tuple[str, ...] = ()
    degenerate_directions: int = 0
    note: str = ""

    @property
    def usable(self) -> bool:
        """Whether risk figures may be reported from this matrix at all."""
        return self.status in (MatrixStatus.OK, MatrixStatus.NEAR_SINGULAR)

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "symmetric": self.symmetric,
            "max_asymmetry": self.max_asymmetry,
            "smallest_eigenvalue": self.smallest_eigenvalue,
            "largest_eigenvalue": self.largest_eigenvalue,
            "condition_number": self.condition_number,
            "zero_variance": list(self.zero_variance),
            "degenerate_directions": self.degenerate_directions,
            "usable": self.usable,
            "note": self.note,
        }


def covariance_matrix(
    columns: Mapping[str, Sequence[float]],
    tickers: Sequence[str],
    *,
    periods_per_year: int = 252,
) -> RiskMatrix | None:
    """Sample covariance over pre-aligned constituent columns.

    **The pairing is the caller's guarantee and this function checks what it can.**
    `stats.covariance` compares lengths only, never dates, so two columns on
    different calendars of equal length would produce a covariance between days
    that never happened. Phase 4 sources its columns from
    `PortfolioSeries.asset_returns`, whose alignment is enforced when the series is
    built, and re-checks the lengths here rather than trusting them.

    Bessel-corrected (`n-1`), matching every other second moment in this engine.
    Using the population form here and the sample form in `stats.stdev` would make
    a security's matrix diagonal disagree with its own reported volatility, by a
    factor small enough that nobody would notice and real enough to break the
    reconciliation the whole decomposition rests on.
    """
    names = tuple(tickers)
    order = len(names)
    if order == 0:
        return None

    series: list[Sequence[float]] = []
    length: int | None = None
    for ticker in names:
        column = columns.get(ticker)
        if column is None:
            return None
        if length is None:
            length = len(column)
        elif len(column) != length:
            return None
        series.append(column)

    if length is None or length < 2:
        return None

    cells = [[0.0] * order for _ in range(order)]
    for i in range(order):
        # The diagonal goes through `variance` rather than `covariance(x, x)`.
        # They are the same number, but one of them is the function whose result
        # a security's own volatility is already reported from, and routing the
        # diagonal through it is what keeps the two identical rather than merely
        # equal to fifteen places.
        own = variance(series[i])
        cells[i][i] = finite(own) or 0.0
        for j in range(i + 1, order):
            value = covariance(series[i], series[j])
            cell = finite(value) or 0.0
            cells[i][j] = cells[j][i] = cell

    return RiskMatrix(
        tickers=names,
        cells=tuple(tuple(row) for row in cells),
        basis="covariance",
        annualized=False,
        periods_per_year=periods_per_year,
        observations=length,
    )


def correlation_matrix(cov: RiskMatrix) -> RiskMatrix:
    """Correlation derived from the covariance matrix, never from the returns again.

    `ρᵢⱼ = Σᵢⱼ / (σᵢ σⱼ)`. Deriving it from the same cells is what guarantees the
    two matrices describe the same sample; recomputing it from the columns would
    give an answer that agrees today and diverges the first time one of the two
    paths changes.

    A security that never moved has no correlation with anything. Its row and
    column are zero and its diagonal is zero rather than one — because a
    correlation of one would claim it moves perfectly with itself, which is true
    of a constant only in a vacuous sense that no reader benefits from.
    """
    order = cov.order
    sigmas = [math.sqrt(max(0.0, cov.cells[i][i])) for i in range(order)]
    cells = [[0.0] * order for _ in range(order)]
    for i in range(order):
        if sigmas[i] <= 0.0:
            continue
        cells[i][i] = 1.0
        for j in range(i + 1, order):
            if sigmas[j] <= 0.0:
                continue
            value = cov.cells[i][j] / (sigmas[i] * sigmas[j])
            # Clamped only against floating-point overshoot at the ends. A pair of
            # identical columns produces 1.0000000000000002, which is not a
            # correlation and would make a downstream sqrt complex.
            value = max(-1.0, min(1.0, value))
            cells[i][j] = cells[j][i] = finite(value) or 0.0

    return RiskMatrix(
        tickers=cov.tickers,
        cells=tuple(tuple(row) for row in cells),
        basis="correlation",
        annualized=cov.annualized,
        periods_per_year=cov.periods_per_year,
        observations=cov.observations,
    )


def validity(matrix: RiskMatrix) -> MatrixValidity:
    """Measure whether this matrix is a covariance matrix, and say so plainly.

    Nothing is repaired here. If the spectrum says the matrix is indefinite by
    more than rounding, that is reported and the risk figures built on it are
    withheld — projecting to the nearest positive-semidefinite matrix would return
    a full set of confident numbers describing a matrix nobody supplied.
    """
    order = matrix.order
    if order == 0:
        return MatrixValidity(
            status=MatrixStatus.UNAVAILABLE, note="This matrix has no rows."
        )

    asymmetry = 0.0
    for i in range(order):
        for j in range(i + 1, order):
            asymmetry = max(asymmetry, abs(matrix.cells[i][j] - matrix.cells[j][i]))
    symmetric = asymmetry <= SYMMETRY_TOLERANCE

    flat = tuple(
        matrix.tickers[i] for i in range(order) if matrix.cells[i][i] <= 0.0
    )

    spectrum = symmetric_eigen(matrix.cells)
    if spectrum is None or not spectrum.converged:
        return MatrixValidity(
            status=MatrixStatus.UNAVAILABLE,
            symmetric=symmetric,
            max_asymmetry=finite(asymmetry) or 0.0,
            zero_variance=flat,
            note=(
                "This matrix has no usable spectrum, so nothing can be said about "
                "whether it is a covariance matrix."
            ),
        )

    values = list(spectrum.values)
    largest = values[0] if values else 0.0
    smallest = values[-1] if values else 0.0
    scale = max(abs(largest), 1e-300)

    positive = [v for v in values if v > NEGATIVE_EIGENVALUE_TOLERANCE * scale]
    condition = (largest / positive[-1]) if positive and positive[-1] > 0.0 else None
    degenerate = order - len(positive)

    if not symmetric:
        return MatrixValidity(
            status=MatrixStatus.INDEFINITE,
            symmetric=False,
            max_asymmetry=finite(asymmetry) or 0.0,
            smallest_eigenvalue=finite(smallest),
            largest_eigenvalue=finite(largest),
            condition_number=finite(condition),
            zero_variance=flat,
            degenerate_directions=degenerate,
            note=(
                "This matrix is not symmetric, which a covariance matrix always "
                "is. It was not built pairwise, and no risk figure is reported "
                "from it."
            ),
        )

    if smallest < -NEGATIVE_EIGENVALUE_TOLERANCE * scale:
        return MatrixValidity(
            status=MatrixStatus.INDEFINITE,
            symmetric=True,
            max_asymmetry=finite(asymmetry) or 0.0,
            smallest_eigenvalue=finite(smallest),
            largest_eigenvalue=finite(largest),
            condition_number=finite(condition),
            zero_variance=flat,
            degenerate_directions=degenerate,
            note=(
                "This matrix has a materially negative eigenvalue, so it is not a "
                "covariance matrix and a variance built from it could come out "
                "negative. Risk figures are withheld rather than reported from it."
            ),
        )

    if degenerate or (condition is not None and condition > SINGULAR_CONDITION):
        # Name the pair rather than saying "at least two holdings". A reader who
        # is told their matrix is near-singular and not told which holdings caused
        # it cannot act on the sentence.
        detail = (
            f"{', '.join(flat)} never moved over this window"
            if flat
            else _collided(matrix)
        )
        return MatrixValidity(
            status=MatrixStatus.NEAR_SINGULAR,
            symmetric=True,
            max_asymmetry=finite(asymmetry) or 0.0,
            smallest_eigenvalue=finite(smallest),
            largest_eigenvalue=finite(largest),
            condition_number=finite(condition),
            zero_variance=flat,
            degenerate_directions=degenerate,
            note=(
                f"This matrix is near-singular: {detail}. The total risk and the "
                "decomposition still add up, but how that risk is split between "
                "the holdings involved is not something this sample can settle."
            ),
        )

    return MatrixValidity(
        status=MatrixStatus.OK,
        symmetric=True,
        max_asymmetry=finite(asymmetry) or 0.0,
        smallest_eigenvalue=finite(smallest),
        largest_eigenvalue=finite(largest),
        condition_number=finite(condition),
        zero_variance=flat,
        degenerate_directions=0,
        note="",
    )


def _collided(matrix: RiskMatrix) -> str:
    """Name the most nearly-identical pair in a near-singular matrix."""
    order = matrix.order
    sigmas = [math.sqrt(max(0.0, matrix.cells[i][i])) for i in range(order)]
    worst: tuple[float, str, str] | None = None
    for i in range(order):
        if sigmas[i] <= 0.0:
            continue
        for j in range(i + 1, order):
            if sigmas[j] <= 0.0:
                continue
            rho = abs(matrix.cells[i][j] / (sigmas[i] * sigmas[j]))
            if worst is None or rho > worst[0]:
                worst = (rho, matrix.tickers[i], matrix.tickers[j])
    if worst is None:
        return "at least two holdings moved almost identically over this window"
    return (
        f"{worst[1]} and {worst[2]} moved almost identically over this window "
        f"(correlation {min(1.0, worst[0]):.4f})"
    )


def quadratic_form(weights: Sequence[float], matrix: RiskMatrix) -> float | None:
    """`wᵀΣw` — the modeled variance of a book holding these weights.

    `None` on a length mismatch rather than a truncated answer: zipping a weight
    vector to a shorter matrix would silently drop a holding's risk and return a
    number that looks entirely reasonable.

    Signed weights throughout. A short leg enters with a negative weight and the
    cross terms it produces are negative, which is exactly how a hedge reduces
    modeled variance. Taking absolute values here — to keep the output tidy, or to
    stop a contribution going negative — would report a hedged book as though the
    hedge were a second long position.
    """
    order = matrix.order
    if len(weights) != order:
        return None
    total = math.fsum(
        weights[i] * math.fsum(matrix.cells[i][j] * weights[j] for j in range(order))
        for i in range(order)
    )
    return finite(total)


def marginal(weights: Sequence[float], matrix: RiskMatrix) -> tuple[float, ...] | None:
    """`Σw` — each security's covariance with the book as a whole.

    The vector every marginal contribution is built from. Kept separate because it
    is also what the what-if engine re-evaluates on each slider movement, and
    because computing it once per state rather than once per security is the
    difference between an O(k²) update and an O(k³) one.
    """
    order = matrix.order
    if len(weights) != order:
        return None
    out: list[float] = []
    for i in range(order):
        value = math.fsum(matrix.cells[i][j] * weights[j] for j in range(order))
        out.append(finite(value) or 0.0)
    return tuple(out)


def submatrix(matrix: RiskMatrix, tickers: Sequence[str]) -> RiskMatrix | None:
    """The same matrix restricted to a subset, in the order given.

    Used where a family needs fewer securities than the state carries — never to
    build a *different* matrix. The cells are copied, not recomputed, so a subset
    can never disagree with the whole about a pair they share.
    """
    picked = [matrix.index(t) for t in tickers]
    if any(i is None for i in picked):
        return None
    idx = [i for i in picked if i is not None]
    cells = tuple(tuple(matrix.cells[i][j] for j in idx) for i in idx)
    return RiskMatrix(
        tickers=tuple(tickers),
        cells=cells,
        basis=matrix.basis,
        annualized=matrix.annualized,
        periods_per_year=matrix.periods_per_year,
        observations=matrix.observations,
    )
