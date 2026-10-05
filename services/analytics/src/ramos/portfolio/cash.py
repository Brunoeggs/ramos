"""What cash is, and the unit a stored cash figure is expressed in.

**USD cash has no ticker, and that is the whole point of this module.**

The first version of this feature identified cash by a reserved ticker, `CASH`.
That is categorically wrong: `CASH` is Pathward Financial, listed on NASDAQ. A
reserved-ticker design silently converts a genuine equity position into cash,
drops its `position` row on save, and reinterprets an already-stored Pathward
holding as cash the next time the book is read. Renaming the sentinel to `$CASH`
would not fix it -- it would only move the collision somewhere less likely, and
leave the application still asking "what is this holding called?" when the
question it actually needs answered is "what kind of thing is this holding?".

So cash is **structural**. It is a field on the draft, `PortfolioDraft.cash_weight`,
and it is not a `Holding` at all. Nothing about it is a ticker, so:

- a user typing `CASH` into the builder, the JSON API or the text import gets
  Pathward Financial, resolved and priced through the ordinary security path;
- cash can never reach `security` resolution, a vendor, a price loader, a
  covariance matrix, the scenario coverage test or the Strategies universe,
  because it is not in `holdings` and every one of those reads `holdings`;
- and no consumer needs a cash branch to be safe, because there is nothing in
  the list it iterates to branch on.

The arithmetic this rests on is the one every engine already performs. Downstream
of the holdings table, `analytics.series` reads ``1 - sum(w)`` as cash and
`risk`, `scenarios` and `optimize` each carry the ``cash_weight`` that falls out
of it. Holding the securities at 80% is therefore *already* a 20%-cash book to
every engine. This feature does not add a cash engine; it lets a portfolio
manager state that 20% explicitly, so the builder can name it, total it and
validate it instead of leaving it as an unexplained shortfall.

Two things this release deliberately does not do. Cash earns **nothing** -- no
Fed Funds, no SOFR, no bill yield -- so its return, volatility and beta are 0.
And those zeros are *measurements*, not missing values: cash is the one asset
whose figures are known rather than absent, which is why it must never travel a
path that treats an absence as a zero.
"""

from __future__ import annotations

import math
from enum import Enum

#: What a person reads. There is no ticker to show, because there is no ticker.
CASH_LABEL = "USD Cash"

#: Cash does not move, in any window, under any scenario, in this release.
CASH_RETURN = 0.0
CASH_VOLATILITY = 0.0
CASH_BETA = 0.0


class CashUnit(str, Enum):
    """The unit a stored `cash_position.amount` is expressed in.

    **Persisted, never inferred.** The same column carries both a weight fraction
    (a weight model states cash as a share of the book) and a currency amount (a
    share-quantity book states it in dollars), and the two are not separable by
    looking at the number: `0.10` is a plausible 10% and a plausible ten cents,
    and `10000` is a plausible $10,000 that must never be read as 1,000,000%.

    Nor can the unit be inferred from the portfolio's construction mode, which
    was the first design and is unsafe for a specific reason:
    `update_portfolio_meta` rewrites `construction_mode` on `portfolio`, which
    governs **every** version at once. Flipping a book's sizing would silently
    re-interpret the cash figure of every historical version it has -- changing
    what a stored version means long after it was written, which is exactly the
    guarantee `portfolio_version` exists to provide.

    So the unit is written beside the amount, once, by whoever wrote the amount,
    and is read back verbatim.
    """

    #: A fraction of net asset value: 0.20 is 20% of the book.
    WEIGHT = "weight"
    #: An amount in the version's base currency: 10000 is ten thousand dollars.
    CURRENCY = "currency"


#: What a row written before migration 019 means.
#:
#: Deterministic rather than guessed, and provable from the code rather than from
#: the data: `save_version` was the only writer of `cash_position` in the entire
#: codebase, and it wrote `draft.cash` -- which is a currency amount, added
#: directly to market value by `weights.portfolio_value`. There has never been a
#: path that wrote a weight into that column, so every pre-019 row is CURRENCY.
#:
#: This is the backfill, and it is the reason no magnitude test appears anywhere
#: in this feature. `amount <= 1 therefore a weight` would be a guess that reads
#: a fifty-cent cash balance as a 50% cash allocation.
LEGACY_CASH_UNIT = CashUnit.CURRENCY


def is_valid_cash_weight(value: float | None) -> bool:
    """Whether a cash weight is a share of a portfolio.

    A negative cash weight is borrowing, which this release does not model. A
    weight above 1.0 leaves the securities a negative budget, and scaling a long
    book by a negative number writes negative weights onto long holdings -- a
    silently inverted portfolio rather than a refusal.
    """
    return (
        value is not None
        and math.isfinite(value)
        and 0.0 <= value <= 1.0
    )
