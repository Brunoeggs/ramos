"""One analysis, frozen once, that every optimizer and every Strategies figure reads.

The Strategies workstation is about to grow fifteen optimization objectives and
several dozen tables and charts. The failure that shape of feature invites is not
a wrong formula -- it is *two* right formulas over two quietly different samples:
a frontier built on one covariance beside a Sharpe table built on another, a
growth chart starting a week after the drawdown table, a benchmark-relative beta
measured over a calendar the tracking error never saw. Each figure is defensible
on its own and the screen as a whole says nothing true.

So this module adds no engine. `OptimizationAnalysisContext` is a *reference* to
work the existing phases already did, assembled once per run:

    Phase 2  `analytics.analyze`        the canonical return series
    Phase 4  `pipeline.risk.build_state` the canonical RiskState and covariance
    Phase 3  the benchmark, through that same Phase 2 engine
             `rates.riskfree.RiskFreeCurve` the stored curve

and the rule it exists to enforce is that **every series on it shares one
calendar** -- `RiskState.days`. The asset columns, the provided portfolio's own
returns, the benchmark's returns and the risk-free series are all indexed by it,
so a later metric cannot pick a different window without constructing a different
context and saying so.

Four things this deliberately does not do.

It does not copy. `state` and `series` are the very objects the phases built;
holding a reshaped copy is how a context and its source drift apart.

It does not estimate expected returns. Nothing in this system forecasts a return
and this module does not become the first thing that does -- `ExpectedReturnInputs`
records what a caller supplied and the convention it is read under, and reports
its own absence otherwise.

It does not annualize. `RiskState.covariance` is periodic, `RiskMatrix.annualize()`
is idempotent, and `optimize.engine` calls it exactly once. A context that handed
out a pre-annualized matrix would make it possible to call it twice.

And it does not substitute. A missing benchmark, a missing risk-free curve and a
missing inflation series are each an explicit `FamilyStatus` with a sentence --
never an aligned series of zeros, which arrives looking exactly like a benchmark
that went nowhere.
"""

from __future__ import annotations

import calendar as _calendar
import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from types import MappingProxyType
from typing import Any

from ramos.analytics.engine import AnalyticsResult, Diagnostic
from ramos.analytics.metrics import PeriodReturn, calendar_months_of
from ramos.analytics.series import wealth_index
from ramos.analytics.types import PortfolioSeries
from ramos.optimize.types import ExpectedReturns, ReturnSource
from ramos.risk.types import FamilyStatus, MatrixStatus, RiskMatrix, RiskState

#: Bumped when the *shape* of a context changes in a way that would make two
#: runs incomparable. Part of `context_hash`.
CONTEXT_VERSION = "1.0.0"

#: The three words the rest of this codebase already uses for severity, so a
#: screen can style a context diagnostic with the classes that exist.
#: `FATAL` means the analysis cannot legitimately proceed; `WARNING` means it can
#: but something is narrower than asked for; `INFO` is provenance.
SEVERITY_FATAL = "critical"
SEVERITY_WARNING = "warning"
SEVERITY_INFO = "info"

FREQUENCY_DAILY = "daily"
FREQUENCY_MONTHLY = "monthly"

#: Context warnings that describe a *reading* rather than a solve, and which a
#: proposal therefore does not echo. An optimizer consumes neither a benchmark
#: nor an inflation series, and repeating those on every proposal is how a
#: reader learns to skip warnings.
#:
#: **Stated as an exclusion rather than an inclusion, deliberately.** Everything
#: not named here is carried onto a proposal, so a diagnostic added in a later
#: part reaches the object a screen renders unless somebody decides otherwise --
#: which fails towards saying too much rather than towards silence. The
#: risk-free entries are here because an objective that actually consumes the
#: rate either refuses outright or is warned by name; one that does not consume
#: it has nothing to be told.
READING_ONLY_DIAGNOSTICS = frozenset(
    {
        "benchmark_unavailable",
        "inflation_unavailable",
        "risk_free_unavailable",
        "risk_free_extrapolated",
    }
)

#: What `RiskState.covariance` is scaled to. Stated here as well as in
#: `RiskConventions` because the whole point of the field is that a consumer
#: must not have to guess.
COVARIANCE_SCALE = "periodic"

#: A reporting normalization for growth charts and trailing-return tables. It is
#: not a portfolio value and is never persisted as one.
PRESENTATION_BALANCE = 10_000.0

#: How many calendar days from a month's edge a window may start or end and the
#: month still count as fully covered. Four, not three: when 1 January falls on a
#: Friday holiday the first session is the 4th, and a January reported as partial
#: every few years is a worse error than the one this guards against.
MONTH_EDGE_DAYS = 4

#: Supplied expected returns are read as **annual** figures, because that is what
#: `optimize.engine` already does with them -- it compares them against an
#: annualized covariance and an annual risk-free rate. Recorded rather than
#: assumed, so nothing downstream annualizes them a second time.
EXPECTED_RETURN_FREQUENCY = "annual"
EXPECTED_RETURN_ESTIMATOR = "none_supplied_by_caller"

INFLATION_NOTE = (
    "Ramos holds no inflation series. There is no consumer-price index, no "
    "deflator and no macro feed anywhere in this system -- the only figure of "
    "that name is the rate a person types into a goal projection, which is an "
    "assumption about their own plan rather than a measurement. An "
    "inflation-adjusted reading would therefore be a number this application "
    "invented, so it is refused rather than approximated."
)


# ============================================================ identity


@dataclass(frozen=True, slots=True)
class SourceIdentity:
    """Exactly what was analyzed. Resolved once, then frozen for the run.

    A result that cannot name its own version is a result nobody can reproduce
    after the next save, and "latest" resolved twice inside one request is how a
    proposal comes to describe a portfolio the comparison beside it did not.
    """

    portfolio_id: str
    portfolio_name: str
    version_id: str | None = None
    version_no: int | None = None

    #: The cutoff the caller asked for. `None` means "everything stored", which
    #: is a different statement from a cutoff that happens to be today: one is
    #: reproducible next week and the other is not.
    as_of: date | None = None
    requested_lookback: int | None = None

    #: What the window turned out to be, after alignment and any lookback.
    window_start: date | None = None
    window_end: date | None = None
    observations: int = 0
    #: The holding whose own history starts latest, and therefore fixes the start.
    constraining: tuple[str, ...] = ()

    frequency: str = FREQUENCY_DAILY
    return_basis: str = "total_return"
    rebalance_policy: str = ""
    construction_mode: str = ""
    benchmark_key: str | None = None
    risk_free_tenor: str = ""

    #: The stamps the phases already produce. Reused rather than re-derived, so a
    #: context is tied to the exact Phase 2 and Phase 4 results behind it.
    analytics_config_hash: str = ""
    risk_config_hash: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "portfolio_id": self.portfolio_id,
            "portfolio_name": self.portfolio_name,
            "version_id": self.version_id,
            "version_no": self.version_no,
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "requested_lookback": self.requested_lookback,
            "window_start": self.window_start.isoformat() if self.window_start else None,
            "window_end": self.window_end.isoformat() if self.window_end else None,
            "observations": self.observations,
            "constraining": list(self.constraining),
            "frequency": self.frequency,
            "return_basis": self.return_basis,
            "rebalance_policy": self.rebalance_policy,
            "construction_mode": self.construction_mode,
            "benchmark_key": self.benchmark_key,
            "risk_free_tenor": self.risk_free_tenor,
            "analytics_config_hash": self.analytics_config_hash,
            "risk_config_hash": self.risk_config_hash,
        }


# ============================================================ the assets


@dataclass(frozen=True, slots=True)
class OptimizationAsset:
    """One thing the optimizer may hold, and what is known about it.

    **An ETF is one asset.** Its constituents are not expanded into the universe:
    a model holding SPY is a model holding SPY, and look-through is a separate
    reading of the same book rather than a different book. The universe here is
    exactly `RiskState.tickers`, which is exactly the portfolio's own holdings.
    """

    ticker: str
    #: The database identity. Carried because a ticker is a label -- it can be
    #: reused, and two vocabularies in this system already disagree about how to
    #: spell a dual-class share.
    security_id: str | None = None
    name: str | None = None
    asset_type: str | None = None

    #: The weight as the source version holds it: a signed NAV fraction, not
    #: renormalized, not floored at zero, not scaled to sum to one.
    provided_weight: float = 0.0

    #: Whether this asset can enter an optimization. False when its column is
    #: absent from the aligned window.
    eligible: bool = True
    availability: FamilyStatus = FamilyStatus.AVAILABLE
    first_return_on: date | None = None
    last_return_on: date | None = None
    observations: int = 0
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ticker": self.ticker,
            "security_id": self.security_id,
            "name": self.name,
            "asset_type": self.asset_type,
            "provided_weight": self.provided_weight,
            "eligible": self.eligible,
            "availability": self.availability.value,
            "first_return_on": (
                self.first_return_on.isoformat() if self.first_return_on else None
            ),
            "last_return_on": (
                self.last_return_on.isoformat() if self.last_return_on else None
            ),
            "observations": self.observations,
            "note": self.note,
        }


# ============================================================ monthly


@dataclass(frozen=True, slots=True)
class MonthlyReturns:
    """Calendar-month returns for every column, on one shared month index.

    Every column is bucketed by `analytics.metrics.calendar_months_of` over the
    same day vector, so the months line up by construction rather than by a
    caller remembering to align them.
    """

    labels: tuple[str, ...] = ()
    starts: tuple[date, ...] = ()
    ends: tuple[date, ...] = ()
    observations: tuple[int, ...] = ()
    #: Whether the window covers the whole calendar month. Only the first and
    #: last bucket can be partial -- the daily calendar is contiguous between
    #: them -- and a partial month in a monthly table is a real number that reads
    #: as a full one unless it is marked.
    complete: tuple[bool, ...] = ()
    columns: Mapping[str, tuple[float, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.columns, MappingProxyType):
            object.__setattr__(
                self,
                "columns",
                MappingProxyType({k: tuple(v) for k, v in self.columns.items()}),
            )

    def __len__(self) -> int:
        return len(self.labels)

    def column(self, key: str) -> tuple[float, ...]:
        return self.columns.get(key, ())


def _complete_months(periods: Sequence[PeriodReturn]) -> tuple[bool, ...]:
    """Which buckets the window covers end to end.

    Interior buckets are complete because the daily calendar between the first
    and last is contiguous. The two edges are judged against the month's own
    edges with `MONTH_EDGE_DAYS` of slack, since a month's first session is
    rarely the first of the month and its last is rarely the last.
    """
    if not periods:
        return ()
    out: list[bool] = []
    for i, period in enumerate(periods):
        complete = True
        if i == 0:
            complete = period.start.day <= MONTH_EDGE_DAYS
        if i == len(periods) - 1:
            last_day = _calendar.monthrange(period.end.year, period.end.month)[1]
            month_end = date(period.end.year, period.end.month, last_day)
            complete = complete and period.end >= month_end - timedelta(
                days=MONTH_EDGE_DAYS
            )
        out.append(complete)
    return tuple(out)


def monthly_matrix(
    days: Sequence[date], columns: Mapping[str, Sequence[float]]
) -> MonthlyReturns:
    """Aggregate an aligned daily matrix to calendar months.

    Refuses rather than truncates when a column is not the length of `days`: a
    short column silently zipped against the day vector would attribute one
    security's February to another's March, and every monthly figure after it
    would be wrong in a way no total could reveal.
    """
    if not days or not columns:
        return MonthlyReturns()

    index: list[PeriodReturn] | None = None
    out: dict[str, tuple[float, ...]] = {}
    for key in sorted(columns):
        values = tuple(columns[key])
        if len(values) != len(days):
            raise ValueError(
                f"column {key!r} has {len(values)} observations for "
                f"{len(days)} days; a monthly aggregation cannot align them"
            )
        periods = calendar_months_of(days, values)
        if index is None:
            index = periods
        out[key] = tuple(p.ret for p in periods)

    assert index is not None
    return MonthlyReturns(
        labels=tuple(p.label for p in index),
        starts=tuple(p.start for p in index),
        ends=tuple(p.end for p in index),
        observations=tuple(p.observations for p in index),
        complete=_complete_months(index),
        columns=out,
    )


# ============================================================ capabilities


@dataclass(frozen=True, slots=True)
class BenchmarkContext:
    """The reference every relative metric in Parts 2-9 will measure against.

    One benchmark, aligned once. Beta, tracking error, information ratio, capture
    and a tracking-error objective are not each entitled to their own window: if
    they disagree about the calendar they disagree about what "relative" means.
    """

    key: str | None = None
    name: str = ""
    availability: FamilyStatus = FamilyStatus.UNAVAILABLE
    #: Daily returns on the context's own calendar, or empty.
    returns: tuple[float, ...] = ()
    note: str = ""

    @property
    def available(self) -> bool:
        return self.availability is FamilyStatus.AVAILABLE and bool(self.returns)

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "availability": self.availability.value,
            "observations": len(self.returns),
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class RiskFreeContext:
    """The stored curve, read on the context's own calendar.

    No lookahead is possible through this object by construction: the curve is a
    step function and every value on it is read at a day in the analysis window,
    so the observation in force is always one at or before that day.

    A missing curve is `UNAVAILABLE` with a sentence. It is never zero -- a
    zero risk-free rate overstates every Sharpe, Sortino and Treynor figure by
    roughly the true rate, and arrives looking like a measurement.
    """

    tenor: str = ""
    availability: FamilyStatus = FamilyStatus.UNAVAILABLE
    #: Per-day rates on the context calendar, de-annualized the way Phase 2 does.
    daily: tuple[float, ...] = ()
    #: The mean annual rate over the window: what the optimizer's Sharpe uses.
    mean_annual_rate: float | None = None
    #: False when the window starts before the first stored observation, so the
    #: earliest rates are an extrapolation of the first one rather than readings.
    covers_window: bool = False
    first_observation: date | None = None
    last_observation: date | None = None
    note: str = ""

    @property
    def available(self) -> bool:
        return self.availability is FamilyStatus.AVAILABLE

    def as_dict(self) -> dict[str, Any]:
        return {
            "tenor": self.tenor,
            "availability": self.availability.value,
            "mean_annual_rate": self.mean_annual_rate,
            "covers_window": self.covers_window,
            "first_observation": (
                self.first_observation.isoformat() if self.first_observation else None
            ),
            "last_observation": (
                self.last_observation.isoformat() if self.last_observation else None
            ),
            "observations": len(self.daily),
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class InflationContext:
    """A capability this system does not have, said out loud.

    The Portfolio Growth chart will offer Normal, Logarithmic and Inflation
    Adjusted. The third must be refusable, and it must be refusable for a reason
    a screen can render -- because the alternative, an inflation adjustment of
    zero, is not a missing feature but a false claim that prices did not move.
    """

    availability: FamilyStatus = FamilyStatus.UNAVAILABLE
    series: tuple[float, ...] = ()
    source: str = ""
    note: str = INFLATION_NOTE

    @property
    def available(self) -> bool:
        return self.availability is FamilyStatus.AVAILABLE and bool(self.series)

    def as_dict(self) -> dict[str, Any]:
        return {
            "availability": self.availability.value,
            "available": self.available,
            "source": self.source,
            "observations": len(self.series),
            "note": self.note,
        }


@dataclass(frozen=True, slots=True)
class ExpectedReturnInputs:
    """What the caller supplied, and the convention it is read under.

    There is no estimator here and Part 1 does not add one. Ramos forecasts no
    returns: maximum Sharpe requires a vector somebody typed, and the absence of
    one is a refusal rather than a trailing average quietly promoted to a
    forecast. The fields exist so that a future estimator -- if one is ever
    argued for -- has to state its frequency and its window rather than inheriting
    an unstated one.
    """

    supplied: ExpectedReturns | None = None
    #: `annual`. What a supplied or estimated value means.
    frequency: str = EXPECTED_RETURN_FREQUENCY
    #: True, and load-bearing: `optimize.engine` compares these against an
    #: annualized covariance, so multiplying by 252 or 12 downstream would be a
    #: second annualization.
    annualized: bool = True
    estimator: str = EXPECTED_RETURN_ESTIMATOR
    window_start: date | None = None
    window_end: date | None = None
    #: RC16 Part 2. The factor a periodic mean was multiplied by, the sample it
    #: was taken over, and the order it is indexed in. Recorded so a reader can
    #: reconstruct the vector rather than take it on trust, and so a second
    #: annualization downstream is a visible contradiction rather than a
    #: plausible number.
    periods_per_year: int = 0
    observations: int = 0
    tickers: tuple[str, ...] = ()
    #: Why there is no vector, when there is none. An objective that needs mu
    #: quotes this rather than saying "unavailable".
    refusals: tuple[Diagnostic, ...] = ()

    @property
    def available(self) -> bool:
        return self.supplied is not None

    @property
    def source(self) -> ReturnSource | None:
        return self.supplied.source if self.supplied is not None else None

    @property
    def derived(self) -> bool:
        """Whether this system estimated it rather than somebody supplying it."""
        return self.source is ReturnSource.HISTORICAL_ARITHMETIC_MEAN

    def vector(self) -> list[float] | None:
        """The annual means in `tickers` order, or `None` if there is no vector."""
        if self.supplied is None:
            return None
        return self.supplied.vector(self.tickers)

    def as_dict(self) -> dict[str, Any]:
        return {
            "available": self.available,
            "source": self.source.value if self.source is not None else None,
            "frequency": self.frequency,
            "annualized": self.annualized,
            "estimator": self.estimator,
            "derived": self.derived,
            "periods_per_year": self.periods_per_year,
            "observations": self.observations,
            "refusals": [r.as_dict() for r in self.refusals],
            "window_start": self.window_start.isoformat() if self.window_start else None,
            "window_end": self.window_end.isoformat() if self.window_end else None,
            "values": dict(self.supplied.values) if self.supplied is not None else {},
        }


# ============================================================ the context


@dataclass(frozen=True, slots=True)
class OptimizationAnalysisContext:
    """One portfolio version, one window, one calendar. Built once per run.

    Everything on it is indexed by `state.days`. That is the guarantee: a figure
    built from this context and another figure built from this context describe
    the same sample, so they can be put side by side without a caveat.
    """

    identity: SourceIdentity
    assets: tuple[OptimizationAsset, ...]
    #: `1 - sum(provided weights)`. Signed, and negative for a levered book --
    #: never floored, because that negative number is the borrowing.
    cash_weight: float = 0.0

    #: The canonical objects, referenced. Not reshaped, not copied.
    state: RiskState | None = None
    series: PortfolioSeries | None = None
    analysis: AnalyticsResult | None = None

    #: The provided portfolio's own daily returns, restricted to `state.days`.
    #: Sliced here once so no consumer slices differently.
    portfolio_returns: tuple[float, ...] = ()

    benchmark: BenchmarkContext = field(default_factory=BenchmarkContext)
    risk_free: RiskFreeContext = field(default_factory=RiskFreeContext)
    inflation: InflationContext = field(default_factory=InflationContext)
    expected_returns: ExpectedReturnInputs = field(default_factory=ExpectedReturnInputs)

    diagnostics: tuple[Diagnostic, ...] = ()
    compute_ms: int = 0

    def __post_init__(self) -> None:
        # The cutoff is checked here rather than trusted from the loader, because
        # a context is the thing later parts will point at when they claim a run
        # was reproducible. Days are ordered, so the last one settles it.
        cutoff = self.identity.as_of
        if cutoff is not None and self.days and self.days[-1] > cutoff:
            raise ValueError(
                f"the analysis window ends {self.days[-1].isoformat()}, after the "
                f"cutoff {cutoff.isoformat()}"
            )
        for series, what in (
            (self.portfolio_returns, "portfolio returns"),
            (self.benchmark.returns, "benchmark returns"),
            (self.risk_free.daily, "risk-free rates"),
        ):
            if series and len(series) != len(self.days):
                raise ValueError(
                    f"{what} carry {len(series)} observations for "
                    f"{len(self.days)} days; they are not on one calendar"
                )

    # ---------------------------------------------------------- the calendar

    @property
    def days(self) -> tuple[date, ...]:
        return self.state.days if self.state is not None else ()

    @property
    def tickers(self) -> tuple[str, ...]:
        return self.state.tickers if self.state is not None else ()

    @property
    def asset_returns(self) -> Mapping[str, tuple[float, ...]]:
        """The aligned daily matrix: one column per holding, on `days`."""
        return self.state.columns if self.state is not None else MappingProxyType({})

    @property
    def provided_weights(self) -> tuple[float, ...]:
        """Signed NAV fractions in `tickers` order, exactly as the version holds."""
        return self.state.weights if self.state is not None else ()

    # ---------------------------------------------------------- the verdict

    @property
    def refusals(self) -> tuple[Diagnostic, ...]:
        return tuple(d for d in self.diagnostics if d.severity == SEVERITY_FATAL)

    @property
    def warnings(self) -> tuple[Diagnostic, ...]:
        return tuple(d for d in self.diagnostics if d.severity == SEVERITY_WARNING)

    @property
    def usable(self) -> bool:
        """Whether there is a history here worth measuring anything over.

        Deliberately weaker than "every optimizer will run". A book whose
        covariance is unstable still has a legitimate growth chart and a
        legitimate set of trailing returns; refusing the whole context for it
        would blank eleven honest sections to protect one.
        """
        return not self.refusals and bool(self.days)

    @property
    def covariance_usable(self) -> bool:
        """Whether a mean-variance family may run. Measured, never repaired."""
        if self.state is None or self.state.covariance is None:
            return False
        return self.state.validity.status is MatrixStatus.OK

    # ---------------------------------------------------------- the matrices

    @property
    def covariance(self) -> RiskMatrix | None:
        """The canonical matrix, **periodic**. See `COVARIANCE_SCALE`."""
        return self.state.covariance if self.state is not None else None

    def annualized_covariance(self) -> RiskMatrix | None:
        """The same matrix on an annual scale.

        `annualize()` is idempotent, so calling this and letting
        `optimize.engine` annualize again is safe -- but nothing should need to:
        the engine takes the `RiskState`, not this.
        """
        matrix = self.covariance
        return matrix.annualize() if matrix is not None else None

    @property
    def correlation(self) -> RiskMatrix | None:
        return self.state.correlation if self.state is not None else None

    # ---------------------------------------------------------- aggregations

    def monthly_assets(self) -> MonthlyReturns:
        return monthly_matrix(self.days, dict(self.asset_returns))

    def monthly_portfolio(self) -> MonthlyReturns:
        if not self.portfolio_returns:
            return MonthlyReturns()
        return monthly_matrix(self.days, {"portfolio": self.portfolio_returns})

    def monthly_benchmark(self) -> MonthlyReturns:
        if not self.benchmark.available:
            return MonthlyReturns()
        return monthly_matrix(self.days, {"benchmark": self.benchmark.returns})

    def wealth(
        self, returns: Sequence[float] | None = None, *, start: float = PRESENTATION_BALANCE
    ) -> list[float]:
        """A growth path from a starting balance, through the canonical utility.

        `analytics.series.wealth_index` is the one value-path calculator in this
        system and this is a thin call to it rather than a second one. It yields
        one level per return -- the first is `start * (1 + r0)`, not `start` --
        which is the convention every drawdown figure here is already read off.
        A chart that wants a flat origin prepends a real prior session, exactly
        as the comparison layer does; it does not re-base, because re-basing
        makes the last point disagree with the cumulative return a table quotes.
        """
        values = self.portfolio_returns if returns is None else returns
        return wealth_index(values, start=start)

    # ---------------------------------------------------------- provenance

    def fingerprint(self) -> dict[str, Any]:
        """Everything that shaped this context, in a stable order.

        Hand-written rather than reflected, matching the convention Phases 2 and
        4 set: a new field must be added here deliberately, so adding one is a
        decision rather than something that silently moves every stored hash.
        """
        return {
            "context_version": CONTEXT_VERSION,
            "identity": self.identity.as_dict(),
            "tickers": list(self.tickers),
            "provided_weights": [round(w, 12) for w in self.provided_weights],
            "cash_weight": round(self.cash_weight, 12),
            "covariance_scale": COVARIANCE_SCALE,
            "covariance_usable": self.covariance_usable,
            "benchmark": self.benchmark.as_dict(),
            "risk_free": self.risk_free.as_dict(),
            "inflation": {"availability": self.inflation.availability.value},
            "expected_returns": self.expected_returns.as_dict(),
            "diagnostics": [d.code for d in self.diagnostics],
        }

    def context_hash(self) -> str:
        payload = json.dumps(self.fingerprint(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]

    def as_dict(self) -> dict[str, Any]:
        """A shape a screen or a JSON route can render. No series in it.

        The columns are deliberately absent: they are thousands of floats per
        holding, and a consumer that wants them wants the context itself rather
        than a serialization of it.
        """
        return {
            "context_version": CONTEXT_VERSION,
            "context_hash": self.context_hash(),
            "usable": self.usable,
            "identity": self.identity.as_dict(),
            "assets": [a.as_dict() for a in self.assets],
            "cash_weight": self.cash_weight,
            "risk": {
                "status": self.state.status.value if self.state is not None else None,
                "message": self.state.message if self.state is not None else "",
                "covariance_scale": COVARIANCE_SCALE,
                "covariance_usable": self.covariance_usable,
                "matrix_status": (
                    self.state.validity.status.value if self.state is not None else None
                ),
                "observations": self.identity.observations,
            },
            "benchmark": self.benchmark.as_dict(),
            "risk_free": self.risk_free.as_dict(),
            "inflation": self.inflation.as_dict(),
            "expected_returns": self.expected_returns.as_dict(),
            "diagnostics": [d.as_dict() for d in self.diagnostics],
            "compute_ms": self.compute_ms,
        }
