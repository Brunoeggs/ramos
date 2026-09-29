"""The one expected-return estimator, and the sample it is entitled to read.

Until RC16 Part 2 this system estimated no returns at all. Maximum Sharpe
required a vector somebody typed, and the absence of one was a refusal rather
than a trailing average quietly promoted to a forecast. That was the right
default while nothing needed mu, and it stops being tenable the moment the
Strategies workstation offers three objectives that are functions of it.

So mu is estimated here, once, deliberately, and it is the *only* place in this
application that produces one.

**The sample is the covariance's own sample.** `estimate` takes a `RiskState`
and reads `RiskState.columns` -- the aligned per-asset returns Phase 2 built and
Phase 4 computed the covariance from. It does not load anything, choose a window
or resolve a date. That is the point: a mean estimated over one window against a
covariance estimated over another produces a frontier describing a portfolio
that never existed, and every figure on it looks exactly as settled as a right
one.

**Arithmetic, not geometric.** The Markowitz objective is linear in mu:
`E[w'r] = w'E[r]`, and that identity holds for the arithmetic mean and fails for
the geometric one. A compounded annual growth rate is the right summary of what
a book *did* and the wrong input to a quadratic program -- substituting it makes
the optimiser solve a problem nobody posed. CAGR belongs in the performance
table, and this codebase already has one.

**Annualized exactly once, by the factor the covariance used.** The periodic
mean is multiplied by `RiskConventions.trading_days_per_year`, read off the state
rather than written down here, so mu and Sigma are annualized by the same number
even if a deployment overrides it.

**A missing estimate is a refusal.** No asset receives a zero because its column
could not be read, and no asset is dropped from mu while remaining in Sigma --
the vector is ordered by `state.tickers` and is either complete or absent. A
short vector silently zipped against a covariance matrix is a portfolio nobody
asked for, reported as one somebody did.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from types import MappingProxyType
from typing import Any

from ramos.analytics.engine import Diagnostic
from ramos.optimize.context import SEVERITY_FATAL
from ramos.optimize.types import ExpectedReturns, ReturnSource
from ramos.risk.types import RiskState

#: The name this estimator answers to, stamped on every vector it produces.
ESTIMATOR = "historical_arithmetic_mean"

#: What a supplied or derived value means. Multiplying a periodic mean by the
#: periods in a year is arithmetic annualization; it is not a growth rate and
#: does not compound.
FREQUENCY = "annual"

#: Below this many observations a mean is not an estimate so much as a rumour.
#: Matched to `analytics.metrics.MIN_DAYS_FOR_RATIO` rather than invented, since
#: that is the floor this codebase already applies to a ratio built on a mean.
MIN_OBSERVATIONS = 60


@dataclass(frozen=True, slots=True)
class HistoricalMean:
    """An expected-return vector and everything needed to argue with it.

    `expected` is `None` when no legitimate estimate could be formed for every
    asset. It is never partially populated: an objective that needs mu gets all
    of it or none.
    """

    expected: ExpectedReturns | None = None
    #: Per-asset periodic means, in `tickers` order. Kept because the annual
    #: figure is the periodic one times a factor, and a reader checking the
    #: annualization should not have to divide.
    periodic: Mapping[str, float] = field(default_factory=dict)
    annual: Mapping[str, float] = field(default_factory=dict)
    tickers: tuple[str, ...] = ()
    periods_per_year: int = 0
    observations: int = 0
    window_start: date | None = None
    window_end: date | None = None
    refusals: tuple[Diagnostic, ...] = ()

    def __post_init__(self) -> None:
        for name in ("periodic", "annual"):
            value = getattr(self, name)
            if not isinstance(value, MappingProxyType):
                object.__setattr__(
                    self, name, MappingProxyType({k: float(v) for k, v in value.items()})
                )

    @property
    def available(self) -> bool:
        return self.expected is not None

    def vector(self) -> list[float] | None:
        """The annual means in `tickers` order, or `None` if incomplete."""
        if self.expected is None:
            return None
        return self.expected.vector(self.tickers)

    def as_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "estimator": ESTIMATOR,
            "frequency": FREQUENCY,
            "annualized": True,
            "periods_per_year": self.periods_per_year,
            "observations": self.observations,
            "window_start": self.window_start.isoformat() if self.window_start else None,
            "window_end": self.window_end.isoformat() if self.window_end else None,
            "tickers": list(self.tickers),
            "annual": dict(self.annual),
            "refusals": [d.as_dict() for d in self.refusals],
        }


def _refuse(code: str, message: str, tickers: Sequence[str] = ()) -> Diagnostic:
    return Diagnostic(
        code=code, severity=SEVERITY_FATAL, message=message, tickers=tuple(tickers)
    )


def note_for(periods_per_year: int, observations: int) -> str:
    """The sentence that travels with the vector, wherever it is shown."""
    return (
        f"Annualized arithmetic mean of {observations} daily observations, "
        f"multiplied by {periods_per_year}. This is what these holdings "
        "returned over the analysis window, not a forecast: the optimiser is "
        "being told the past will repeat, and it will not."
    )


def estimate(state: RiskState) -> HistoricalMean:
    """The expected-return vector for one risk state, or a stated refusal.

    Reads nothing but the state. Every asset in `state.tickers` gets an entry or
    the whole vector is withheld, so the ordering the covariance is indexed by
    and the ordering mu is indexed by cannot come apart.
    """
    tickers = tuple(state.tickers)
    window_start = state.days[0] if state.days else None
    window_end = state.days[-1] if state.days else None
    periods = int(state.conventions.trading_days_per_year)
    observations = len(state.days)

    blank = HistoricalMean(
        tickers=tickers,
        periods_per_year=periods,
        observations=observations,
        window_start=window_start,
        window_end=window_end,
    )

    if not tickers or not state.days:
        return _with(
            blank,
            _refuse(
                "expected_returns_no_sample",
                "There is no aligned return history to estimate an expected "
                "return from.",
            ),
        )

    if periods <= 0:
        return _with(
            blank,
            _refuse(
                "expected_returns_no_annualization",
                "The analysis records no periods-per-year, so a periodic mean "
                "cannot be annualized.",
            ),
        )

    if observations < MIN_OBSERVATIONS:
        return _with(
            blank,
            _refuse(
                "expected_returns_thin_sample",
                f"{observations} observations is too short a sample to estimate "
                f"an expected return from; {MIN_OBSERVATIONS} is the floor this "
                "system applies to any figure built on a mean.",
            ),
        )

    periodic: dict[str, float] = {}
    annual: dict[str, float] = {}
    unusable: list[str] = []

    for ticker in tickers:
        column = state.columns.get(ticker, ())
        # Length is guaranteed by `RiskState`, and checked anyway: a short
        # column here would silently estimate one asset over a different sample
        # from the covariance that sits beside it.
        if len(column) != observations:
            unusable.append(ticker)
            continue
        if any(not math.isfinite(r) for r in column):
            unusable.append(ticker)
            continue
        mean = math.fsum(column) / observations
        if not math.isfinite(mean):
            unusable.append(ticker)
            continue
        periodic[ticker] = mean
        annual[ticker] = mean * periods

    if unusable:
        return _with(
            blank,
            _refuse(
                "expected_returns_incomplete",
                "No expected return could be estimated for "
                + ", ".join(unusable[:6])
                + ("…" if len(unusable) > 6 else "")
                + ". A missing estimate is not a zero one, and filling it in "
                "would assert that holding returns nothing while leaving it in "
                "the covariance.",
                unusable,
            ),
        )

    return HistoricalMean(
        expected=ExpectedReturns(
            values=dict(annual),
            source=ReturnSource.HISTORICAL_ARITHMETIC_MEAN,
            note=note_for(periods, observations),
        ),
        periodic=periodic,
        annual=annual,
        tickers=tickers,
        periods_per_year=periods,
        observations=observations,
        window_start=window_start,
        window_end=window_end,
    )


def _with(base: HistoricalMean, refusal: Diagnostic) -> HistoricalMean:
    return HistoricalMean(
        expected=None,
        periodic=base.periodic,
        annual=base.annual,
        tickers=base.tickers,
        periods_per_year=base.periods_per_year,
        observations=base.observations,
        window_start=base.window_start,
        window_end=base.window_end,
        refusals=(refusal,),
    )


def portfolio_expected_return(
    weights: Sequence[float], vector: Sequence[float] | None
) -> float | None:
    """`w'mu`. The ex-ante expected return of one weight vector.

    One definition, used by the optimiser's own reporting and by the performance
    table, so the two cannot disagree about what the row means.
    """
    if vector is None or len(weights) != len(vector):
        return None
    total = math.fsum(w * m for w, m in zip(weights, vector))
    return total if math.isfinite(total) else None
