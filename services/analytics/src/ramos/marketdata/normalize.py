"""Normalization of raw vendor rows into clean, validated series.

This module exists because of finding 01: `/api/stock/{t}/ohlc/1d` returns up to
three rows per calendar date (pre-market, regular, post-market). Consuming the raw
payload yields ~3 bars per day in mixed order and silently corrupts every downstream
statistic — returns, volatility, beta, drawdown — without raising anything.

The session filter is implemented once, here, and everything else consumes the result.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from datetime import date, datetime

from .types import PriceBar, Session

log = logging.getLogger(__name__)


def parse_day(value: object) -> date:
    """Parse a vendor date, which may be 'YYYY-MM-DD' or an ISO timestamp."""
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    text = str(value).strip()
    if not text:
        raise ValueError("empty date")
    return date.fromisoformat(text[:10])


def parse_float(value: object) -> float | None:
    """Vendor numerics arrive as strings, sometimes 'None' or ''."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text or text.lower() in {"none", "null", "nan"}:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def regular_session_bars(rows: Iterable[dict]) -> list[PriceBar]:
    """Extract regular-session daily bars, sorted ascending and de-duplicated.

    Filtering `market_time == 'r'` is the single most important line in the data
    layer. Rows missing a close, or with a non-positive close, are dropped — a zero
    close would produce an infinite return.
    """
    by_day: dict[date, PriceBar] = {}
    skipped_session = 0
    skipped_bad = 0

    for row in rows:
        if row.get("market_time") != Session.REGULAR.value:
            skipped_session += 1
            continue

        close = parse_float(row.get("close"))
        if close is None or close <= 0:
            skipped_bad += 1
            continue

        try:
            day = parse_day(row.get("date"))
        except ValueError:
            skipped_bad += 1
            continue

        open_ = parse_float(row.get("open")) or close
        high = parse_float(row.get("high")) or close
        low = parse_float(row.get("low")) or close
        volume = parse_float(row.get("volume")) or 0.0

        # Later duplicates for the same day overwrite earlier ones; the vendor
        # occasionally repeats a date across paginated windows.
        by_day[day] = PriceBar(
            day=day, open=open_, high=high, low=low, close=close, volume=volume
        )

    if skipped_bad:
        log.debug("dropped %d malformed bars", skipped_bad)

    return [by_day[d] for d in sorted(by_day)]


def close_series(bars: Sequence[PriceBar]) -> tuple[list[date], list[float]]:
    """Split bars into parallel day and close lists."""
    return [b.day for b in bars], [b.close for b in bars]


def simple_returns(
    days: Sequence[date], closes: Sequence[float]
) -> tuple[list[date], list[float]]:
    """Day-over-day simple returns. Result is one element shorter than the input.

    Simple (not log) returns are used throughout because portfolio aggregation is a
    weighted sum of simple returns; log returns do not aggregate linearly across
    positions. Log returns are used only where compounding math requires them.
    """
    out_days: list[date] = []
    out_rets: list[float] = []
    for i in range(1, len(closes)):
        prev = closes[i - 1]
        if prev <= 0:
            continue
        out_days.append(days[i])
        out_rets.append(closes[i] / prev - 1.0)
    return out_days, out_rets


def detect_price_discontinuities(
    days: Sequence[date], closes: Sequence[float], threshold: float = 0.35
) -> list[tuple[date, float]]:
    """Flag single-day moves beyond `threshold`.

    An unhandled split shows up as a ~-50%/-90% one-day move. Real moves of this size
    do occur, so this is a *flag* for the data-quality surface, never an auto-repair:
    silently "fixing" a genuine crash would be worse than reporting it.
    """
    out: list[tuple[date, float]] = []
    for i in range(1, len(closes)):
        prev = closes[i - 1]
        if prev <= 0:
            continue
        change = closes[i] / prev - 1.0
        if abs(change) >= threshold:
            out.append((days[i], change))
    return out
