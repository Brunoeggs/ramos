"""Bad-bar detection and repair.

Modelled on the real defects found in UW's NVDA history. The tests that matter most
are the negative ones: a genuine crash must survive, because silently erasing real
market moves would be a worse failure than reporting a bad print.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from ramos.marketdata.anomalies import (
    find_bad_bars,
    find_leading_outlier,
    find_spike_reversals,
    repair_bars,
)
from ramos.marketdata.returns import cumulative_return
from ramos.marketdata.types import AdjustmentBasis, PriceBar
from ramos.marketdata.returns import build_return_series


def _bars(closes: list[float], start: date = date(2007, 1, 3)) -> list[PriceBar]:
    out = []
    day = start
    for close in closes:
        while day.weekday() >= 5:
            day += timedelta(days=1)
        out.append(PriceBar(day=day, open=close, high=close, low=close, close=close, volume=1e6))
        day += timedelta(days=1)
    return out


# ----------------------------------------------------------- spike reversal


def test_spike_reversal_detected():
    """The NVDA 2014-09-01/02 pattern: x10 then back down."""
    bars = _bars([10.0, 10.1, 100.0, 10.2, 10.3])
    found = find_spike_reversals(bars)
    assert len(found) == 1
    assert found[0].index == 2
    assert found[0].kind == "spike_reversal"


def test_downward_spike_reversal_detected():
    bars = _bars([10.0, 10.1, 1.0, 10.2, 10.3])
    found = find_spike_reversals(bars)
    assert len(found) == 1
    assert found[0].index == 2


def test_genuine_crash_is_preserved():
    """A large move that is NOT reversed must survive untouched."""
    bars = _bars([10.0, 10.1, 5.0, 5.05, 4.9])
    assert find_spike_reversals(bars) == []


def test_sustained_rally_is_preserved():
    """Two large moves in the SAME direction are a trend, not a bad print."""
    bars = _bars([10.0, 16.0, 26.0, 27.0])
    assert find_spike_reversals(bars) == []


def test_partial_recovery_is_not_a_reversal():
    """If the price does not return near its start, we do not condemn the bar."""
    bars = _bars([10.0, 10.0, 20.0, 15.0, 15.2])
    assert find_spike_reversals(bars) == []


def test_moderate_wobble_ignored():
    bars = _bars([100.0, 100.0, 108.0, 100.0, 100.0])
    assert find_spike_reversals(bars) == []


# ---------------------------------------------------------- leading outlier


def test_leading_outlier_detected():
    """The NVDA first-bar defect: 6.1683 followed by a stable ~0.60 level."""
    closes = [6.1683] + [0.60 + 0.001 * (i % 5) for i in range(20)]
    found = find_leading_outlier(_bars(closes))
    assert len(found) == 1
    assert found[0].index == 0
    assert found[0].kind == "leading_outlier"


def test_normal_first_bar_kept():
    closes = [0.61] + [0.60 + 0.001 * (i % 5) for i in range(20)]
    assert find_leading_outlier(_bars(closes)) == []


def test_leading_outlier_not_flagged_when_series_is_wild():
    """If the following window is itself volatile, we cannot blame the first bar."""
    closes = [6.0] + [1.0, 9.0, 2.0, 8.0, 3.0, 7.0] * 4
    assert find_leading_outlier(_bars(closes)) == []


def test_leading_outlier_needs_enough_history():
    assert find_leading_outlier(_bars([6.0, 0.6, 0.6])) == []


# ------------------------------------------------------------------ repair


def test_repair_removes_bad_bars_and_reports_them():
    closes = [6.1683] + [0.60] * 20 + [60.0, 0.61, 0.62]
    bars = _bars(closes)
    repaired, anomalies = repair_bars(bars)
    assert len(anomalies) == 2
    assert {a.kind for a in anomalies} == {"leading_outlier", "spike_reversal"}
    assert len(repaired) == len(bars) - 2


def test_repair_is_a_no_op_on_clean_data():
    bars = _bars([10.0, 10.1, 10.2, 10.15, 10.3] * 6)
    repaired, anomalies = repair_bars(bars)
    assert anomalies == []
    assert len(repaired) == len(bars)


def test_repair_restores_a_realistic_cagr():
    """The point of the whole module.

    A bogus leading bar 10x too high multiplies cumulative return by ~0.1. With the
    bar removed, the series reflects the real path.
    """
    good = [1.0 * (1.0004**i) for i in range(500)]
    corrupted = [good[0] * 10.0] + good

    bad_series = build_return_series(
        "BAD", _bars(corrupted), [], AdjustmentBasis.PRICE_RETURN, AdjustmentBasis.PRICE_RETURN
    )
    repaired_bars, anomalies = repair_bars(_bars(corrupted))
    good_series = build_return_series(
        "GOOD", repaired_bars, [], AdjustmentBasis.PRICE_RETURN, AdjustmentBasis.PRICE_RETURN
    )

    assert len(anomalies) == 1
    corrupted_total = cumulative_return(bad_series.returns)
    repaired_total = cumulative_return(good_series.returns)
    # The corrupted series understates the truth by roughly a factor of ten.
    assert corrupted_total < 0
    assert repaired_total == pytest.approx(good[-1] / good[0] - 1.0, rel=1e-6)


def test_find_bad_bars_is_ordered():
    closes = [6.1683] + [0.60] * 20 + [60.0, 0.61, 0.62]
    found = find_bad_bars(_bars(closes))
    assert [a.index for a in found] == sorted(a.index for a in found)
