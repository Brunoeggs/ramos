"""Market data: normalization, corporate actions, reconciliation, return series."""

from .anomalies import (
    BarAnomaly,
    find_bad_bars,
    find_leading_outlier,
    find_spike_reversals,
    repair_bars,
)
from .calendar import AlignmentResult, align_series, window_floor
from .corporate_actions import (
    cumulative_split_factor,
    dividends_by_ex_date,
    parse_dividends,
    parse_splits,
    trailing_dividend_yield,
)
from .normalize import (
    close_series,
    detect_price_discontinuities,
    regular_session_bars,
    simple_returns,
)
from .reconcile import classify_adjustment_basis, classify_by_ex_dates, classify_by_precision
from .returns import (
    QuarantinedSeriesError,
    build_return_series,
    cumulative_return,
    growth_of_one,
)
from .sectors import SECTOR_ETFS, Sector, normalize_sector
from .types import (
    AdjustmentBasis,
    AdjustmentClassification,
    Confidence,
    Dividend,
    PriceBar,
    ReturnSeries,
    Session,
    Split,
)

__all__ = [
    "AdjustmentBasis",
    "AdjustmentClassification",
    "AlignmentResult",
    "BarAnomaly",
    "Confidence",
    "Dividend",
    "PriceBar",
    "QuarantinedSeriesError",
    "ReturnSeries",
    "SECTOR_ETFS",
    "Sector",
    "Session",
    "Split",
    "align_series",
    "build_return_series",
    "classify_adjustment_basis",
    "classify_by_ex_dates",
    "classify_by_precision",
    "close_series",
    "cumulative_return",
    "cumulative_split_factor",
    "detect_price_discontinuities",
    "dividends_by_ex_date",
    "find_bad_bars",
    "find_leading_outlier",
    "find_spike_reversals",
    "growth_of_one",
    "repair_bars",
    "normalize_sector",
    "parse_dividends",
    "parse_splits",
    "regular_session_bars",
    "simple_returns",
    "trailing_dividend_yield",
    "window_floor",
]
