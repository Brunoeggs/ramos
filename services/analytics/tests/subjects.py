"""Comparison-subject scaffolding for the Phase 3 tests.

A shared module rather than helpers repeated at the top of three files, because
building a `Subject` means going through the real Phase 2 engine — a
`PortfolioDraft`, a `PortfolioView`, `SecurityInput`s and `analyze()` — and three
copies of that would drift.

Everything here builds subjects the way the application does. Nothing is stubbed:
`subject_from_weights` runs `analytics.analyze`, so the `AnalyticsResult` a test
compares is the same object the screen renders.
"""

from __future__ import annotations

from datetime import date, timedelta

from ramos.analytics import SecurityInput, analyze
from ramos.benchmarks import BenchmarkDefinition
from ramos.comparison.types import Subject, SubjectKind, SubjectRef
from ramos.marketdata.types import AdjustmentBasis, ReturnSeries
from ramos.portfolio.types import (
    ConstructionMode,
    Holding,
    PortfolioDraft,
    RebalancePolicy,
    SecurityFacts,
    Side,
)
from ramos.portfolio.view import build_view
from ramos.rates.riskfree import RiskFreeCurve

START = date(2015, 1, 1)


def sessions(n: int, start: date = START) -> list[date]:
    """`n` consecutive weekdays. Plausible and monotonic is all these need."""
    out: list[date] = []
    day = start
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


def facts_for(ticker: str, days, *, sector: str = "Information Technology"):
    return SecurityFacts(
        ticker=ticker,
        known=True,
        name=f"{ticker} Inc.",
        sector=sector,
        asset_type="etf" if ticker in {"SPY", "QQQ", "IWM", "AGG"} else "equity",
        price=100.0,
        price_day=days[-1] if days else None,
        first_day=days[0] if days else None,
        last_day=days[-1] if days else None,
        ipo_date=days[0] if days else None,
        adjustment_basis="price_return",
    )


def security_input(ticker: str, days, returns, *, sector: str = "Information Technology"):
    return SecurityInput(
        ticker=ticker,
        series=ReturnSeries(
            ticker=ticker,
            days=tuple(days),
            returns=tuple(returns),
            basis=AdjustmentBasis.TOTAL_RETURN,
            source_basis=AdjustmentBasis.PRICE_RETURN,
            dividends_applied=True,
        ),
        sector=sector,
        asset_type="etf" if ticker in {"SPY", "QQQ", "IWM", "AGG"} else "equity",
        name=f"{ticker} Inc.",
    )


def flat_curve(rate: float = 0.02) -> RiskFreeCurve:
    return RiskFreeCurve([(date(2000, 1, 1), rate)], tenor="3month")


def subject_from_weights(
    key: str,
    label: str,
    weights: dict[str, float],
    asset_returns: dict[str, list[float]],
    *,
    days=None,
    policy: RebalancePolicy = RebalancePolicy.QUARTERLY,
    sectors: dict[str, str] | None = None,
    benchmark: bool = False,
    risk_free: RiskFreeCurve | None = None,
    cash: float = 0.0,
) -> Subject:
    """A comparison subject built through the real Phase 2 engine."""
    sectors = sectors or {}
    # An empty `asset_returns` is a deliberate case: a subject whose constituents
    # were never loaded, which the engine must refuse by name rather than analyse.
    length = len(next(iter(asset_returns.values()), ()))
    days = days or sessions(length)

    # Shorts are stored as a positive size plus a side, because "sell 5%" is how
    # the instruction is given — see `portfolio.types.Holding.signed_weight`. A
    # negative `target_weight` is refused by validation, so a helper that passed
    # one through would only ever be able to build long-only books.
    draft = PortfolioDraft(
        name=label,
        holdings=tuple(
            Holding(
                ticker=t,
                target_weight=abs(w),
                side=Side.SHORT if w < 0 else Side.LONG,
            )
            for t, w in sorted(weights.items())
        ),
        construction_mode=ConstructionMode.WEIGHT_MODEL,
        rebalance_policy=policy,
        cash=cash,
    )
    view = build_view(
        draft,
        {
            t: facts_for(t, days, sector=sectors.get(t, "Information Technology"))
            for t in weights
        },
    )
    result = analyze(
        view,
        {
            t: security_input(
                t, days, r, sector=sectors.get(t, "Information Technology")
            )
            for t, r in asset_returns.items()
        },
        risk_free=risk_free or flat_curve(),
    )
    ref = SubjectRef(
        kind=SubjectKind.BENCHMARK if benchmark else SubjectKind.PORTFOLIO,
        identity=key,
        label=label,
    )
    return Subject(ref=ref, label=label, result=result, is_benchmark=benchmark)


def subject_from_benchmark(
    definition: BenchmarkDefinition,
    asset_returns: dict[str, list[float]],
    *,
    days=None,
    sectors: dict[str, str] | None = None,
    risk_free: RiskFreeCurve | None = None,
) -> Subject:
    """A benchmark as a comparison subject, through the same engine a portfolio uses.

    This is the whole benchmark design in one call: `as_draft()` turns the
    definition into a model portfolio, and from there nothing distinguishes it
    from a portfolio — same canonical series, same drawdown, same conventions.
    """
    return subject_from_weights(
        definition.key,
        definition.name,
        definition.weights(),
        asset_returns,
        days=days,
        policy=definition.rebalance_policy,
        sectors=sectors,
        benchmark=True,
        risk_free=risk_free,
    )
