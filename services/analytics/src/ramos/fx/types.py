"""Currencies, rates and conversion. Pure and I/O-free.

**The quote convention, once, for the whole system:**

    rate(BASE, QUOTE, day) = units of QUOTE per ONE unit of BASE

So `rate(EUR, USD) = 1.09` means one euro buys 1.09 dollars. Converting an amount
*from* EUR *to* USD multiplies; the other direction divides. There is no second
stored row for the inverse pair, because two rows that ought to be reciprocals are
two rows that can disagree, and the day they do, one screen quietly disagrees with
another (§65).

Every module that touches a rate reads `QUOTE_CONVENTION` from here rather than
deciding for itself. An inverted rate is the worst error available in this file:
it produces a number of plausible size, in the right currency, and wrong — a
€100,000 position reported as $91,743 instead of $109,000 looks entirely
reasonable and is out by 19%.

**A missing rate is missing.** `Conversion` carries a status, and the status for an
absent rate is `NO_RATE` — never a rate of 1.0, never the last known rate carried
forward across a gap, never the nearest available day silently substituted. A
default of 1.0 is the specific failure §55 names, and it is worse than an error
because it is exactly right for the USD-only book that most testing is done on.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from enum import Enum
from typing import Any

#: The system's reporting currency when nothing else is said. A default, and a
#: recorded one: migration 005 writes it onto every existing row rather than
#: leaving it implied.
DEFAULT_CURRENCY = "USD"

#: Stated in one place so every screen and document can quote it verbatim.
QUOTE_CONVENTION = (
    "A rate is the number of units of the quote currency that one unit of the base "
    "currency buys. EUR/USD = 1.09 means one euro buys 1.09 dollars."
)

#: How far a rate may be carried forward, in calendar days.
#:
#: Zero. Not "a small number" — zero. Currency and equity calendars differ, so a
#: holiday in one market genuinely has no rate, and the temptation to fill it is
#: exactly the temptation §55 warns about. A day with no rate is a day the
#: portfolio's base-currency return is unavailable, and the coverage figure says
#: how many such days there were.
MAX_CARRY_FORWARD_DAYS = 0


class ConversionStatus(str, Enum):
    OK = "ok"
    #: Same currency both sides. The identity, and it is exact.
    IDENTITY = "identity"
    NO_RATE = "no_rate"
    UNKNOWN_CURRENCY = "unknown_currency"

    @property
    def is_ok(self) -> bool:
        return self in (ConversionStatus.OK, ConversionStatus.IDENTITY)

    @property
    def label(self) -> str:
        return {
            ConversionStatus.OK: "Converted",
            ConversionStatus.IDENTITY: "Already in this currency",
            ConversionStatus.NO_RATE: "No exchange rate for that day",
            ConversionStatus.UNKNOWN_CURRENCY: "Unknown currency",
        }[self]


def normalize(code: str | None) -> str | None:
    """A three-letter ISO code, upper-cased, or `None`.

    Refuses anything that is not three letters rather than accepting it as a
    label. `"US Dollars"` is not a currency code, and storing it as one produces a
    pair that will never match a rate.
    """
    if not code:
        return None
    cleaned = str(code).strip().upper()
    return cleaned if len(cleaned) == 3 and cleaned.isalpha() else None


@dataclass(frozen=True, slots=True)
class Conversion:
    """One conversion, and whether it happened."""

    amount: float | None
    rate: float | None
    status: ConversionStatus
    base: str = ""
    quote: str = ""
    day: date | None = None

    @property
    def is_ok(self) -> bool:
        return self.status.is_ok and self.amount is not None

    def as_dict(self) -> dict[str, Any]:
        return {
            "amount": self.amount,
            "rate": self.rate,
            "status": self.status.value,
            "base": self.base,
            "quote": self.quote,
            "day": self.day.isoformat() if self.day else None,
        }


UNAVAILABLE = Conversion(None, None, ConversionStatus.NO_RATE)


@dataclass(frozen=True, slots=True)
class FxSeries:
    """A dated rate series for one ordered pair, in the canonical direction.

    Immutable, and sorted at construction so lookup is a bisect. The pair is part
    of the object rather than a parameter, which is what stops a EUR/USD series
    from being used to convert GBP.
    """

    base: str
    quote: str
    days: tuple[date, ...]
    rates: tuple[float, ...]
    source: str = "manual"

    def __post_init__(self) -> None:
        if len(self.days) != len(self.rates):
            raise ValueError("an FX series needs one rate per day")
        if self.base == self.quote:
            raise ValueError("a currency does not have a rate against itself")

    @classmethod
    def of(
        cls, base: str, quote: str, observations: Mapping[date, float], *, source: str = "manual"
    ) -> FxSeries:
        ordered = sorted(
            (d, r)
            for d, r in observations.items()
            if r is not None and math.isfinite(r) and r > 0
        )
        return cls(
            base=base,
            quote=quote,
            days=tuple(d for d, _ in ordered),
            rates=tuple(float(r) for _, r in ordered),
            source=source,
        )

    @property
    def pair(self) -> str:
        return f"{self.base}/{self.quote}"

    def rate_on(self, day: date) -> float | None:
        """The rate for exactly that day, or `None`.

        Exact, not nearest. `MAX_CARRY_FORWARD_DAYS` is zero and this is where that
        decision takes effect: a day the market did not trade has no rate, and
        borrowing yesterday's is an invented observation that then propagates into
        a return.
        """
        index = bisect_right(self.days, day) - 1
        if index < 0:
            return None
        found = self.days[index]
        if found == day:
            return self.rates[index]
        if MAX_CARRY_FORWARD_DAYS and (day - found).days <= MAX_CARRY_FORWARD_DAYS:
            return self.rates[index]
        return None

    def returns(self, days: Sequence[date]) -> tuple[list[float | None], int]:
        """Period-over-period FX returns across `days`, and how many are missing.

        `None` for any day whose rate — or whose predecessor's — is absent.

        **`previous` is reset by a gap, not carried across it.** The first version
        left it holding the last rate it had seen, so a day with no observation
        produced `None` (correctly) and then the *next* day divided by the rate
        from before the gap — reporting a two-day currency move as a one-day
        return. That inflates the apparent day-over-day FX volatility, and since
        this series feeds `base_currency_returns` and from there the covariance the
        risk model estimates, a calendar mismatch between the equity and FX markets
        would have quietly raised a portfolio's modeled risk.

        It is also the module's own no-carry-forward rule: `rate_on` refuses to
        borrow yesterday's rate, and this function was borrowing it one level up.
        """
        out: list[float | None] = []
        missing = 0
        previous: float | None = None
        for day in days:
            current = self.rate_on(day)
            if current is None:
                out.append(None)
                missing += 1
                previous = None  # a gap breaks the chain rather than bridging it
                continue
            if previous is None or previous <= 0:
                # No usable predecessor: the first requested day, or the day after
                # a gap. There is no one-day return to report.
                out.append(None)
            else:
                out.append(current / previous - 1.0)
            previous = current
        return out, missing

    @property
    def span(self) -> tuple[date, date] | None:
        return (self.days[0], self.days[-1]) if self.days else None

    def as_dict(self) -> dict[str, Any]:
        return {
            "pair": self.pair,
            "base": self.base,
            "quote": self.quote,
            "observations": len(self.days),
            "first": self.days[0].isoformat() if self.days else None,
            "last": self.days[-1].isoformat() if self.days else None,
            "source": self.source,
        }


@dataclass(frozen=True, slots=True)
class FxBook:
    """Every rate series available, and the conversions they permit.

    Holds series in the canonical direction only. A request for the inverse is
    served by dividing, which is why there is one stored row per pair and no way
    for a pair to disagree with itself.
    """

    series: Mapping[tuple[str, str], FxSeries]

    def find(self, base: str, quote: str) -> tuple[FxSeries, bool] | None:
        """The series for a pair, and whether it must be inverted."""
        direct = self.series.get((base, quote))
        if direct is not None:
            return direct, False
        inverse = self.series.get((quote, base))
        if inverse is not None:
            return inverse, True
        return None

    def rate(self, base: str, quote: str, day: date) -> float | None:
        if base == quote:
            return 1.0
        found = self.find(base, quote)
        if found is None:
            return None
        series, inverted = found
        raw = series.rate_on(day)
        if raw is None or raw <= 0:
            return None
        return 1.0 / raw if inverted else raw

    @property
    def pairs(self) -> tuple[str, ...]:
        return tuple(sorted(s.pair for s in self.series.values()))


EMPTY_BOOK = FxBook({})


@dataclass(frozen=True, slots=True)
class CurrencyStamp:
    """What a currency-aware result assumed. Stamped on every payload that converts.

    Present even for a USD-only book, where every field reads USD and the
    conversion count is zero — because "no conversion happened" is a fact worth
    recording, and a stamp that appears only when something interesting happened is
    a stamp nobody trusts.
    """

    base_currency: str = DEFAULT_CURRENCY
    security_currencies: tuple[str, ...] = (DEFAULT_CURRENCY,)
    fx_source: str = "none"
    quote_convention: str = QUOTE_CONVENTION
    missing_policy: str = (
        "A day with no rate is unavailable. No rate is carried forward, no rate "
        "defaults to 1.0, and no nearest day is substituted."
    )
    conversion_timing: str = (
        "Rates are applied on the same day as the price they convert, so a "
        "position's base-currency value and its local value describe the same "
        "moment."
    )
    converted_days: int = 0
    missing_days: int = 0

    @property
    def is_single_currency(self) -> bool:
        return set(self.security_currencies) <= {self.base_currency}

    def as_dict(self) -> dict[str, Any]:
        return {
            "base_currency": self.base_currency,
            "security_currencies": list(self.security_currencies),
            "fx_source": self.fx_source,
            "quote_convention": self.quote_convention,
            "missing_policy": self.missing_policy,
            "conversion_timing": self.conversion_timing,
            "converted_days": self.converted_days,
            "missing_days": self.missing_days,
            "single_currency": self.is_single_currency,
        }
