"""Tax transition cost: what the sells in a blotter would realize.

The data reality first, because it decides everything else. This database holds
**no cost basis at all** — zero of eight positions carry
`position.cost_basis_per_share`, zero carry `entry_date`, and the `tax_lot` table
is empty. So the honest answer for the portfolios that exist today is
`DATA_UNAVAILABLE`, with the reason stated and the missing requirements listed
one by one.

The computation is nevertheless implemented and tested, for two reasons. Both
fields are real, user-entered columns that have shipped since Phase 0 — a person
who enters a basis should get a number. And an unavailable state whose code path
has never run is an unavailable state that will produce a crash the first time
someone fills the fields in.

What is refused, permanently:

* **A basis inferred from price history.** §39 names it and it is the single most
  tempting shortcut here — the inception close of the analysis window is sitting
  right there, and using it would produce a confident gain figure for a position
  bought last week at twice the price. It is not implemented, and there is no
  argument that reaches from the data to it.
* **A tax amount.** A rate needs an account tax status, a jurisdiction and a
  filing status. None of the three exists anywhere in this schema, so this module
  reports *gain exposure* — short-term, long-term, realized loss, net — and holds
  no rate, no bracket and no dollar of tax. §40 prefers exactly that split, and a
  reader who wants the tax applies their own rate to a number whose derivation
  they can see.
* **Assumed lots.** No synthesised open date, no average holding period, no
  first-in-first-out over a lot set nobody supplied.

Lot selection, where lots do exist, is **highest-cost-first**. Stated because it
is a choice: HIFO minimises the realized gain, which is what a transition analysis
is normally used to bound, and any other rule would produce a different number
from the same data. It is not presented as the only possible answer.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date

from ramos.deliverables.types import (
    LotSource,
    TaxLine,
    TaxStatus,
    TaxTransitionEstimate,
)

#: The long-term holding period in the United States. Named, not buried: it is a
#: jurisdictional fact, and a book held in another jurisdiction would need a
#: different number rather than a different interpretation of this one.
LONG_TERM_DAYS = 366


@dataclass(frozen=True, slots=True)
class Lot:
    """One parcel with a known acquisition. Never constructed by this module."""

    quantity: float
    cost_basis_per_share: float
    open_date: date | None
    source: LotSource
    long_term_flag: bool | None = None


@dataclass(frozen=True, slots=True)
class Sale:
    """One sell from a transition, in shares at a price."""

    ticker: str
    quantity: float
    price: float


def estimate(
    sales: Sequence[Sale],
    lots: Mapping[str, Sequence[Lot]],
    *,
    as_of: date | None = None,
) -> TaxTransitionEstimate:
    """Taxable gain from a set of sells, against the lots that actually exist.

    `sales` carries positive quantities: the caller has already decided what is
    being sold. A cover of a short position is not a taxable sale of a long lot
    and must not be passed here; `pipeline.transition` filters on the trade
    intent rather than on the sign, because the sign alone cannot tell a sale
    from a cover.
    """
    total_sell = math.fsum(abs(s.quantity) * s.price for s in sales)

    requirements = {
        "cost_basis": any(lots.get(s.ticker) for s in sales),
        "acquisition_date": any(
            lot.open_date is not None or lot.long_term_flag is not None
            for s in sales
            for lot in lots.get(s.ticker, ())
        ),
        "account_tax_status": False,
        "tax_rates": False,
        "jurisdiction": False,
    }

    if not sales:
        return TaxTransitionEstimate(
            status=TaxStatus.NO_SALES,
            reason="This transition sells nothing, so it realizes nothing.",
            requirements=requirements,
            total_sell_notional=total_sell,
        )

    if not requirements["cost_basis"]:
        return TaxTransitionEstimate(
            status=TaxStatus.DATA_UNAVAILABLE,
            reason=(
                "No cost basis is recorded for anything this transition sells, so "
                "there is no taxable gain to compute. A basis is a fact about a "
                "purchase; it cannot be recovered from price history, and using "
                "an inception price in its place would produce a confident number "
                "about a trade that never happened."
            ),
            requirements=requirements,
            total_sell_notional=total_sell,
        )

    lines: list[TaxLine] = []
    covered = 0.0

    for sale in sales:
        available = list(lots.get(sale.ticker, ()))
        if not available:
            continue
        # Highest cost basis first: minimises the realized gain, which is the
        # bound a transition analysis is usually asked for. Stated in the note on
        # every line so the choice travels with the number.
        available.sort(key=lambda lot: -lot.cost_basis_per_share)

        remaining = abs(sale.quantity)
        for lot in available:
            if remaining <= 0.0:
                break
            take = min(remaining, abs(lot.quantity))
            if take <= 0.0:
                continue
            remaining -= take

            proceeds = take * sale.price
            basis = take * lot.cost_basis_per_share
            long_term, days = _term(lot, as_of)
            lines.append(
                TaxLine(
                    ticker=sale.ticker,
                    quantity_sold=take,
                    price=sale.price,
                    proceeds=proceeds,
                    cost_basis=basis,
                    gain=proceeds - basis,
                    long_term=long_term,
                    source=lot.source,
                    holding_days=days,
                    note=(
                        "Highest-cost lot first."
                        if lot.source is LotSource.TAX_LOT
                        else "Position-level basis: one implied lot for the whole "
                        "position, as entered."
                    ),
                )
            )
            covered += proceeds

        if remaining > 0.0:
            # Selling more than the recorded lots account for. The uncovered part
            # is left out of the gain rather than assigned a basis of zero, which
            # would report the entire proceeds as gain.
            lines.append(
                TaxLine(
                    ticker=sale.ticker,
                    quantity_sold=remaining,
                    price=sale.price,
                    proceeds=remaining * sale.price,
                    cost_basis=0.0,
                    gain=0.0,
                    long_term=None,
                    source=LotSource.POSITION_BASIS,
                    note=(
                        "No lot covers these shares. Excluded from the gain rather "
                        "than assigned a zero basis, which would report the whole "
                        "proceeds as profit."
                    ),
                )
            )

    if not lines:
        return TaxTransitionEstimate(
            status=TaxStatus.DATA_UNAVAILABLE,
            reason="No lot could be matched to anything this transition sells.",
            requirements=requirements,
            total_sell_notional=total_sell,
        )

    status = (
        TaxStatus.AVAILABLE
        if total_sell <= 0.0 or covered >= total_sell * 0.999
        else TaxStatus.PARTIAL
    )

    return TaxTransitionEstimate(
        status=status,
        reason=(
            ""
            if status is TaxStatus.AVAILABLE
            else "Some sold shares have no recorded basis and are excluded from the "
            "gain, so the figure is a floor rather than a total."
        ),
        lines=tuple(lines),
        requirements=requirements,
        covered_sell_notional=covered,
        total_sell_notional=total_sell,
    )


def _term(lot: Lot, as_of: date | None) -> tuple[bool | None, int | None]:
    """Long-term or short-term, from a date if there is one.

    `tax_lot.is_long_term` is a stored boolean and is trusted when present,
    because whoever recorded the lot knew something this module does not. Failing
    that, the holding period is measured. Failing both, the term is None — never
    a default to short-term, which would overstate the tax on a position held for
    a decade, and never to long-term, which would understate it.
    """
    if lot.long_term_flag is not None:
        return bool(lot.long_term_flag), None
    if lot.open_date is None or as_of is None:
        return None, None
    days = (as_of - lot.open_date).days
    return days >= LONG_TERM_DAYS, days
