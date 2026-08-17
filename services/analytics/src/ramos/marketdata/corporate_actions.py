"""Splits and dividends.

The important subtlety: vendor dividend amounts are quoted in the share basis of
their own era (AAPL reports 3.29 for 2014-05-08, pre-7:1-split), while the price
series is split-adjusted to today's basis. Comparing the two directly overstates
historical yields by the cumulative split factor — for AAPL 2014, by 28x.

Everything here converts to a single consistent basis: today's shares.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import date

from .normalize import parse_day, parse_float
from .types import Dividend, Split


def parse_splits(rows: Iterable[dict]) -> list[Split]:
    """Parse split records, newest last."""
    out: list[Split] = []
    for row in rows:
        factor = parse_float(row.get("split_factor"))
        raw_date = row.get("effective_date")
        if factor is None or factor <= 0 or not raw_date:
            continue
        try:
            eff = parse_day(raw_date)
        except ValueError:
            continue
        out.append(Split(effective_date=eff, factor=factor))
    return sorted(out, key=lambda s: s.effective_date)


def cumulative_split_factor(splits: Sequence[Split], on: date) -> float:
    """Product of split factors effective strictly after `on`.

    A price or dividend quoted on `on` is divided by this to move it onto today's
    share basis. For a date after every split this is 1.0.
    """
    factor = 1.0
    for split in splits:
        if split.effective_date > on:
            factor *= split.factor
    return factor


def parse_dividends(rows: Iterable[dict], splits: Sequence[Split] = ()) -> list[Dividend]:
    """Parse dividends and restate amounts onto today's share basis.

    Zero and unparseable amounts are dropped: the vendor emits `amount: 0.0` rows
    (e.g. AAPL 2022-12-23) which are not real distributions.
    """
    out: list[Dividend] = []
    for row in rows:
        amount = parse_float(row.get("amount"))
        raw_ex = row.get("ex_date")
        if amount is None or amount <= 0 or not raw_ex:
            continue
        try:
            ex_date = parse_day(raw_ex)
        except ValueError:
            continue

        factor = cumulative_split_factor(splits, ex_date)
        out.append(
            Dividend(
                ex_date=ex_date,
                amount=amount,
                amount_on_current_basis=amount / factor if factor else amount,
                payment_date=_maybe_day(row.get("payment_date")),
                record_date=_maybe_day(row.get("record_date")),
            )
        )
    return sorted(out, key=lambda d: d.ex_date)


def _maybe_day(value: object) -> date | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text or text.lower() in {"none", "null"}:
        return None
    try:
        return parse_day(text)
    except ValueError:
        return None


def dividends_by_ex_date(dividends: Iterable[Dividend]) -> dict[date, float]:
    """Total distribution per ex-date on today's share basis.

    Summed rather than overwritten: a security can have a regular and a special
    distribution sharing one ex-date.
    """
    out: dict[date, float] = {}
    for div in dividends:
        amount = div.amount_on_current_basis
        if amount is None:
            amount = div.amount
        out[div.ex_date] = out.get(div.ex_date, 0.0) + amount
    return out


def trailing_dividend_yield(
    dividends: Sequence[Dividend], as_of: date, price: float, lookback_days: int = 365
) -> float | None:
    """Trailing 12-month dividend yield on today's share basis."""
    if price <= 0:
        return None
    cutoff = as_of.toordinal() - lookback_days
    total = 0.0
    for div in dividends:
        if cutoff <= div.ex_date.toordinal() <= as_of.toordinal():
            total += div.amount_on_current_basis or div.amount
    return total / price if total else 0.0
