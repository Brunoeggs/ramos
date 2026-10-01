"""Analytics core: one canonical portfolio return series, and the metrics over it.

Pure and I/O-free, mirroring `marketdata` and `portfolio`. It never opens a
database connection, never calls the vendor, and never formats anything for
display — persistence lives in `db`, fetching in `pipeline.analytics`, and
presentation in `api`. That is what lets the same functions serve the HTTP API, a
notebook and an agent without dragging a connection along.

The one rule worth restating here, because every other guarantee depends on it:

    **Every metric is a function of `PortfolioSeries` and nothing else.**

CAGR, volatility, drawdown, Sharpe and contribution do not each reconstruct
portfolio history. They read one series, built once, by `series.py`.
"""

from ramos.analytics.engine import (
    AnalyticsResult,
    Diagnostic,
    HoldingAnalytics,
    SecurityInput,
    Window,
    analyze,
)
from ramos.analytics.metrics import (
    MIN_DAYS_FOR_ANNUALIZED_RETURN,
    MIN_DAYS_FOR_RATIO,
    MIN_DAYS_FOR_TAIL,
    MIN_DAYS_FOR_VOLATILITY,
    ConcentrationMetrics,
    Contribution,
    ContributionResult,
    DrawdownEpisode,
    DrawdownMetrics,
    PeriodReturn,
    ReturnMetrics,
    RiskAdjustedMetrics,
    RiskMetrics,
    calendar_months,
    calendar_months_of,
    calendar_years,
    concentration_metrics,
    contribution,
    cvar_tail,
    drawdown_curve,
    drawdown_episodes,
    drawdown_metrics,
    historical_cvar,
    return_metrics,
    risk_adjusted_metrics,
    risk_metrics,
)
from ramos.analytics.series import (
    UnsupportedRebalancePolicy,
    build_portfolio_series,
    net_asset_value,
    rebalance_days,
    wealth_index,
    weights_from_quantities,
)
from ramos.analytics.types import (
    AnalysisStatus,
    AnalyticsConventions,
    Metric,
    MetricStatus,
    PortfolioSeries,
    SecuritySeries,
)

__all__ = [
    "MIN_DAYS_FOR_ANNUALIZED_RETURN",
    "MIN_DAYS_FOR_RATIO",
    "MIN_DAYS_FOR_TAIL",
    "MIN_DAYS_FOR_VOLATILITY",
    "AnalysisStatus",
    "AnalyticsConventions",
    "AnalyticsResult",
    "ConcentrationMetrics",
    "Contribution",
    "ContributionResult",
    "Diagnostic",
    "DrawdownEpisode",
    "DrawdownMetrics",
    "HoldingAnalytics",
    "Metric",
    "MetricStatus",
    "PeriodReturn",
    "PortfolioSeries",
    "ReturnMetrics",
    "RiskAdjustedMetrics",
    "RiskMetrics",
    "SecurityInput",
    "SecuritySeries",
    "UnsupportedRebalancePolicy",
    "Window",
    "analyze",
    "build_portfolio_series",
    "calendar_months",
    "calendar_months_of",
    "calendar_years",
    "concentration_metrics",
    "contribution",
    "cvar_tail",
    "drawdown_curve",
    "drawdown_episodes",
    "drawdown_metrics",
    "historical_cvar",
    "net_asset_value",
    "rebalance_days",
    "return_metrics",
    "risk_adjusted_metrics",
    "risk_metrics",
    "wealth_index",
    "weights_from_quantities",
]
