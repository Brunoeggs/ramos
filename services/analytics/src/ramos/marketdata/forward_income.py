"""The indicated forward dividend, from distributions a company has declared.

Pure and I/O-free. This exists because a statement on the Stats screen was wrong.
It read "the provider publishes paid dividends, not declared forward rates", and
the provider does publish declared forward rates: `/api/companies/{t}/dividends`
returns rows carrying a `declaration_date`, an `ex_date` in the future and an
amount. Measured on 2026-08-25, KO had declared 0.53 for an ex-date of 2026-09-15
and MCK had declared 0.94 against the 0.82 it last paid -- a raise, which is
information no trailing figure contains.

**`declaration_date` is the vendor's own discriminator, and Ramos does not store
it.** `marketdata.corporate_actions.parse_dividends` reads `ex_date`, `amount`,
`payment_date` and `record_date`, and drops it. So the test applied here is *"the
ex-date is in the future"*, which is a proxy: it holds because the vendor's
dividend history endpoint publishes a future row only once the payment has been
announced. If that ever stops being true -- if the vendor begins publishing a
*projected* schedule under the same shape -- this module would annualise a
projection and call it declared, and nothing here could tell. Storing
`declaration_date` is the fix and it needs a migration; until then this is the
one assumption in the module that rests on the vendor's behaviour rather than on
its data.

**What that does and does not license.**

A declared amount is a fact. An *annual* rate is not: no company declares one. The
market convention called an indicated annual dividend is the declared payment
multiplied by the payment frequency, and that multiplication is a model -- it
assumes the schedule continues and the amount holds. So the result is carried as
modeled evidence and labelled *indicated*, never as a measurement and never simply
as "forward yield".

Three refusals keep it honest:

- **No declared future payment, no figure.** The last payment received is not a
  forward rate; annualising it would be exactly the extrapolation this module
  exists to avoid. A security with nothing declared is uncovered, not zero.
- **No unambiguous frequency, no figure.** The frequency comes from the count of
  payments in the trailing year and only where that count names a real schedule.
  Four is quarterly; three is a quarterly payer with a gap in the window and five
  is four regulars plus a special, and neither is a schedule. `FREQUENCIES` holds
  the ones that are.
- **A special distribution is not a rate.** A payment far larger than the
  security's own recent regular payments is not part of a schedule and annualising
  it would report a one-off as permanent income.

The coverage this yields is structurally low and that is not a defect to be
engineered away. A quarterly payer has a declared next dividend for roughly the
month before it goes ex, so at any instant most of a book has nothing declared --
eight of thirty securities in this database, two of MODEL 1's twelve holdings. A
portfolio-level figure over a fifth of a book is a figure about a fifth of a book,
so the caller gates on coverage and says what it has.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date

#: Trailing-year payment counts that name a real schedule, and the annual
#: multiplier each implies. A count outside this map is not a schedule: three
#: payments is a quarterly payer whose fourth fell outside the window, five is
#: four regulars and a special, and rounding either to the nearest schedule
#: invents a rate.
FREQUENCIES: Mapping[int, int] = {1: 1, 2: 2, 4: 4, 12: 12, 52: 52}

#: How many times the median regular payment an amount may reach before it is
#: treated as a special distribution rather than a scheduled one. COST is the
#: motivating case in this database: its regular quarterly payment is around 1.47
#: and it has declared 7, 10 and 15 in single distributions. Annualising one of
#: those at four times a year would report a book as yielding tens of percent.
SPECIAL_MULTIPLE = 2.0


@dataclass(frozen=True, slots=True)
class Declared:
    """One security's indicated annual dividend, or the reason there is none."""

    ticker: str
    #: The declared per-share amount, and the ex-date it was declared for. Both
    #: come straight from the vendor row; neither is computed.
    amount: float | None
    ex_date: date | None
    #: Payments per year, from the trailing count. `None` when that count names no
    #: schedule -- which withholds the annual figure while leaving the declared
    #: payment itself readable, because the payment is a fact and only the
    #: annualisation is a model.
    per_year: int | None
    annual: float | None
    #: Why there is no annual figure. Empty when there is one.
    refusal: str = ""

    @property
    def available(self) -> bool:
        return self.annual is not None


def _median(values: Sequence[float]) -> float:
    ordered = sorted(values)
    n = len(ordered)
    if not n:
        return 0.0
    mid = n // 2
    return ordered[mid] if n % 2 else (ordered[mid - 1] + ordered[mid]) / 2.0


def indicated_annual(
    ticker: str,
    payments: Sequence[tuple[date, float]],
    *,
    as_of: date,
    trailing_days: int = 365,
) -> Declared:
    """The indicated annual dividend for one security.

    `payments` is every distribution known for the security, past and declared,
    as `(ex_date, amount_per_share)` on one share basis. The split into past and
    future is made here from `as_of` rather than by the caller, so the same
    boundary decides both the declared amount and the trailing count.
    """
    future = sorted((d for d in payments if d[0] > as_of), key=lambda p: p[0])
    if not future:
        return Declared(
            ticker, None, None, None, None,
            refusal=(
                "no distribution has been declared for a future date, and the "
                "payment last received is not a forward rate"
            ),
        )
    ex_date, amount = future[0]
    if not math.isfinite(amount) or amount <= 0.0:
        return Declared(
            ticker, None, ex_date, None, None,
            refusal="the declared amount is not a usable number",
        )

    window_start = date.fromordinal(max(1, as_of.toordinal() - trailing_days))
    trailing = [a for d, a in payments if window_start <= d <= as_of and a > 0.0]
    per_year = FREQUENCIES.get(len(trailing))
    if per_year is None:
        return Declared(
            ticker, amount, ex_date, None, None,
            refusal=(
                f"{len(trailing)} payments in the trailing year name no schedule, "
                "so the declared amount cannot be annualised"
            ),
        )
    if trailing and amount > SPECIAL_MULTIPLE * _median(trailing):
        return Declared(
            ticker, amount, ex_date, per_year, None,
            refusal=(
                "the declared amount is more than twice this security's recent "
                "regular payment, so it reads as a special distribution rather "
                "than a scheduled one"
            ),
        )
    return Declared(ticker, amount, ex_date, per_year, amount * per_year)


@dataclass(frozen=True, slots=True)
class ForwardYield:
    """A book's indicated forward yield, over the part of it that has one."""

    yield_on_price: float | None
    coverage: float
    per_security: Mapping[str, float]
    declared: Mapping[str, Declared]
    uncovered: tuple[str, ...]


def forward_yield(
    weights: Mapping[str, float],
    *,
    declared: Mapping[str, Declared],
    prices: Mapping[str, float],
) -> ForwardYield:
    """Weighted indicated yield, and the share of the book it speaks for.

    Signed weights, like every other income figure in this system: a short
    position pays the dividend rather than receiving it, so its contribution is
    negative. Coverage is measured on **gross** weight, because a long and a short
    that happen to cancel have not covered anything.
    """
    gross = math.fsum(abs(w) for w in weights.values())
    if gross <= 0.0:
        return ForwardYield(None, 0.0, {}, declared, tuple(sorted(weights)))

    contributions: dict[str, float] = {}
    total = 0.0
    covered = 0.0
    uncovered: list[str] = []
    for ticker, weight in weights.items():
        symbol = ticker.upper()
        entry = declared.get(symbol)
        price = prices.get(symbol)
        if entry is None or not entry.available or not price or price <= 0.0:
            uncovered.append(symbol)
            continue
        own = entry.annual / price if entry.annual is not None else None
        if own is None or not math.isfinite(own):
            uncovered.append(symbol)
            continue
        contributions[symbol] = own
        total += weight * own
        covered += abs(weight) / gross
    if not contributions:
        return ForwardYield(None, 0.0, {}, declared, tuple(sorted(uncovered)))
    return ForwardYield(
        yield_on_price=total,
        coverage=covered,
        per_security=contributions,
        declared=declared,
        uncovered=tuple(sorted(uncovered)),
    )
