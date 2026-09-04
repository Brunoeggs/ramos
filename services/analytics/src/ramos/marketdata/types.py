"""Domain types for market data.

Deliberately plain and immutable. The analytics core consumes these and never the
vendor's raw dictionaries, so a vendor schema change can only break one module.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from enum import Enum


class Session(str, Enum):
    """Trading session. Finding 01: daily candles arrive one row per session."""

    PRE = "pr"
    REGULAR = "r"
    POST = "po"


class AdjustmentBasis(str, Enum):
    """What a price series already accounts for.

    UW is inconsistent across tickers (finding 02), so this is *classified* per
    security rather than assumed, and carried alongside every series.
    """

    #: Split-adjusted, dividends NOT reflected. Add dividends for total return.
    PRICE_RETURN = "price_return"
    #: Split-adjusted and dividend-adjusted. Already total return; adding would double-count.
    TOTAL_RETURN = "total_return"
    #: Could not be established with confidence. Quarantined from total-return analytics.
    UNKNOWN = "unknown"

    @property
    def is_actionable(self) -> bool:
        """Whether a series on this basis can be turned into returns at all.

        The one definition of "usable basis" in this system, lifted from
        `AdjustmentClassification` (which now delegates to it) so that the three
        places that need it cannot drift apart: `marketdata.returns`, which raises
        `QuarantinedSeriesError` for a basis that is not actionable;
        `analytics.engine`, which refuses a portfolio holding such a security; and
        `db.refresh.with_usable_basis`, which decides whether a refresh may try the
        classification again.

        That last one is why this is on the enum rather than only on the
        classification. The set of bases a refresh treats as settled has to be the
        exact complement of the set Phase 2 quarantines, or a security ends up in
        the gap between them -- either blocked forever with no retry, or
        re-classified every refresh despite a perfectly good answer on record.
        Deriving both from here makes the two impossible to state differently.
        """
        return self is not AdjustmentBasis.UNKNOWN


class Confidence(str, Enum):
    HIGH = "high"
    MODERATE = "moderate"
    LOW = "low"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class PriceBar:
    """One regular-session daily bar."""

    day: date
    open: float
    high: float
    low: float
    close: float
    volume: float
    session: Session = Session.REGULAR


@dataclass(frozen=True, slots=True)
class Split:
    effective_date: date
    factor: float


@dataclass(frozen=True, slots=True)
class Dividend:
    """A cash distribution.

    `amount` is as reported by the vendor: in the share basis of its own era, i.e.
    NOT split-adjusted. `amount_on_current_basis` is the value usable against a
    split-adjusted price series.
    """

    ex_date: date
    amount: float
    amount_on_current_basis: float | None = None
    payment_date: date | None = None
    record_date: date | None = None


@dataclass(frozen=True, slots=True)
class AdjustmentClassification:
    """Result of classifying a series' adjustment basis (see reconcile.py)."""

    basis: AdjustmentBasis
    confidence: Confidence
    events_used: int
    mean_dividend_yield: float
    observed_shift: float
    z_if_price_return: float
    z_if_total_return: float
    annualized_yield_impact: float
    notes: tuple[str, ...] = ()

    @property
    def is_actionable(self) -> bool:
        # Delegated, not repeated. Confidence is deliberately not consulted: the
        # classifier resolves the immaterial-yield case to `price_return` at
        # `Confidence.LOW` on purpose, and that is a decision, not a non-answer.
        return self.basis.is_actionable


@dataclass(frozen=True, slots=True)
class ReturnSeries:
    """An aligned daily return series with its provenance attached.

    The basis and flags travel *with* the numbers so downstream code cannot
    accidentally mix a price-return series into a total-return comparison.
    """

    ticker: str
    days: tuple[date, ...]
    returns: tuple[float, ...]
    basis: AdjustmentBasis
    source_basis: AdjustmentBasis
    dividends_applied: bool
    flags: tuple[str, ...] = field(default=())

    def __post_init__(self) -> None:
        if len(self.days) != len(self.returns):
            raise ValueError("days and returns must be the same length")

    def __len__(self) -> int:
        return len(self.returns)

    @property
    def start(self) -> date | None:
        return self.days[0] if self.days else None

    @property
    def end(self) -> date | None:
        return self.days[-1] if self.days else None
