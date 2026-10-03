"""Orchestration for Phase 4: one portfolio version in, one risk result out.

Follows the shape Phases 2 and 3 established. The domain packages under
`ramos/risk/` are pure and know nothing about a database; this module does the
reading, hands them one `RiskState`, and serializes what comes back. The screen and
the JSON route share the payload so they cannot disagree.

**Everything reads one state.** The state is built once — window, columns, weights,
matrix — and every family is handed that same object. A family that wanted a
different window would have to say so out loud by constructing a new state, which
is the point: there is nowhere to quietly disagree.

Query budget: the price bars, dividends, adjustment bases and risk-free curve load
once for the union of the portfolio's tickers and the benchmark's, exactly as
`pipeline/comparison.py` does. Fund holdings and volatility are one query each.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from ramos.analytics import analyze
from ramos.analytics.types import PortfolioSeries
from ramos.benchmarks.types import BenchmarkDefinition
from ramos.config import settings
from ramos.db import analytics as analytics_store
from ramos.db import benchmarks as benchmark_store
from ramos.db import portfolios as portfolio_store
from ramos.db import risk as risk_store
from ramos.pipeline.analytics import build_security_inputs
from ramos.portfolio import subset
from ramos.portfolio.view import build_view
from ramos.risk.conditional import MIN_CONDITIONAL_SAMPLE, conditional_correlation
from ramos.risk.decomposition import _metric_dict, decompose
from ramos.risk.factor import factor_split
from ramos.risk.forward import forward_risk
from ramos.risk.lookthrough import concentration_shift, expand
from ramos.risk.matrix import (
    correlation_matrix,
    covariance_matrix,
    minimum_observations,
    validity,
)
from ramos.risk.spectral import concentration
from ramos.risk.types import (
    MIN_HOLDINGS,
    RiskConventions,
    RiskState,
    RiskStatus,
)

log = logging.getLogger(__name__)

#: The default reference for the conditional-correlation buckets and the factor
#: model. Both need a market series; using the same one for both means the
#: "systematic" in one panel and the "worst decile" in another refer to the same
#: thing rather than to two unstated definitions.
DEFAULT_BENCHMARK = "sp500"

#: How many points the correlation heatmap and the sensitivity curve carry.
CURVE_POINTS = 21


class PortfolioNotFound(Exception):
    """A named portfolio does not exist. Raised rather than substituted."""


@dataclass(frozen=True, slots=True)
class RiskBundle:
    """Everything the risk screen and the risk API need, computed once."""

    state: RiskState
    portfolio_id: str
    portfolio_name: str
    version_no: int | None
    benchmark: BenchmarkDefinition | None
    benchmark_returns: tuple[float, ...] = ()
    #: Why the benchmark series is empty, when it is empty because something
    #: raised. A fault in the reference's own data and an ordinary calendar
    #: that does not cover the window both produce `()`, and this codebase
    #: treats a failure and an absence as different statuses everywhere else.
    #: The exception is still caught and still not propagated -- a missing
    #: reference is not a risk failure -- it is simply no longer anonymous.
    benchmark_error: str = ""
    #: Why `benchmark_returns` is empty when nothing raised. Empty when the
    #: series is present, and distinct from `benchmark_error`, which means
    #: something threw: a gap is a fact about the data and a fault is a fact
    #: about the code, and the two send a reader to different people.
    benchmark_gap: str = ""
    #: The Phase 2 `Metric`, status included — not a bare float.
    realized_volatility: Any = None
    #: The Phase 2 analysis this state was built from — the very call, not a
    #: second one. Exposed because `build_state` was already running it and
    #: discarding it, so a caller wanting the canonical return series had no
    #: choice but to run Phase 2 again over the same window.
    #:
    #: It is *this* analysis rather than `pipeline.analytics.analyze_version`'s:
    #: the two differ for a share-quantity book, because that one sets
    #: `wants_prices` from the construction mode and this one does not. A caller
    #: reading the series against this bundle's covariance wants the analysis the
    #: covariance was built from.
    analysis: Any = None
    compute_ms: int = 0


def _benchmark_series(
    conn: Any,
    definition: BenchmarkDefinition,
    days: Sequence[date],
    *,
    bars: dict[str, Any],
    dividends: dict[str, Any],
    bases: dict[str, Any],
) -> tuple[tuple[float, ...], str]:
    """The benchmark's own return series, restricted to the portfolio's calendar.

    Runs through `analytics.analyze` like everything else — there is no second
    return engine, which is what makes the factor model's market series the same
    kind of object as the portfolio's own returns.

    **Alignment is by date identity and has always been.** `index` is keyed on
    the day itself, so a return is paired with the session it was measured on
    and never with the position it happens to occupy. Nothing here zips two
    independently built series, compares their lengths as a proxy for their
    calendars, or truncates one to the other.

    What changed in RC16.1 is the second half of the sentence, not the first.
    This returned a bare `()` for **three different failures** and the caller
    then printed one message about all of them:

      1. the benchmark could not be ANALYSED at all — an unclassified
         adjustment basis, no stored bars, a ticker absent from the master.
         Phase 2 has its own sentence for each and every one of them was
         discarded, so a benchmark that was never measured was reported as one
         that could not be lined up;
      2. the benchmark's calendar does not reach every session in the window.
         One missing session — a vendor gap, a half-day one holding traded
         through — withheld every benchmark-relative reading for the whole
         window, with nothing saying it was one session rather than the
         benchmark having no history here at all;
      3. the window is empty, which is a fact about the portfolio.

    Those send a reader to three different places. The returns are unchanged
    and no value is substituted for a missing one; what the second element
    carries is why there are none, in words the screen can print.
    """
    draft = definition.as_draft()
    facts = portfolio_store.security_facts(conn, list(definition.tickers))
    view = build_view(draft, facts)
    inputs = build_security_inputs(
        list(definition.tickers),
        bars=bars,
        dividends=dividends,
        bases=bases,
        facts=facts,
        return_basis=settings.conventions.return_basis,
    )
    result = analyze(
        view,
        inputs,
        trading_days_per_year=settings.conventions.trading_days_per_year,
        return_basis=settings.conventions.return_basis,
    )
    if result.series is None:
        # Phase 2's own words, which name the security and the problem. The
        # fallback is only reached if the engine refused without one.
        return (), (
            result.message
            or f"{definition.name} has no analysable return series of its own."
        )

    index = {day: i for i, day in enumerate(result.series.days)}
    missing = [day for day in days if day not in index]
    if missing:
        first, last = missing[0], missing[-1]
        span = (
            f"{first.isoformat()}"
            if first == last
            else f"{first.isoformat()} to {last.isoformat()}"
        )
        return (), (
            f"{definition.name} has no stored observation for "
            f"{len(missing)} of this window's {len(days)} sessions ({span}), so "
            "it cannot be paired with this portfolio day for day. The missing "
            "sessions stay missing rather than being filled in."
        )
    return tuple(result.series.returns[index[day]] for day in days), ""


def build_state(
    conn: Any,
    portfolio_id: str,
    *,
    lookback: int | None = None,
    version_no: int | None = None,
    omit: Collection[str] = (),
    as_of: date | None = None,
) -> RiskBundle:
    """Build the canonical risk state for one portfolio version.

    The window is Phase 2's shared window by default, so the modeled volatility
    here and the realized volatility on the analytics screen describe the same
    sample and the comparison between them is honest. A `lookback` shortens it and
    is stamped; nothing else may change it.

    `omit` drops named securities from the draft, for the one purpose
    `portfolio.subset` documents: per-security beta, R-squared and standalone
    volatility for the holdings whose own data is sound, when the portfolio is
    refused because another holding's basis is quarantined. **Nothing
    portfolio-level in the returned bundle means anything under a non-empty
    `omit`** -- not the modeled volatility, not the portfolio beta, not the
    concentration. Empty by default, so every existing caller is unchanged.

    `as_of` is a hard cutoff, enforced at the read rather than by trimming
    afterwards: bars dated after it are never fetched, so nothing downstream --
    the window, the alignment, the covariance, the benchmark -- can have seen
    them. `None` keeps the existing behaviour of reading everything stored, and
    is deliberately not the same statement as a cutoff of today: one is
    reproducible next week and the other is not.

    It is **not** stamped into `RiskConventions`. That type's `fingerprint` is
    the input to every stored Phase 4 `config_hash`, and adding a field to it
    would move every one of them for a run whose numbers had not changed. The
    window it produced is already recorded there as `window_end`; the request
    that produced the window belongs to the caller.
    """
    started = time.perf_counter()

    record = portfolio_store.get_portfolio(conn, portfolio_id, version_no=version_no)
    if record is None:
        raise PortfolioNotFound(portfolio_id)

    draft = subset.without(portfolio_store.as_draft(record), omit)
    tickers = sorted(draft.tickers)

    # The shipped registry is seeded by `ramos.jobs.seed`, at startup and after a
    # migration — not from here. A request runs scoped to a tenant, and the write
    # policy on `benchmark` refuses a system row to any scoped connection, which
    # is exactly the protection wanted: no request can edit a shipped definition.
    registry = benchmark_store.list_benchmarks(conn)
    benchmark = next(
        (b for b in registry if b.key == DEFAULT_BENCHMARK and b.is_valid), None
    )
    benchmark_tickers = list(benchmark.tickers) if benchmark else []

    # One read per concern over the union of the portfolio's tickers and the
    # benchmark's, exactly as `pipeline/comparison.py` does. The benchmark costs
    # no extra round trip.
    universe = sorted(set(tickers) | set(benchmark_tickers))
    conventions_in = settings.conventions
    bars = analytics_store.load_price_bars(conn, universe, end=as_of)
    dividends = analytics_store.load_dividends(conn, universe)
    bases = analytics_store.load_adjustment_bases(conn, universe)
    facts = portfolio_store.security_facts(conn, universe)
    curve = analytics_store.load_risk_free_curve(conn, conventions_in.risk_free_tenor)

    view = build_view(draft, {t: facts[t] for t in tickers if t in facts})
    inputs = build_security_inputs(
        tickers,
        bars=bars,
        dividends=dividends,
        bases=bases,
        facts=facts,
        return_basis=conventions_in.return_basis,
    )
    analysis = analyze(
        view,
        inputs,
        risk_free=curve,
        trading_days_per_year=conventions_in.trading_days_per_year,
        return_basis=conventions_in.return_basis,
        risk_free_tenor=conventions_in.risk_free_tenor,
        portfolio_version_id=str(record.get("version_id") or "") or None,
        portfolio_version_no=record.get("version_no"),
        basis=record.get("basis") or "simulated",
    )

    conventions = RiskConventions(
        portfolio_version_id=str(record.get("version_id") or "") or None,
        portfolio_version_no=record.get("version_no"),
        trading_days_per_year=settings.conventions.trading_days_per_year,
        conditional_benchmark=benchmark.name if benchmark else None,
        factor_benchmark=benchmark.name if benchmark else None,
        conditional_minimum_sample=MIN_CONDITIONAL_SAMPLE,
    )

    def bundle(state: RiskState) -> RiskBundle:
        return RiskBundle(
            state=state,
            portfolio_id=str(portfolio_id),
            portfolio_name=record.get("name") or "Portfolio",
            version_no=record.get("version_no"),
            benchmark=benchmark,
            analysis=analysis,
            compute_ms=int((time.perf_counter() - started) * 1000),
        )

    if analysis.series is None or not analysis.status.is_ok:
        return bundle(
            RiskState(
                tickers=(),
                days=(),
                columns={},
                weights=(),
                conventions=conventions,
                status=RiskStatus.PORTFOLIO_INVALID,
                message=(
                    analysis.message
                    or "This portfolio could not be analysed, so it has no risk model."
                ),
            )
        )

    series: PortfolioSeries = analysis.series
    days = list(series.days)
    if lookback is not None and lookback > 0:
        days = days[-lookback:]

    start_index = len(series.days) - len(days)
    columns = {
        ticker: tuple(series.asset_returns[ticker][start_index:])
        for ticker in series.tickers
    }
    order = len(series.tickers)

    # Weights the model is held at: the portfolio's own target weights, which are
    # what the holdings table shows and what a reader will expect a "current risk"
    # figure to describe. Not the drifted final-day weights — those are an
    # accident of when the analysis ran.
    weights = tuple(
        series.target_weights.get(ticker, 0.0) for ticker in series.tickers
    )
    # **Not floored at zero.** The signed weights plus cash total exactly one, and
    # for a margined book the weights alone total more than one — so the residual
    # is negative and that negative number *is* the borrowing. Flooring it made a
    # book long 130% on margin report no leverage at all, and seeded the what-if
    # engine's "this funds the change by borrowing" warning from a base that
    # claimed to have none. Model portfolios are validated to total one, so this
    # only ever departs from zero for a share-quantity book, which is precisely
    # the case that can be levered.
    cash = 1.0 - math.fsum(weights)

    conventions = _stamp(
        conventions,
        window_spec="lookback" if lookback else "full",
        lookback_sessions=lookback,
        window_start=days[0] if days else None,
        window_end=days[-1] if days else None,
        observations=len(days),
        constraining=tuple(analysis.window.constraining) if analysis.window else (),
        sessions_dropped=analysis.window.dropped_days if analysis.window else 0,
        minimum_observations=minimum_observations(order),
    )

    if order < MIN_HOLDINGS:
        return bundle(
            RiskState(
                tickers=series.tickers,
                days=tuple(days),
                columns=columns,
                weights=weights,
                cash_weight=cash,
                conventions=conventions,
                status=RiskStatus.TOO_FEW_HOLDINGS,
                message=(
                    "A risk decomposition needs at least two holdings — with one, "
                    "the whole of the risk is that holding."
                ),
            )
        )

    required = minimum_observations(order)
    if len(days) < required:
        return bundle(
            RiskState(
                tickers=series.tickers,
                days=tuple(days),
                columns=columns,
                weights=weights,
                cash_weight=cash,
                conventions=conventions,
                status=RiskStatus.INSUFFICIENT_HISTORY,
                message=(
                    f"A covariance matrix over {order} holdings needs at least "
                    f"{required} shared sessions; this window has {len(days)}."
                ),
            )
        )

    covariance = covariance_matrix(
        columns,
        series.tickers,
        periods_per_year=settings.conventions.trading_days_per_year,
    )
    if covariance is None:
        return bundle(
            RiskState(
                tickers=series.tickers,
                days=tuple(days),
                columns=columns,
                weights=weights,
                cash_weight=cash,
                conventions=conventions,
                status=RiskStatus.ENGINE_ERROR,
                message="The covariance matrix could not be built from this window.",
            )
        )

    report = validity(covariance)
    warnings: list[str] = []
    if report.note:
        warnings.append(report.note)

    status = RiskStatus.OK
    message = ""
    if not report.usable:
        status = RiskStatus.UNSTABLE_MATRIX
        message = report.note

    state = RiskState(
        tickers=series.tickers,
        days=tuple(days),
        columns=columns,
        weights=weights,
        cash_weight=cash,
        covariance=covariance,
        correlation=correlation_matrix(covariance),
        validity=report,
        conventions=conventions,
        status=status,
        message=message,
        warnings=tuple(warnings),
    )

    benchmark_returns: tuple[float, ...] = ()
    benchmark_error = ""
    benchmark_gap = ""
    if benchmark is not None:
        try:
            benchmark_returns, benchmark_gap = _benchmark_series(
                conn, benchmark, days, bars=bars, dividends=dividends, bases=bases
            )
        except Exception as exc:  # noqa: BLE001 - a missing reference is not a risk failure
            log.exception("benchmark series failed for %s", benchmark.key)
            benchmark_error = f"{type(exc).__name__}: {exc}"

    # Carried as the whole `Metric`, not as a bare float. Passing only the value
    # discarded the Phase 2 status that says *why* it is absent, leaving a consumer
    # unable to tell "too little history" from "not computed".
    realized = None
    if analysis.risk is not None and analysis.risk.volatility is not None:
        realized = analysis.risk.volatility

    return RiskBundle(
        state=state,
        portfolio_id=str(portfolio_id),
        portfolio_name=record.get("name") or "Portfolio",
        version_no=record.get("version_no"),
        benchmark=benchmark,
        benchmark_returns=benchmark_returns,
        benchmark_error=benchmark_error,
        benchmark_gap=benchmark_gap,
        realized_volatility=realized,
        analysis=analysis,
        compute_ms=int((time.perf_counter() - started) * 1000),
    )


def _stamp(conventions: RiskConventions, **fields: Any) -> RiskConventions:
    import dataclasses

    return dataclasses.replace(conventions, **fields)


def risk_payload(
    conn: Any, bundle: RiskBundle, *, cells: bool = True, series: bool = True
) -> dict[str, Any]:
    """One serialized result. The screen and the JSON route both read this.

    Every family is computed from `bundle.state` and from nothing else.
    """
    state = bundle.state
    payload: dict[str, Any] = {
        "status": state.status.value,
        "message": state.message,
        "portfolio": {
            "id": bundle.portfolio_id,
            "name": bundle.portfolio_name,
            "version_no": bundle.version_no,
        },
        "benchmark": (
            {"key": bundle.benchmark.key, "name": bundle.benchmark.name}
            if bundle.benchmark
            else None
        ),
        "compute_ms": bundle.compute_ms,
        "state": state.as_dict(cells=cells),
        "config_hash": state.conventions.config_hash(),
        "conventions": state.conventions.fingerprint(),
        "realized_volatility": (
            _metric_dict(bundle.realized_volatility)
            if bundle.realized_volatility is not None
            else None
        ),
    }

    if not state.is_ok:
        payload.update(
            {
                "decomposition": None,
                "concentration": None,
                "factor": None,
                "conditional": None,
                "lookthrough": None,
                "forward": None,
            }
        )
        return _serializable(payload)

    decomposition = decompose(state)
    payload["decomposition"] = decomposition.as_dict()

    payload["concentration"] = concentration(
        state.covariance.annualize().cells,
        state.tickers,
        basis=state.conventions.pca_basis,
        observations=state.observations,
    ).as_dict()

    if bundle.benchmark_returns:
        label = bundle.benchmark.name if bundle.benchmark else None
        payload["factor"] = factor_split(
            state,
            bundle.benchmark_returns,
            benchmark_label=label,
            trading_days_per_year=state.conventions.trading_days_per_year,
        ).as_dict()
        payload["conditional"] = conditional_correlation(
            state, bundle.benchmark_returns, benchmark_label=label
        ).as_dict()
    else:
        payload["factor"] = None
        payload["conditional"] = None

    weights = {t: state.weights[i] for i, t in enumerate(state.tickers)}

    funds = risk_store.load_fund_holdings(conn, list(state.tickers))
    # What the security master calls a fund, whether or not its composition has
    # ever been fetched. Without this, a fund nobody has ingested is simply absent
    # from `funds` and renders as a fully-transparent equity.
    fund_tickers = risk_store.etf_tickers(conn, list(state.tickers))
    facts = portfolio_store.security_facts(conn, list(state.tickers))
    sectors = {t: (facts[t].sector or "") for t in facts}
    names = {t: (facts[t].name or "") for t in facts}
    look = expand(
        weights, funds, sectors=sectors, names=names, fund_tickers=fund_tickers
    )
    payload["lookthrough"] = look.as_dict()
    payload["lookthrough"]["concentration_shift"] = concentration_shift(look, weights)

    volatility = risk_store.load_volatility(conn, list(state.tickers))
    payload["forward"] = forward_risk(weights, volatility).as_dict()

    if series:
        payload["sensitivity_tickers"] = list(state.tickers)

    return _serializable(payload)


def _serializable(value: Any) -> Any:
    """The last guard before Starlette, which encodes with `allow_nan=False`.

    Phase 2 learned that one escaped non-finite float is a bare 500 rather than a
    wrong number. Every structure here sanitizes its own fields; this sweeps the
    assembled payload anyway, because the cost is a walk over a few thousand
    values and the alternative is a screen that fails with no explanation.
    """
    import math

    if isinstance(value, dict):
        return {k: _serializable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_serializable(v) for v in value]
    if isinstance(value, float):
        if not math.isfinite(value):
            log.error("non-finite float reached the risk payload; nulled")
            return None
        return value
    if isinstance(value, date):
        return value.isoformat()
    return value
