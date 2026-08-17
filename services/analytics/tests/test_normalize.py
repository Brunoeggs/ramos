"""Session filtering and return construction.

The session filter is the highest-risk line in the data layer (finding 01): consuming
raw rows yields ~3 bars per day and silently corrupts every downstream statistic.
"""

from __future__ import annotations

from datetime import date

import pytest

from ramos.marketdata.normalize import (
    detect_price_discontinuities,
    parse_day,
    parse_float,
    regular_session_bars,
    simple_returns,
)

# Shaped exactly like the live payload, including out-of-order sessions.
RAW_ROWS = [
    {"close": "332.16", "high": "337.3", "low": "330", "open": "334.28", "date": "2026-07-17", "volume": 1185973, "market_time": "pr"},
    {"close": "333.6889", "high": "334.34", "low": "333.4", "open": "333.74", "date": "2026-07-17", "volume": 11061804, "market_time": "po"},
    {"close": "333.74", "high": "334.99", "low": "329.0006", "open": "331.98", "date": "2026-07-17", "volume": 63407060, "market_time": "r"},
    {"close": "333.14", "high": "335", "low": "331.27", "open": "334.33", "date": "2026-07-20", "volume": 1206995, "market_time": "pr"},
    {"close": "326", "high": "327.2", "low": "325.3", "open": "326.59", "date": "2026-07-20", "volume": 9814270, "market_time": "po"},
    {"close": "326.59", "high": "333.71", "low": "323.68", "open": "333.505", "date": "2026-07-20", "volume": 53468009, "market_time": "r"},
]


def test_only_regular_session_bars_survive():
    bars = regular_session_bars(RAW_ROWS)
    assert len(bars) == 2, "one bar per date, regular session only"
    assert [b.day for b in bars] == [date(2026, 7, 17), date(2026, 7, 20)]
    # The regular-session closes, not the pre/post ones.
    assert bars[0].close == pytest.approx(333.74)
    assert bars[1].close == pytest.approx(326.59)


def test_bars_are_sorted_regardless_of_input_order():
    shuffled = list(reversed(RAW_ROWS))
    bars = regular_session_bars(shuffled)
    assert [b.day for b in bars] == sorted(b.day for b in bars)


def test_duplicate_dates_collapse():
    rows = RAW_ROWS + [dict(RAW_ROWS[2])]
    assert len(regular_session_bars(rows)) == 2


def test_non_positive_and_malformed_closes_dropped():
    rows = [
        {"close": "0", "date": "2026-01-05", "market_time": "r"},
        {"close": "-5", "date": "2026-01-06", "market_time": "r"},
        {"close": "abc", "date": "2026-01-07", "market_time": "r"},
        {"close": None, "date": "2026-01-08", "market_time": "r"},
        {"close": "10", "date": "not-a-date", "market_time": "r"},
        {"close": "10.5", "date": "2026-01-09", "market_time": "r"},
    ]
    bars = regular_session_bars(rows)
    assert [b.day for b in bars] == [date(2026, 1, 9)]


def test_empty_input():
    assert regular_session_bars([]) == []


def test_parse_float_handles_vendor_nulls():
    assert parse_float("None") is None
    assert parse_float("") is None
    assert parse_float("null") is None
    assert parse_float("3.5") == 3.5
    assert parse_float(4) == 4.0


def test_parse_day_accepts_timestamps():
    assert parse_day("2026-07-17") == date(2026, 7, 17)
    assert parse_day("2026-07-17T22:35:01.597085Z") == date(2026, 7, 17)


def test_simple_returns_are_one_shorter():
    days = [date(2026, 1, i) for i in (5, 6, 7)]
    closes = [100.0, 110.0, 99.0]
    out_days, rets = simple_returns(days, closes)
    assert out_days == days[1:]
    assert rets == pytest.approx([0.10, -0.10])


def test_discontinuity_detection_flags_unhandled_split():
    days = [date(2026, 1, i) for i in (5, 6, 7)]
    closes = [1000.0, 100.0, 101.0]  # looks like an unadjusted 10:1
    breaks = detect_price_discontinuities(days, closes)
    assert len(breaks) == 1
    assert breaks[0][0] == date(2026, 1, 6)
