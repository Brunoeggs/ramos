"""Domain types for portfolio construction.

Pure and immutable, like `marketdata.types`. Nothing here touches the database, the
vendor or the web layer, which is what lets the same functions serve the HTTP API, a
future web app and an agent calling the engine directly.

One convention worth stating loudly, because getting it wrong is silent and expensive:

    **weights are fractions, not percentages.** 0.25, never 25.

Percent is a presentation unit and is converted at the edges (`parse.py` on the way in,
the API and UI on the way out). Every internal calculation, and the `target_weight`
column, is a fraction, so weights compose directly with return series without a stray
factor of 100 anywhere in the middle.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date
from enum import Enum


class ConstructionMode(str, Enum):
    """How position sizes are expressed.

    A model carries target weights and is scale-free; an actual portfolio carries share
    quantities and has a real market value. The two need different validation and
    different rebalancing semantics, so the mode travels with the portfolio.
    """

    WEIGHT_MODEL = "weight_model"
    POSITION_ACTUAL = "position_actual"


class RebalancePolicy(str, Enum):
    """Mirrors the `pf_rebalance` check constraint.

    Not cosmetic: a model portfolio has no return series until this is known, because
    holding weights constant versus letting them drift changes ten-year results by
    percentage points.
    """

    NONE = "none"
    MONTHLY = "monthly"
    QUARTERLY = "quarterly"
    ANNUAL = "annual"
    THRESHOLD = "threshold"


class Side(str, Enum):
    LONG = "long"
    SHORT = "short"


class PortfolioStatus(str, Enum):
    """Where a portfolio is in its own life. Phase 9.

    Mirrors the `pf_status` check constraint, the way `RebalancePolicy` mirrors
    `pf_rebalance`. It lives here rather than as string literals at the three call
    sites that need it — `db.portfolios.create_portfolio`, `db.portfolios.set_status`
    and the Models screen — because every other status axis in this codebase
    (`MetricStatus`, `ScoreStatus`, `RiskStatus`, `ScenarioStatus`) is an enum, and
    the one left as a bare literal in three places is the one that drifts.

    **Orthogonal to `is_archived`.** Archived answers "is this retired"; this
    answers "is this in use yet". A model can be a retired draft, and collapsing
    the two would make that unrepresentable.
    """

    #: Being shaped. Excluded from Active, and what the browser builder creates.
    DRAFT = "draft"
    #: In use. The column default, so nothing that predates Phase 9 moved.
    ACTIVE = "active"


class Severity(str, Enum):
    """Whether an issue blocks saving, or merely needs saying."""

    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


@dataclass(frozen=True, slots=True)
class Holding:
    """One line of a portfolio.

    Carries either a target weight or a quantity depending on the construction mode;
    the `pos_has_size` constraint enforces that at least one is present.
    """

    ticker: str
    target_weight: float | None = None
    quantity: float | None = None
    cost_basis_per_share: float | None = None
    entry_date: date | None = None
    side: Side = Side.LONG
    asset_class_override: str | None = None
    notes: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "ticker", self.ticker.strip().upper())

    @property
    def signed_weight(self) -> float | None:
        """Target weight with the short sign applied.

        Shorts are stored as a positive size plus a side, because "sell 5%" is how the
        instruction is given. Everything downstream wants the signed number.
        """
        if self.target_weight is None:
            return None
        return -self.target_weight if self.side is Side.SHORT else self.target_weight

    @property
    def signed_quantity(self) -> float | None:
        if self.quantity is None:
            return None
        return -self.quantity if self.side is Side.SHORT else self.quantity


@dataclass(frozen=True, slots=True)
class SecurityFacts:
    """What the engine knows about a ticker when validating or valuing a draft.

    Passed in rather than looked up, so validation stays pure and testable. `known`
    distinguishes "not in our database" from "in the database with no price yet" — the
    first is a typo, the second is an ingestion gap, and they need different messages.
    """

    ticker: str
    known: bool = False
    security_id: str | None = None
    name: str | None = None
    sector: str | None = None
    asset_type: str | None = None
    price: float | None = None
    price_day: date | None = None
    first_day: date | None = None
    last_day: date | None = None
    ipo_date: date | None = None
    adjustment_basis: str | None = None

    @property
    def history_floor(self) -> date | None:
        """Earliest day this security can contribute to a common window.

        The later of its IPO and its first stored bar. Using the first bar alone trusts
        whatever the vendor happened to return; using the IPO alone claims history we
        have not actually stored.
        """
        days = [d for d in (self.ipo_date, self.first_day) if d is not None]
        return max(days) if days else None


@dataclass(frozen=True, slots=True)
class PortfolioDraft:
    """An unsaved portfolio. The unit of validation.

    Deliberately separate from the persisted row: a draft can be invalid, half-typed and
    contain unknown tickers, which is exactly the state a builder screen is in most of
    the time.
    """

    name: str
    holdings: tuple[Holding, ...] = ()
    construction_mode: ConstructionMode = ConstructionMode.WEIGHT_MODEL
    rebalance_policy: RebalancePolicy = RebalancePolicy.QUARTERLY
    rebalance_threshold_bps: int | None = None
    cash: float = 0.0
    #: Explicit USD cash, as a fraction of the book. **Not a holding and not a
    #: ticker** -- see `portfolio.cash` for why cash is structural here. `None`
    #: means the manager has stated no cash, which is a different thing from a
    #: stated 0.0, and only a weight model can carry one: a share-quantity book
    #: states its cash in dollars on `cash` above.
    cash_weight: float | None = None
    base_currency: str = "USD"
    description: str | None = None
    benchmark_ticker: str | None = None
    tags: tuple[str, ...] = ()

    def with_holdings(self, holdings: tuple[Holding, ...]) -> PortfolioDraft:
        return replace(self, holdings=holdings)

    @property
    def tickers(self) -> tuple[str, ...]:
        return tuple(h.ticker for h in self.holdings)

    @property
    def has_cash(self) -> bool:
        """Whether the manager has stated an explicit cash position."""
        return self.cash_weight is not None

    @property
    def security_budget(self) -> float:
        """The share of the book the securities are to fill.

        `1 - cash` for a book with explicit cash, 1.0 otherwise. This is what
        normalising and equal-weighting size against, so stating cash does not
        have to be re-stated every time the securities are resized.
        """
        return 1.0 - (self.cash_weight or 0.0)


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    """A single problem with a draft.

    `code` is the stable machine identifier; `message` is what a person reads. Both
    exist because the UI needs one and the API contract needs the other, and deriving
    either from the other has always gone badly.
    """

    code: str
    severity: Severity
    message: str
    ticker: str | None = None
    field: str | None = None

    @property
    def blocks_save(self) -> bool:
        return self.severity is Severity.ERROR


@dataclass(frozen=True, slots=True)
class ValidationResult:
    issues: tuple[ValidationIssue, ...] = ()
    weight_total: float = 0.0
    #: The window every holding can actually cover, if one exists.
    common_start: date | None = None
    common_end: date | None = None

    @property
    def is_valid(self) -> bool:
        """Warnings never block. A portfolio with a short common window or a
        quarantined security is a real portfolio the user may still want to save."""
        return not any(i.blocks_save for i in self.issues)

    @property
    def errors(self) -> tuple[ValidationIssue, ...]:
        return tuple(i for i in self.issues if i.severity is Severity.ERROR)

    @property
    def warnings(self) -> tuple[ValidationIssue, ...]:
        return tuple(i for i in self.issues if i.severity is Severity.WARNING)

    def for_ticker(self, ticker: str) -> tuple[ValidationIssue, ...]:
        return tuple(i for i in self.issues if i.ticker == ticker.upper())


@dataclass(frozen=True, slots=True)
class ValuedHolding:
    """A holding joined to market data and resolved to a weight.

    This is what a holdings table renders and what the analytics core will consume. The
    weight is always populated: for a model it is the target, for an actual portfolio it
    is derived from market value.
    """

    holding: Holding
    facts: SecurityFacts
    weight: float = 0.0
    market_value: float | None = None
    quantity: float | None = None

    @property
    def ticker(self) -> str:
        return self.holding.ticker

    @property
    def is_short(self) -> bool:
        return self.holding.side is Side.SHORT


@dataclass(frozen=True, slots=True)
class PortfolioView:
    """A fully resolved portfolio: holdings, weights, exposure and window.

    The single object the UI and the API both render, so the two can never disagree
    about what a portfolio contains.
    """

    draft: PortfolioDraft
    holdings: tuple[ValuedHolding, ...] = ()
    validation: ValidationResult = field(default_factory=ValidationResult)
    total_value: float | None = None
    cash_weight: float = 0.0

    @property
    def gross_exposure(self) -> float:
        return sum(abs(h.weight) for h in self.holdings)

    @property
    def net_exposure(self) -> float:
        return sum(h.weight for h in self.holdings)

    @property
    def long_count(self) -> int:
        return sum(1 for h in self.holdings if not h.is_short)

    @property
    def short_count(self) -> int:
        return sum(1 for h in self.holdings if h.is_short)
