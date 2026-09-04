"""Option contracts, Greeks and their units. Pure and I/O-free.

Two things in this module are the whole of Phase 8's options work, and both are
the kind of detail that is wrong silently.

**A contract is not a share.** One SPY call is a claim on a hundred shares, so its
market value is `contracts × multiplier × price` and never `quantity × price`.
Phase 1's `position_value` is the second of those, which is correct for every
instrument the system held until now and off by a factor of a hundred for this
one. `OptionPosition` therefore carries its own multiplier and computes its own
value; it does not reuse the equity path.

**A Greek has units, and the vendor's are not the textbook's.** Verified against
the live API and cross-checked against Black-Scholes before anything was built on
them (the working is in the methodology):

| Greek | Vendor unit | Verified by |
|---|---|---|
| delta | per share, per $1 of underlying | put-call parity: Δc − Δp = 1.001–1.010 across strikes |
| gamma | per share, per $1² | matches BS Γ at the quoted IV |
| vega  | per share, per **1 percentage point** (0.01) of IV | ratio to BS vega-per-1.00 is 99.0–99.8 at 30/58/93 DTE |
| theta | per share, per **calendar day** | ratio to BS theta-per-year is 1.05 after dividing by 365 |

Vega is the dangerous one: quoted per 0.01 of volatility rather than per 1.00, so
a portfolio vega aggregated without noticing is out by a hundred. `GreekUnits`
records the convention on every set, and `PortfolioGreeks` states it on screen, so
the number a reader sees carries the unit it is in.

**A missing Greek is missing.** There is no zero anywhere in this module standing
in for one, and `GreekSet.available` says which of the five are present. A vega
that is absent contributes nothing to a total *and removes that position from the
total's coverage*, which is a different statement from contributing zero.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from enum import Enum
from typing import Any

#: Shares per contract for a standard US listed equity option. Not a universal
#: constant — adjusted contracts after a split or a special dividend carry
#: something else, and index options differ — so it is a field on the contract
#: with this as the default, never a literal in an arithmetic expression.
STANDARD_MULTIPLIER = 100.0


class OptionRight(str, Enum):
    CALL = "call"
    PUT = "put"

    @property
    def letter(self) -> str:
        return "C" if self is OptionRight.CALL else "P"

    @property
    def label(self) -> str:
        return self.value.capitalize()


class GreekSource(str, Enum):
    """Where a Greek came from. Vendor and computed values are never mixed (§57)."""

    VENDOR = "vendor"
    COMPUTED = "computed"

    @property
    def label(self) -> str:
        return {
            GreekSource.VENDOR: "Published by the data provider",
            GreekSource.COMPUTED: "Computed here",
        }[self]


class OptionStatus(str, Enum):
    """Whether a position's figures can be used, and why not when they cannot."""

    OK = "ok"
    NO_QUOTE = "no_quote"
    NO_GREEKS = "no_greeks"
    EXPIRED = "expired"
    STALE = "stale"
    UNKNOWN_CONTRACT = "unknown_contract"

    @property
    def is_ok(self) -> bool:
        return self is OptionStatus.OK

    @property
    def label(self) -> str:
        return {
            OptionStatus.OK: "Priced",
            OptionStatus.NO_QUOTE: "No quote",
            OptionStatus.NO_GREEKS: "No Greeks published",
            OptionStatus.EXPIRED: "Expired",
            OptionStatus.STALE: "Quote is stale",
            OptionStatus.UNKNOWN_CONTRACT: "Contract not found",
        }[self]


@dataclass(frozen=True, slots=True)
class GreekUnits:
    """The convention a `GreekSet` is quoted in. Travels with every set.

    Exists so that a total can state its own unit rather than relying on whoever
    reads it to remember. The defaults are the vendor's, verified.
    """

    delta: str = "per share, per $1 of underlying"
    gamma: str = "per share, per $1 of underlying, squared"
    vega: str = "per share, per 1 percentage point of implied volatility"
    theta: str = "per share, per calendar day"
    rho: str = "per share, per 1 percentage point of interest rate"

    #: What a per-share vega must be multiplied by to express it per 1.00 of vol.
    #: Recorded rather than applied: converting silently is how a chart ends up
    #: with the right shape and the wrong axis.
    vega_per_unit_vol: float = 100.0


VENDOR_UNITS = GreekUnits()


@dataclass(frozen=True, slots=True)
class GreekSet:
    """Per-share Greeks for one contract. Any of them may be absent."""

    delta: float | None = None
    gamma: float | None = None
    theta: float | None = None
    vega: float | None = None
    rho: float | None = None
    implied_volatility: float | None = None
    source: GreekSource = GreekSource.VENDOR
    units: GreekUnits = VENDOR_UNITS
    as_of: Any = None

    @property
    def available(self) -> tuple[str, ...]:
        return tuple(
            name
            for name in ("delta", "gamma", "theta", "vega", "rho")
            if getattr(self, name) is not None
        )

    @property
    def missing(self) -> tuple[str, ...]:
        return tuple(
            name
            for name in ("delta", "gamma", "theta", "vega", "rho")
            if getattr(self, name) is None
        )

    @property
    def has_any(self) -> bool:
        return bool(self.available)

    def as_dict(self) -> dict[str, Any]:
        return {
            "delta": self.delta,
            "gamma": self.gamma,
            "theta": self.theta,
            "vega": self.vega,
            "rho": self.rho,
            "implied_volatility": self.implied_volatility,
            "source": self.source.value,
            "missing": list(self.missing),
        }


@dataclass(frozen=True, slots=True)
class OptionContract:
    """One listed contract. Identity is the OCC symbol."""

    symbol: str
    underlying: str
    expiry: date
    strike: float
    right: OptionRight
    multiplier: float = STANDARD_MULTIPLIER

    def days_to_expiry(self, as_of: date) -> int:
        return (self.expiry - as_of).days

    def is_expired(self, as_of: date) -> bool:
        # Expiry day itself is still live: a contract expiring today can be traded
        # today. Treating it as expired writes off a position that still has value.
        return self.expiry < as_of

    @property
    def label(self) -> str:
        return (
            f"{self.underlying} {self.expiry.isoformat()} "
            f"{self.strike:g} {self.right.letter}"
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "underlying": self.underlying,
            "expiry": self.expiry.isoformat(),
            "strike": self.strike,
            "right": self.right.value,
            "multiplier": self.multiplier,
        }


@dataclass(frozen=True, slots=True)
class OptionPosition:
    """A held contract: how many, at what price, with which Greeks.

    `contracts` is **signed**. A written call is negative, and every quantity
    derived from it inherits that sign — market value, delta, gamma, vega and
    theta. A short call has negative delta and *positive* theta, which is the whole
    economic point of writing one, and taking a magnitude anywhere in this file
    would report a covered call as a second long position.
    """

    contract: OptionContract
    contracts: float
    mark: float | None = None
    greeks: GreekSet = GreekSet()
    underlying_price: float | None = None
    status: OptionStatus = OptionStatus.OK
    quote_age_days: int | None = None

    @property
    def is_short(self) -> bool:
        return self.contracts < 0

    @property
    def shares_controlled(self) -> float:
        """Signed share equivalent: `contracts × multiplier`.

        The number every per-share Greek is scaled by, and the reason a portfolio
        Greek is not a sum of the vendor's columns.
        """
        return self.contracts * self.contract.multiplier

    @property
    def market_value(self) -> float | None:
        """`contracts × multiplier × price`, signed. Never underlying notional (§59).

        A short put on SPY at a 700 strike is a liability of a few thousand
        dollars, not a position of seventy thousand. Notional exposure is a
        separate quantity and is reported separately.
        """
        if self.mark is None:
            return None
        return self.shares_controlled * self.mark

    @property
    def notional(self) -> float | None:
        """`shares controlled × strike`. Exposure, deliberately not value (§59)."""
        return self.shares_controlled * self.contract.strike

    @property
    def delta_equivalent(self) -> float | None:
        """Share-equivalent exposure: `delta × contracts × multiplier`.

        What the position behaves like *for a small move* in the underlying, and
        no more than that. A hundred delta-equivalent shares of a far
        out-of-the-money call does not behave like a hundred shares over any move
        large enough to matter, which is what gamma measures and why it is
        reported beside this rather than folded into it.
        """
        if self.greeks.delta is None:
            return None
        return self.greeks.delta * self.shares_controlled

    @property
    def delta_notional(self) -> float | None:
        """Delta-equivalent exposure in currency, at the underlying's price."""
        equivalent = self.delta_equivalent
        if equivalent is None or self.underlying_price is None:
            return None
        return equivalent * self.underlying_price

    def scaled(self, greek: str) -> float | None:
        """One position-level Greek: the per-share figure times shares controlled."""
        value = getattr(self.greeks, greek, None)
        if value is None:
            return None
        return value * self.shares_controlled

    def as_dict(self) -> dict[str, Any]:
        return {
            "contract": self.contract.as_dict(),
            "contracts": self.contracts,
            "short": self.is_short,
            "mark": self.mark,
            "market_value": self.market_value,
            "notional": self.notional,
            "underlying_price": self.underlying_price,
            "delta_equivalent": self.delta_equivalent,
            "delta_notional": self.delta_notional,
            "position_greeks": {
                name: self.scaled(name)
                for name in ("delta", "gamma", "theta", "vega", "rho")
            },
            "greeks": self.greeks.as_dict(),
            "status": self.status.value,
            "status_label": self.status.label,
            "quote_age_days": self.quote_age_days,
        }


@dataclass(frozen=True, slots=True)
class GreekTotal:
    """One aggregated Greek, with the coverage behind it.

    `covered` and `total` are the point. A portfolio delta computed from six of
    eight positions is not a portfolio delta, and a number that does not carry its
    own coverage gets read as though it were.
    """

    name: str
    value: float | None
    covered: int
    total: int
    unit: str

    @property
    def is_complete(self) -> bool:
        return self.covered == self.total and self.total > 0

    @property
    def coverage(self) -> float | None:
        return self.covered / self.total if self.total else None

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "value": self.value,
            "covered": self.covered,
            "total": self.total,
            "coverage": self.coverage,
            "complete": self.is_complete,
            "unit": self.unit,
        }


@dataclass(frozen=True, slots=True)
class PortfolioGreeks:
    """Aggregated exposure across every option position in one book."""

    totals: tuple[GreekTotal, ...] = ()
    positions: tuple[OptionPosition, ...] = ()
    market_value: float | None = None
    delta_notional: float | None = None
    underlyings: tuple[str, ...] = ()
    excluded: tuple[dict[str, str], ...] = ()
    findings: tuple[dict[str, str], ...] = ()
    as_of: Any = None

    def total(self, name: str) -> GreekTotal | None:
        for entry in self.totals:
            if entry.name == name:
                return entry
        return None

    @property
    def is_complete(self) -> bool:
        return bool(self.totals) and all(t.is_complete for t in self.totals)

    def as_dict(self) -> dict[str, Any]:
        return {
            "totals": [t.as_dict() for t in self.totals],
            "positions": [p.as_dict() for p in self.positions],
            "market_value": self.market_value,
            "delta_notional": self.delta_notional,
            "underlyings": list(self.underlyings),
            "excluded": [dict(e) for e in self.excluded],
            "findings": [dict(f) for f in self.findings],
            "complete": self.is_complete,
        }


def finite(value: Any) -> float | None:
    """Coerce to a float, or `None`. Never a zero, never a NaN.

    The same rule as every other engine here: `Metric.of` refuses non-finite
    values, the payloads sanitise themselves, and Starlette encodes with
    `allow_nan=False` — so one escapee is a bare 500 rather than a wrong number.
    A vendor field that arrives as `"NaN"`, `""` or `null` becomes absent.
    """
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None
