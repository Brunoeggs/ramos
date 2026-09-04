"""Statuses, conventions, and **the canonical risk state**.

Phase 2 built one return series so that CAGR and volatility could not disagree.
Phase 3 built one aligned comparison so that beta and tracking error could not
measure different periods. Phase 4's equivalent is `RiskState`: one window, one
constituent matrix, one weight vector, one annualization, decided once.

**The rule this module exists to enforce.** Every Phase 4 calculation consumes this
state or a state explicitly derived from it. Nothing downstream may choose its own
window, observation count, weights, annualization factor, missing-data behaviour,
return basis or constituent universe. A covariance matrix that says one thing while
the risk decomposition quietly used a different sample is worse than either being
absent, because both numbers arrive on screen looking equally settled and there is
no way for a reader to tell which one is lying.

Two distinct volatilities, and why both exist
---------------------------------------------------------------------------
This is the single most important thing to understand before reading a Phase 4
number.

**Realized volatility** (Phase 2) is the standard deviation of what the portfolio
*actually did*: weights drift between rebalances, the book is whatever it became,
and the answer describes history.

**Modeled volatility** (Phase 4) is `sqrt(wᵀΣw)` for one fixed weight vector: what a
book held at *today's* weights would have experienced over the same window. It
describes the portfolio as it stands now.

These are different questions and they have different answers, and the difference
is not an error to be reconciled away. A book that was 90% cash for the first half
of its life has a low realized volatility and may have a high modeled one. The two
are equal only when the weights never moved, which the tests assert directly rather
than approximately. Neither this module nor the screen presents them as the same
number wearing two names.

Weights are signed fractions of net asset value
---------------------------------------------------------------------------
Inherited from Phase 2 and non-negotiable: a short is a negative weight, leverage
shows up as magnitudes above one, and the signed weights plus cash total exactly
one. Phase 2's one critical defect was a gross-normalized vector reaching a
NAV-fraction model, and Phase 3's was a shared weight read as a percentage of a
levered book. Phase 4 touches weights in more formulas than either, so the rule is
stated once here and every consumer is written against it.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from types import MappingProxyType
from typing import Any

from ramos.analytics.types import finite
from ramos.config import ENGINE_VERSION
from ramos.risk.matrix import MatrixStatus, MatrixValidity, RiskMatrix

#: Bumped when a change alters a Phase 4 number. Separate from `ENGINE_VERSION`
#: so a risk-model change does not invalidate every stored Phase 2 analysis, and
#: stamped alongside it so a stored risk result names both.
RISK_MODEL_VERSION = "0.1.0"


class RiskStatus(str, Enum):
    """Why a risk state is or is not usable.

    Mirrors `AnalysisStatus` deliberately: the screen already knows how to render
    a status plus a human sentence, and inventing a second vocabulary for the same
    idea is how two screens end up disagreeing about what "unavailable" looks like.
    """

    OK = "ok"
    #: The portfolio itself could not be analysed, so there is nothing to model.
    PORTFOLIO_INVALID = "portfolio_invalid"
    #: Fewer paired sessions than a matrix of this order can be estimated from.
    INSUFFICIENT_HISTORY = "insufficient_history"
    #: The covariance matrix is not a covariance matrix. See `MatrixStatus`.
    UNSTABLE_MATRIX = "unstable_matrix"
    #: Every constituent is flat, so there is no variance to decompose.
    ZERO_VARIANCE = "zero_variance"
    #: One holding, or none. A one-security book has no risk *decomposition* —
    #: its whole risk is itself — and a correlation matrix of order one is a
    #: tautology rather than a finding.
    TOO_FEW_HOLDINGS = "too_few_holdings"
    #: Raised, caught and reported rather than escaping as a 500.
    ENGINE_ERROR = "engine_error"

    @property
    def is_ok(self) -> bool:
        return self is RiskStatus.OK


class FamilyStatus(str, Enum):
    """Why one metric family within an otherwise-fine state is absent.

    A risk state can be perfectly good while one family built on it is not: the
    conditional-correlation sample can be too small in a state with thousands of
    sessions, and forward risk can be missing for one security in a book where
    everything else resolves. The state does not degrade because a family did.
    """

    AVAILABLE = "available"
    INSUFFICIENT_HISTORY = "insufficient_history"
    INSUFFICIENT_SAMPLE = "insufficient_sample"
    UNSTABLE_MATRIX = "unstable_matrix"
    NOT_APPLICABLE = "not_applicable"
    UNAVAILABLE = "unavailable"


#: The default risk window, in trading sessions. `None` means the whole shared
#: window Phase 2 already established.
#:
#: **Why the full window is the default.** A shorter lookback is the more usual
#: risk convention, and it is genuinely the better *estimator* — a covariance
#: matrix spanning 2008 and 2021 averages two regimes that never coexisted. But
#: defaulting to it here would silently put Phase 4's modeled volatility on a
#: different sample from Phase 2's realized volatility, and the first thing anyone
#: does with two volatilities on one screen is compare them. Matching windows by
#: default makes that comparison honest and makes the reconciliation exact; a
#: shorter window is one field away and is stamped when used.
DEFAULT_LOOKBACK_SESSIONS: int | None = None

#: A decomposition needs at least two positions to have something to decompose.
MIN_HOLDINGS = 2


@dataclass(frozen=True, slots=True)
class RiskConventions:
    """Everything that shaped a risk result, stamped onto the result.

    Its own type rather than fields bolted onto `AnalyticsConventions`, following
    the precedent Phase 3 set: a Phase 4 convention change must not alter a stored
    Phase 2 hash, and a phase that owns its own conventions can be versioned
    without coordinating with the phases either side of it.
    """

    # --- identity
    engine_version: str = ENGINE_VERSION
    risk_model_version: str = RISK_MODEL_VERSION
    portfolio_version_id: str | None = None
    portfolio_version_no: int | None = None

    # --- the window
    #: `full` when the risk window is Phase 2's whole shared window, `lookback`
    #: when it was shortened. Never inferred from the dates at read time.
    window_spec: str = "full"
    lookback_sessions: int | None = None
    window_start: date | None = None
    window_end: date | None = None
    observations: int = 0
    #: The security whose own history starts latest and therefore fixes the start.
    constraining: tuple[str, ...] = ()
    sessions_dropped: int = 0

    # --- the return sample
    return_basis: str = "total_return"
    frequency: str = "daily"
    #: Never `forward_fill`. Manufacturing an observation to lengthen a sample
    #: puts a zero return on a day that did not happen and biases every second
    #: moment downward — which shows up as a portfolio that looks safer than it is.
    missing_data_policy: str = "intersect"

    # --- the matrix
    covariance_estimator: str = "sample"
    #: `n-1`, matching every other second moment in this engine.
    covariance_denominator: str = "n_minus_1"
    #: What the stored matrix is scaled to. Annualization happens on report.
    covariance_scale: str = "periodic"
    trading_days_per_year: int = 252
    minimum_observations: int = 0
    #: Never `nearest_psd` or `shrinkage` in v1. Repairing a matrix returns a full
    #: set of confident numbers describing a matrix nobody supplied.
    matrix_repair: str = "none"
    negative_eigenvalue_tolerance: float = 1e-8

    # --- weights
    #: `nav_fraction`. Signed, cash-inclusive, totalling one.
    weight_basis: str = "nav_fraction"
    #: Which weights the model is held at.
    weight_source: str = "target"

    # --- the derived families
    pca_basis: str = "covariance"
    conditional_rule: str = "worst_decile_of_benchmark_days"
    conditional_benchmark: str | None = None
    conditional_minimum_sample: int = 0
    factor_model: str = "single_factor_benchmark"
    factor_benchmark: str | None = None
    lookthrough_depth: int = 1
    lookthrough_residual_policy: str = "disclosed"
    lookthrough_as_of: date | None = None
    forward_iv_source: str | None = None
    forward_iv_tenor: str | None = None
    forward_realized_horizon: str | None = None
    #: Set only by the what-if engine, on a derived state.
    what_if_funding: str | None = None

    def fingerprint(self) -> dict[str, Any]:
        """Every convention, in a stable order, as plain JSON values.

        Hand-written rather than reflected over the dataclass, matching Phase 2.
        The cost is that a new field must be added in two places; the benefit is
        that adding a field is a deliberate act rather than something that
        silently changes every stored hash.
        """
        return {
            "engine_version": self.engine_version,
            "risk_model_version": self.risk_model_version,
            "portfolio_version_id": self.portfolio_version_id,
            "portfolio_version_no": self.portfolio_version_no,
            "window_spec": self.window_spec,
            "lookback_sessions": self.lookback_sessions,
            "window_start": self.window_start.isoformat() if self.window_start else None,
            "window_end": self.window_end.isoformat() if self.window_end else None,
            "observations": self.observations,
            "constraining": list(self.constraining),
            "sessions_dropped": self.sessions_dropped,
            "return_basis": self.return_basis,
            "frequency": self.frequency,
            "missing_data_policy": self.missing_data_policy,
            "covariance_estimator": self.covariance_estimator,
            "covariance_denominator": self.covariance_denominator,
            "covariance_scale": self.covariance_scale,
            "trading_days_per_year": self.trading_days_per_year,
            "minimum_observations": self.minimum_observations,
            "matrix_repair": self.matrix_repair,
            "negative_eigenvalue_tolerance": self.negative_eigenvalue_tolerance,
            "weight_basis": self.weight_basis,
            "weight_source": self.weight_source,
            "pca_basis": self.pca_basis,
            "conditional_rule": self.conditional_rule,
            "conditional_benchmark": self.conditional_benchmark,
            "conditional_minimum_sample": self.conditional_minimum_sample,
            "factor_model": self.factor_model,
            "factor_benchmark": self.factor_benchmark,
            "lookthrough_depth": self.lookthrough_depth,
            "lookthrough_residual_policy": self.lookthrough_residual_policy,
            "lookthrough_as_of": (
                self.lookthrough_as_of.isoformat() if self.lookthrough_as_of else None
            ),
            "forward_iv_source": self.forward_iv_source,
            "forward_iv_tenor": self.forward_iv_tenor,
            "forward_realized_horizon": self.forward_realized_horizon,
            "what_if_funding": self.what_if_funding,
        }

    def config_hash(self) -> str:
        payload = json.dumps(self.fingerprint(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class RiskState:
    """One window, one matrix, one weight vector. The whole of Phase 4 reads this.

    Immutable in substance, not only in name: the mappings are wrapped in
    `MappingProxyType` and the sequences are tuples, so a downstream family cannot
    quietly re-weight the state it was handed. The what-if engine derives a *new*
    state through `with_weights` rather than mutating this one — a slider that
    edited the base state would leave every subsequent figure on the screen
    describing a portfolio the user never saved.
    """

    tickers: tuple[str, ...]
    days: tuple[date, ...]
    #: Aligned per-constituent returns, keyed by ticker, every column the same
    #: length as `days`. Sourced from `PortfolioSeries.asset_returns`, whose
    #: alignment was enforced when the series was built.
    columns: Mapping[str, tuple[float, ...]]
    #: Signed NAV fractions, in `tickers` order. The single authoritative vector.
    weights: tuple[float, ...]
    cash_weight: float = 0.0
    covariance: RiskMatrix | None = None
    correlation: RiskMatrix | None = None
    validity: MatrixValidity = field(default_factory=MatrixValidity)
    conventions: RiskConventions = field(default_factory=RiskConventions)
    status: RiskStatus = RiskStatus.OK
    message: str = ""
    #: Non-fatal things a reader should know: a security that never moved, a
    #: window shortened by one late-listing holding.
    warnings: tuple[str, ...] = ()
    #: What this state was derived from, when it is a what-if child. `None` for a
    #: base state built from a portfolio version.
    derived_from: str | None = None

    def __post_init__(self) -> None:
        # `MappingProxyType` freezes the mapping, not what it holds. A caller
        # passing lists would get a state whose top-level dict cannot be
        # reassigned and whose per-ticker series could still be edited in place,
        # which is immutability in name only — so the values are coerced too.
        if not isinstance(self.columns, MappingProxyType):
            object.__setattr__(
                self,
                "columns",
                MappingProxyType(
                    {k: tuple(v) for k, v in self.columns.items()}
                ),
            )

    # --- shape

    @property
    def order(self) -> int:
        return len(self.tickers)

    @property
    def observations(self) -> int:
        return len(self.days)

    @property
    def is_ok(self) -> bool:
        return self.status is RiskStatus.OK

    @property
    def usable(self) -> bool:
        """Whether matrix risk figures may be reported from this state."""
        return self.is_ok and self.covariance is not None and self.validity.usable

    # --- exposure, on one definition each

    @property
    def net_exposure(self) -> float:
        """Signed weights summed. One for an ordinary book, less when it holds
        cash, more when it is levered long, near zero when it is market-neutral."""
        return finite(math.fsum(self.weights)) or 0.0

    @property
    def gross_exposure(self) -> float:
        """Absolute weights summed. The size of the book, not its direction.

        The number that separates a market-neutral fund from a cash pile: both
        have a net near zero and only one of them owns anything.
        """
        return finite(math.fsum(abs(w) for w in self.weights)) or 0.0

    @property
    def long_exposure(self) -> float:
        return finite(math.fsum(w for w in self.weights if w > 0.0)) or 0.0

    @property
    def short_exposure(self) -> float:
        """Reported as a negative number, because it is one."""
        return finite(math.fsum(w for w in self.weights if w < 0.0)) or 0.0

    @property
    def leverage_ratio(self) -> float | None:
        """Gross exposure per unit of net asset value, or `None` when net is nil.

        A market-neutral book has no meaningful leverage *ratio* — dividing by a
        net of zero is what produces the infinity that Starlette then refuses to
        encode. Its gross exposure is the number that matters and is reported
        directly.
        """
        net = self.net_exposure
        if abs(net) < 1e-12:
            return None
        value = self.gross_exposure / net
        return value if math.isfinite(value) else None

    def weight_of(self, ticker: str) -> float:
        index = self.index(ticker)
        return self.weights[index] if index is not None else 0.0

    def index(self, ticker: str) -> int | None:
        try:
            return self.tickers.index(ticker)
        except ValueError:
            return None

    # --- derivation

    def with_weights(
        self,
        weights: Sequence[float],
        *,
        cash_weight: float | None = None,
        funding: str | None = None,
        derived_from: str | None = None,
    ) -> RiskState:
        """A child state at different weights, sharing this state's matrix.

        **The covariance matrix is reused, not recomputed.** A weight change does
        not change how two securities co-moved over a window that already
        happened, so recomputing would burn ~160 ms on a thirty-position book to
        arrive at exactly the same matrix — and would make a slider that moves
        through fifty positions cost eight seconds instead of three milliseconds.

        The base state is untouched. Everything here is rebuilt into a new object;
        nothing is assigned through.
        """
        if len(weights) != self.order:
            raise ValueError(
                f"a derived state needs one weight per security: got {len(weights)} "
                f"for {self.order}"
            )
        conventions = self.conventions
        if funding is not None:
            conventions = _replace_funding(conventions, funding)
        return RiskState(
            tickers=self.tickers,
            days=self.days,
            columns=self.columns,
            weights=tuple(float(w) for w in weights),
            cash_weight=(
                float(cash_weight) if cash_weight is not None else self.cash_weight
            ),
            covariance=self.covariance,
            correlation=self.correlation,
            validity=self.validity,
            conventions=conventions,
            status=self.status,
            message=self.message,
            warnings=self.warnings,
            derived_from=derived_from or self.derived_from or "base",
        )

    def as_dict(self, *, cells: bool = False) -> dict[str, Any]:
        """The state's own description. The matrices are opt-in.

        A 30×30 matrix is 900 numbers, which is a useful detail view and a
        wasteful default on a screen that mostly wants a headline. `cells=True`
        is what the matrix panel asks for.
        """
        return {
            "tickers": list(self.tickers),
            "weights": list(self.weights),
            "cash_weight": self.cash_weight,
            "net_exposure": self.net_exposure,
            "gross_exposure": self.gross_exposure,
            "long_exposure": self.long_exposure,
            "short_exposure": self.short_exposure,
            "leverage_ratio": self.leverage_ratio,
            "observations": self.observations,
            "window_start": self.days[0].isoformat() if self.days else None,
            "window_end": self.days[-1].isoformat() if self.days else None,
            "covariance": (
                self.covariance.as_dict(cells=cells) if self.covariance else None
            ),
            "correlation": (
                self.correlation.as_dict(cells=cells) if self.correlation else None
            ),
            "validity": self.validity.as_dict(),
            "conventions": self.conventions.fingerprint(),
            "config_hash": self.conventions.config_hash(),
            "status": self.status.value,
            "message": self.message,
            "warnings": list(self.warnings),
            "derived_from": self.derived_from,
        }


def _replace_funding(conventions: RiskConventions, funding: str) -> RiskConventions:
    """A conventions copy carrying the what-if funding policy.

    `dataclasses.replace` rather than mutation, because `slots=True` means there
    is no `__dict__` to edit and a frozen dataclass should not be edited anyway.
    """
    import dataclasses

    return dataclasses.replace(conventions, what_if_funding=funding)
