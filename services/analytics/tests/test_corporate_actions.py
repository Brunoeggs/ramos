"""Splits and dividend basis conversion.

Vendor dividend amounts are quoted in their own era's share basis. AAPL reports 3.29
for 2014-05-08; with a 7:1 (2014) and 4:1 (2020) split since, the amount usable
against today's split-adjusted prices is 3.29/28 = 0.1175. Getting this wrong
overstates historical yields by up to 28x.
"""

from __future__ import annotations

from datetime import date

import pytest

from ramos.marketdata.corporate_actions import (
    cumulative_split_factor,
    dividends_by_ex_date,
    parse_dividends,
    parse_splits,
    trailing_dividend_yield,
)

# Real AAPL splits as returned by the API.
AAPL_SPLIT_ROWS = [
    {"effective_date": "2020-08-31", "split_factor": 4.0},
    {"effective_date": "2014-06-09", "split_factor": 7.0},
    {"effective_date": "2005-02-28", "split_factor": 2.0},
    {"effective_date": "2000-06-21", "split_factor": 2.0},
]


def test_splits_parsed_and_sorted_ascending():
    splits = parse_splits(AAPL_SPLIT_ROWS)
    assert [s.effective_date.year for s in splits] == [2000, 2005, 2014, 2020]


def test_cumulative_split_factor_counts_only_later_splits():
    splits = parse_splits(AAPL_SPLIT_ROWS)
    # After every split: no adjustment.
    assert cumulative_split_factor(splits, date(2026, 1, 2)) == pytest.approx(1.0)
    # Between the 2014 and 2020 splits: only the 4:1 remains ahead.
    assert cumulative_split_factor(splits, date(2015, 1, 2)) == pytest.approx(4.0)
    # Before the 2014 split: 7 * 4.
    assert cumulative_split_factor(splits, date(2014, 5, 8)) == pytest.approx(28.0)
    # Before all four: 2 * 2 * 7 * 4.
    assert cumulative_split_factor(splits, date(1999, 1, 4)) == pytest.approx(112.0)


def test_split_boundary_is_exclusive_on_effective_date():
    """A price ON the effective date is already post-split."""
    splits = parse_splits([{"effective_date": "2020-08-31", "split_factor": 4.0}])
    assert cumulative_split_factor(splits, date(2020, 8, 31)) == pytest.approx(1.0)
    assert cumulative_split_factor(splits, date(2020, 8, 30)) == pytest.approx(4.0)


def test_dividend_amounts_restated_to_current_basis():
    splits = parse_splits(AAPL_SPLIT_ROWS)
    divs = parse_dividends([{"amount": 3.29, "ex_date": "2014-05-08"}], splits)
    assert len(divs) == 1
    assert divs[0].amount == pytest.approx(3.29)
    assert divs[0].amount_on_current_basis == pytest.approx(3.29 / 28.0)


def test_zero_and_null_dividends_dropped():
    rows = [
        {"amount": 0.0, "ex_date": "2022-12-23"},  # vendor emits these
        {"amount": None, "ex_date": "2022-11-04"},
        {"amount": 0.23, "ex_date": "2022-11-04"},
        {"amount": 0.25, "ex_date": "None"},
    ]
    divs = parse_dividends(rows, [])
    assert [d.ex_date for d in divs] == [date(2022, 11, 4)]


def test_same_ex_date_distributions_are_summed():
    """A regular and a special distribution can share an ex-date."""
    rows = [
        {"amount": 0.25, "ex_date": "2024-05-10"},
        {"amount": 1.00, "ex_date": "2024-05-10"},
    ]
    divs = parse_dividends(rows, [])
    by_date = dividends_by_ex_date(divs)
    assert by_date[date(2024, 5, 10)] == pytest.approx(1.25)


def test_trailing_yield():
    rows = [
        {"amount": 0.25, "ex_date": "2026-02-09"},
        {"amount": 0.25, "ex_date": "2026-05-11"},
        {"amount": 0.50, "ex_date": "2020-05-11"},  # outside lookback
    ]
    divs = parse_dividends(rows, [])
    y = trailing_dividend_yield(divs, as_of=date(2026, 8, 17), price=100.0)
    assert y == pytest.approx(0.005)
