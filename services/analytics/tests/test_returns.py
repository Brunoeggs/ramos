"""Return-series construction, including the double-count guard.

The central property: building a total-return series from a price-only source must
recover the same total return as the equivalent already-adjusted source. If the two
paths disagree, one of them is wrong.
"""

from __future__ import annotations

from datetime import date

import pytest

from ramos.marketdata.returns import (
    QuarantinedSeriesError,
    build_return_series,
    cumulative_return,
    growth_of_one,
)
from ramos.marketdata.types import AdjustmentBasis, Dividend, PriceBar
from tests.synthetic import build_price_only, build_total_return, make_price_path


def test_price_only_source_gets_dividends_added():
    days = [date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7)]
    bars = [
        PriceBar(day=days[0], open=100, high=100, low=100, close=100.0, volume=1),
        PriceBar(day=days[1], open=99, high=99, low=99, close=99.0, volume=1),
        PriceBar(day=days[2], open=99, high=99, low=99, close=99.0, volume=1),
    ]
    divs = [Dividend(ex_date=days[1], amount=1.0, amount_on_current_basis=1.0)]

    series = build_return_series(
        "TEST", bars, divs, AdjustmentBasis.PRICE_RETURN, AdjustmentBasis.TOTAL_RETURN
    )
    # (99 + 1) / 100 - 1 == 0, not -1%.
    assert series.returns[0] == pytest.approx(0.0)
    assert series.dividends_applied
    assert series.basis is AdjustmentBasis.TOTAL_RETURN


def test_total_return_source_is_left_alone():
    """Adding dividends to an already-adjusted series would double-count."""
    days = [date(2026, 1, 5), date(2026, 1, 6)]
    bars = [
        PriceBar(day=days[0], open=100, high=100, low=100, close=100.0, volume=1),
        PriceBar(day=days[1], open=99, high=99, low=99, close=99.0, volume=1),
    ]
    divs = [Dividend(ex_date=days[1], amount=1.0, amount_on_current_basis=1.0)]

    series = build_return_series(
        "TEST", bars, divs, AdjustmentBasis.TOTAL_RETURN, AdjustmentBasis.TOTAL_RETURN
    )
    assert series.returns[0] == pytest.approx(-0.01)
    assert not series.dividends_applied
    assert "source_already_total_return" in series.flags


def test_unknown_basis_is_refused_by_default():
    days, prices = make_price_path(n=100)
    bars, divs = build_price_only(days, prices)
    with pytest.raises(QuarantinedSeriesError):
        build_return_series(
            "TEST", bars, divs, AdjustmentBasis.UNKNOWN, AdjustmentBasis.TOTAL_RETURN
        )


def test_unknown_basis_can_be_downgraded_explicitly():
    days, prices = make_price_path(n=100)
    bars, divs = build_price_only(days, prices)
    series = build_return_series(
        "TEST",
        bars,
        divs,
        AdjustmentBasis.UNKNOWN,
        AdjustmentBasis.TOTAL_RETURN,
        allow_unknown_basis=True,
    )
    assert series.basis is AdjustmentBasis.PRICE_RETURN
    assert "unknown_basis_downgraded_to_price_return" in series.flags


def test_price_return_target_ignores_dividends():
    days, prices = make_price_path(n=400)
    bars, divs = build_price_only(days, prices, annual_yield=0.04)
    series = build_return_series(
        "TEST", bars, divs, AdjustmentBasis.PRICE_RETURN, AdjustmentBasis.PRICE_RETURN
    )
    assert not series.dividends_applied


def test_both_construction_paths_agree_on_total_return():
    """The key equivalence.

    Path A: a price-only series with dividends added back.
    Path B: an already-back-adjusted series used as-is.
    Both describe the same security, so total return must match closely.
    """
    days, prices = make_price_path(n=1500, start=date(2015, 1, 2))

    po_bars, po_divs = build_price_only(days, prices, annual_yield=0.03)
    a = build_return_series(
        "A", po_bars, po_divs, AdjustmentBasis.PRICE_RETURN, AdjustmentBasis.TOTAL_RETURN
    )

    tr_bars, tr_divs = build_total_return(days, prices, annual_yield=0.03)
    b = build_return_series(
        "B", tr_bars, tr_divs, AdjustmentBasis.TOTAL_RETURN, AdjustmentBasis.TOTAL_RETURN
    )

    ra, rb = cumulative_return(a.returns), cumulative_return(b.returns)
    # Small residual from cent-rounding in the synthetic price path.
    assert ra == pytest.approx(rb, rel=0.02)


def test_total_return_exceeds_price_return_for_a_payer():
    days, prices = make_price_path(n=1500)
    bars, divs = build_price_only(days, prices, annual_yield=0.03)
    tr = build_return_series("T", bars, divs, AdjustmentBasis.PRICE_RETURN, AdjustmentBasis.TOTAL_RETURN)
    pr = build_return_series("P", bars, divs, AdjustmentBasis.PRICE_RETURN, AdjustmentBasis.PRICE_RETURN)
    assert cumulative_return(tr.returns) > cumulative_return(pr.returns)


def test_cumulative_return_and_growth_agree():
    rets = [0.10, -0.05, 0.02]
    assert growth_of_one(rets)[-1] == pytest.approx(1.0 + cumulative_return(rets))


def test_cumulative_return_is_multiplicative_not_additive():
    assert cumulative_return([0.5, 0.5]) == pytest.approx(1.25)


def test_insufficient_history_returns_empty_series():
    bars = [PriceBar(day=date(2026, 1, 5), open=1, high=1, low=1, close=1.0, volume=1)]
    series = build_return_series("T", bars, [], AdjustmentBasis.PRICE_RETURN)
    assert len(series) == 0
    assert "insufficient_history" in series.flags
