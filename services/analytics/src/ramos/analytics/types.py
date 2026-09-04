"""Types for the analytics engine: statuses, metrics, conventions, results.

Pure and immutable, like `marketdata.types` and `portfolio.types`. Nothing here
touches the database, the vendor or the web layer.

Three ideas carry most of the weight:

**A metric is a value plus a status plus a sentence.** Returning a bare float
forces every caller to invent its own meaning for "we could not compute this",
and the meanings diverge: one screen shows `0.00`, another shows a dash, the JSON
shows `null`, and none of them says why. `Metric` carries the machine-readable
status and the human-readable reason side by side, so the frontend renders the
explanation rather than reconstructing it.

**No metric is ever NaN or infinity.** Those are what a division by zero looks
like after it has stopped being an error and started being a number. They
serialize to invalid JSON, they format as the literal text `nan`, and they
compare false against themselves. `Metric.of()` refuses them at construction and
the value becomes `None` with a status that says what happened.

**Conventions travel with the result, not with the documentation.** Every field
in `AnalyticsConventions` changes at least one number on screen. They are
recorded on the result and hashed into `config_hash`, so a stored figure can be
reproduced or invalidated rather than argued about.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from types import MappingProxyType
from typing import Any

from ramos.config import ENGINE_VERSION


class MetricStatus(str, Enum):
    """Why a metric does or does not have a value.

    Separate from the value so a screen never has to infer intent from `None`.
    `insufficient_history` and `unavailable` look identical in JSON otherwise, and
    they need different words in front of a client: one is "come back in a year",
    the other is "we are missing an input".
    """

    #: Computed. `value` is a real number.
    AVAILABLE = "available"
    #: The window is too short for this metric to mean anything. Not an error.
    INSUFFICIENT_HISTORY = "insufficient_history"
    #: Undefined for this input: a zero denominator, a flat series, no drawdown.
    NOT_APPLICABLE = "not_applicable"
    #: An input the metric needs was not available (e.g. no risk-free observations).
    UNAVAILABLE = "unavailable"


class AnalysisStatus(str, Enum):
    """The outcome of a whole analysis.

    A portfolio that cannot be analyzed fails in one of several distinguishable
    ways, and collapsing them into a single "error" is how a data-quality
    quarantine gets mistaken for a bug in the engine.
    """

    OK = "ok"
    #: The saved portfolio does not validate: weights do not total, ticker unknown.
    PORTFOLIO_INVALID = "portfolio_invalid"
    #: No stored price history for one or more holdings.
    NO_HISTORY = "no_history"
    #: Histories exist but do not overlap enough to form a series.
    INSUFFICIENT_HISTORY = "insufficient_history"
    #: A holding's adjustment basis is unclassified, so its returns are quarantined.
    DATA_QUALITY_BLOCKED = "data_quality_blocked"
    #: The stored rebalance policy is not one the engine implements.
    UNSUPPORTED_POLICY = "unsupported_rebalance_policy"
    #: The engine raised. Surfaced rather than swallowed.
    ENGINE_ERROR = "engine_error"

    @property
    def is_ok(self) -> bool:
        return self is AnalysisStatus.OK


def finite(value: float | None) -> float | None:
    """`None` for anything that is not a real, finite number.

    NaN and infinity are the shape a division by zero takes once it has escaped
    the place that should have caught it. They break `json.dumps` (which Starlette
    calls with `allow_nan=False`), they format as `nan%`, and `nan != nan`.
    """
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


@dataclass(frozen=True, slots=True)
class Metric:
    """One computed figure, its status, and the sentence that explains it.

    `note` is prose for a reader; `status` is for code. Neither is derived from
    the other, because "not enough history" needs a different sentence when it is
    three months of data than when it is three days.
    """

    key: str
    value: float | None = None
    status: MetricStatus = MetricStatus.AVAILABLE
    note: str = ""
    #: Presentation hint, not a unit conversion: `fraction`, `ratio`, `count`,
    #: `days` or `years`. The formatter picks a renderer from it; the number is
    #: always stored in its natural unit (a fraction is 0.25, never 25).
    unit: str = "fraction"

    @classmethod
    def of(
        cls,
        key: str,
        value: float | None,
        *,
        unit: str = "fraction",
        note: str = "",
        absent_status: MetricStatus = MetricStatus.NOT_APPLICABLE,
        absent_note: str = "",
    ) -> Metric:
        """Build a metric, refusing NaN and infinity at the boundary."""
        clean = finite(value)
        if clean is None:
            return cls(
                key,
                None,
                absent_status,
                absent_note or "Not computable from this series.",
                unit,
            )
        return cls(key, clean, MetricStatus.AVAILABLE, note, unit)

    @classmethod
    def absent(
        cls, key: str, status: MetricStatus, note: str, *, unit: str = "fraction"
    ) -> Metric:
        return cls(key, None, status, note, unit)

    @property
    def is_available(self) -> bool:
        return self.status is MetricStatus.AVAILABLE and self.value is not None

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "value": self.value,
            "status": self.status.value,
            "note": self.note,
            "unit": self.unit,
        }


@dataclass(frozen=True, slots=True)
class AnalyticsConventions:
    """Everything that changes a number, recorded on the result that used it.

    Written out in full rather than referenced by name, because the point of the
    stamp is that a reader does not have to look anything up. `fingerprint()` is
    the canonical ordering and `config_hash()` is what identifies a run.
    """

    # --- series construction
    #: `total_return` or `price_return`. What the per-security series represents.
    return_basis: str = "total_return"
    #: `simple`. A portfolio return is a weighted sum of simple returns; log
    #: returns do not aggregate linearly across positions, so they are not used.
    return_type: str = "simple"
    #: `daily`.
    frequency: str = "daily"
    #: Stored closes are split-adjusted at source; dividends are added per security
    #: only where classification proved they are not already embedded.
    price_adjustment: str = "split_adjusted_source"

    # --- calendar and window
    #: Only days on which every holding traded are used.
    trading_calendar: str = "intersection_of_stored_sessions"
    #: The window floor is the latest constituent start. A 2021 listing cannot be
    #: analyzed over ten years.
    inception_handling: str = "latest_constituent_start"
    #: Never forward-filled: carrying a price forward manufactures a zero-return
    #: day that did not happen, and manufactured days flatter volatility.
    missing_data_policy: str = "no_forward_fill"
    window_spec: str = "max"
    window_start: date | None = None
    window_end: date | None = None
    observations: int = 0

    # --- weights
    #: `weight_model` or `position_actual`.
    construction_mode: str = "weight_model"
    #: How position sizes became weights. For share quantities this names the day
    #: the shares were valued; for a model it is the saved targets.
    valuation_basis: str = "target_weights"
    valuation_day: date | None = None

    # --- rebalancing
    rebalance_policy: str = "quarterly"
    rebalance_threshold_bps: int | None = None
    #: Weights are reset at the close of the prior session, so the reset is in
    #: force for the whole of the first day it applies to. No look-ahead: a
    #: threshold test reads only weights implied by returns already realised.
    rebalance_timing: str = "close_of_prior_session"
    #: Weights reset to target on the first trading day of each new period; a
    #: boundary that is not a trading day moves the reset to the next session.
    rebalance_boundary: str = "first_trading_day_of_period"
    #: Inception is not counted as a rebalance; this is the first one that is.
    first_rebalance: date | None = None
    rebalance_count: int = 0

    # --- annualization and risk-free
    trading_days_per_year: int = 252
    risk_free_source: str = "treasury_yield"
    risk_free_tenor: str = "3month"
    #: Monthly observations held constant across each month's trading days.
    risk_free_interpolation: str = "step"
    #: Days in the window falling outside the observed rate range, which therefore
    #: carry the nearest observation rather than a measured one.
    risk_free_extrapolated_days: int = 0

    # --- metric definitions that are choices, not facts
    #: Sharpe and Sortino both use per-day excess returns, so a changing rate
    #: regime is respected rather than averaged away.
    excess_return_method: str = "per_day_arithmetic"
    #: Sortino's denominator is the downside deviation of *excess* returns below
    #: zero; the separately reported downside deviation uses portfolio returns
    #: below zero. Both are stated because they are different numbers.
    sortino_target: str = "risk_free"
    downside_target: str = "zero"
    #: Target semideviation: the sum of squared shortfalls is divided by every
    #: observation, not only the negative ones.
    downside_denominator: str = "all_observations"
    #: Calmar divides the annualized return by the deepest drawdown of the same
    #: window, not by a fixed three-year one.
    calmar_window: str = "full_analysis_window"
    #: Historical (empirical percentile). Parametric and Cornish-Fisher variants
    #: are deliberately not offered rather than silently substituted.
    var_method: str = "historical"
    #: Carino linking, so per-security contributions sum exactly to the compounded
    #: portfolio return instead of to the sum of daily contributions.
    contribution_method: str = "carino_linked_arithmetic"

    # --- provenance
    engine_version: str = ENGINE_VERSION
    portfolio_version_id: str | None = None
    portfolio_version_no: int | None = None
    #: `simulated` or `actual`. A model portfolio's history is a backtest, and the
    #: flag exists so the UI cannot present it as a track record.
    basis: str = "simulated"

    def fingerprint(self) -> dict[str, Any]:
        """Every convention, in a stable order, as plain JSON values."""
        return {
            "engine_version": self.engine_version,
            "return_basis": self.return_basis,
            "return_type": self.return_type,
            "frequency": self.frequency,
            "price_adjustment": self.price_adjustment,
            "trading_calendar": self.trading_calendar,
            "inception_handling": self.inception_handling,
            "missing_data_policy": self.missing_data_policy,
            "window_spec": self.window_spec,
            "window_start": self.window_start.isoformat() if self.window_start else None,
            "window_end": self.window_end.isoformat() if self.window_end else None,
            "observations": self.observations,
            "construction_mode": self.construction_mode,
            "valuation_basis": self.valuation_basis,
            "valuation_day": self.valuation_day.isoformat() if self.valuation_day else None,
            "rebalance_policy": self.rebalance_policy,
            "rebalance_threshold_bps": self.rebalance_threshold_bps,
            "rebalance_timing": self.rebalance_timing,
            "rebalance_boundary": self.rebalance_boundary,
            "first_rebalance": (
                self.first_rebalance.isoformat() if self.first_rebalance else None
            ),
            "rebalance_count": self.rebalance_count,
            "trading_days_per_year": self.trading_days_per_year,
            "risk_free_source": self.risk_free_source,
            "risk_free_tenor": self.risk_free_tenor,
            "risk_free_interpolation": self.risk_free_interpolation,
            "risk_free_extrapolated_days": self.risk_free_extrapolated_days,
            "excess_return_method": self.excess_return_method,
            "sortino_target": self.sortino_target,
            "downside_target": self.downside_target,
            "downside_denominator": self.downside_denominator,
            "calmar_window": self.calmar_window,
            "var_method": self.var_method,
            "contribution_method": self.contribution_method,
            "portfolio_version_id": self.portfolio_version_id,
            "portfolio_version_no": self.portfolio_version_no,
            "basis": self.basis,
        }

    def config_hash(self) -> str:
        """Identity of a run: subject version plus every convention that shaped it.

        `analysis_run` is keyed on this. Two runs sharing a hash must produce the
        same numbers, which is only true if the hash covers everything that
        changes them — hence hashing the whole fingerprint rather than a chosen
        subset that falls behind the next time a convention is added.
        """
        payload = json.dumps(self.fingerprint(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class SecuritySeries:
    """One holding's daily returns, with the provenance that produced them."""

    ticker: str
    days: tuple[date, ...]
    returns: tuple[float, ...]
    basis: str
    #: Flags carried from `marketdata.returns.build_return_series`.
    flags: tuple[str, ...] = ()

    def __len__(self) -> int:
        return len(self.returns)


@dataclass(frozen=True, slots=True)
class PortfolioSeries:
    """The canonical portfolio return series, and the weight path that produced it.

    Every Phase 2 metric derives from this object and only from this object. That
    is the architectural point: if volatility and drawdown each rebuilt the
    portfolio's history their own way, a disagreement between them would be
    invisible and unfixable.

    `weights` are **start-of-day** weights — what was held going into the day whose
    return sits at the same index. They already carry any cash residual in their
    denominator, which is what makes this identity exact rather than approximate::

        returns[t] == sum(weights[ticker][t] * asset_returns[ticker][t])
    """

    days: tuple[date, ...]
    returns: tuple[float, ...]
    tickers: tuple[str, ...]
    #: ticker -> start-of-day weight, one per day. Read-only: see `__post_init__`.
    weights: dict[str, tuple[float, ...]]
    #: ticker -> daily arithmetic contribution, weight times asset return.
    contributions: dict[str, tuple[float, ...]]
    #: The aligned per-security returns the series was built from.
    asset_returns: dict[str, tuple[float, ...]]
    #: Days on which weights were reset to target. Inception is excluded: setting
    #: the opening weights is not a rebalance, and counting it would make a
    #: never-rebalance portfolio report one rebalance.
    rebalance_days: tuple[date, ...] = ()
    #: Weight held outside the named securities — cash, or the residual of a book
    #: whose signed weights do not total one. Held at a zero yield.
    cash_weights: tuple[float, ...] = ()
    target_weights: dict[str, float] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if len(self.days) != len(self.returns):
            raise ValueError("days and returns must be the same length")
        # `frozen=True` stops the attribute being rebound; it does nothing about
        # the dict behind it. Since every metric family reads this one object,
        # a caller mutating `series.weights` in place would silently change
        # numbers that had already been computed and reported elsewhere. Wrapping
        # makes "one canonical series" enforced rather than merely documented.
        for name in ("weights", "contributions", "asset_returns", "target_weights"):
            value = getattr(self, name)
            if not isinstance(value, MappingProxyType):
                object.__setattr__(self, name, MappingProxyType(dict(value)))

    def __len__(self) -> int:
        return len(self.returns)

    @property
    def start(self) -> date | None:
        return self.days[0] if self.days else None

    @property
    def end(self) -> date | None:
        return self.days[-1] if self.days else None

    def years(self, trading_days_per_year: int = 252) -> float:
        return len(self.returns) / trading_days_per_year

    def final_weights(self) -> dict[str, float]:
        """Weights on the last day of the window, before that day's return."""
        return {t: w[-1] for t, w in self.weights.items() if w}
