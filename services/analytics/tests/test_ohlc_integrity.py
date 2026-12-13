"""Internally inconsistent price bars, and onboarding that reports them per ticker.

Pure: no database, no network. The production defect this pins:

    ValueError: bar 2007-03-06 violates the OHLC invariant after rebasing;
    the source bar is malformed

WDC's vendor history carries a 1.323 split record (2025-02-24) the series does not
reflect, so `reconcile_splits` rebases every earlier bar -- and the first rebased
bar that was malformed AT SOURCE (`open 18.15 < low 18.17`) raised a bare
`ValueError` that `onboard_ticker` did not catch. The builder answered HTTP 500.

The invariant was only ever checked on bars that got rebased. MS has a malformed
bar on the same date and ORLY has eight, and both onboarded "cleanly" because no
split touched them: the rule was incomplete, not the rebasing. These fixtures are
shaped from those observed bars rather than from round numbers.
"""

from __future__ import annotations

import math
from datetime import date, timedelta

import pytest

from ramos.marketdata.anomalies import (
    MALFORMED_ALLOWANCE,
    MAX_MALFORMED_SHARE,
    OHLC_INCONSISTENT,
    BarIntegrityError,
    SplitVerdict,
    find_bad_bars,
    ohlc_defect,
    reconcile_splits,
    repair_bars,
)
from ramos.marketdata.types import PriceBar, Split

START = date(2007, 1, 3)


def _bars(closes, start=START):
    """One weekday bar per close, OHLC built around it so the invariant holds."""
    out, day = [], start
    for close in closes:
        while day.weekday() >= 5:
            day += timedelta(days=1)
        out.append(PriceBar(day=day, open=close * 0.999, high=close * 1.002,
                            low=close * 0.998, close=close, volume=1e6))
        day += timedelta(days=1)
    return out


def _with(bars, i, **fields):
    """`bars` with bar `i` replaced by a copy carrying `fields`."""
    b = bars[i]
    out = list(bars)
    out[i] = PriceBar(
        day=b.day,
        open=fields.get("open", b.open),
        high=fields.get("high", b.high),
        low=fields.get("low", b.low),
        close=fields.get("close", b.close),
        volume=b.volume,
    )
    return out


def _wdc_shaped():
    """60 sessions at ~18 on the OLD basis, then 60 at the new one, with an
    unrecorded 1.323 split between them -- and, on the first day, the bar WDC
    actually carries: open 18.15 below a low of 18.17."""
    level = 18.29
    bars = _bars([level] * 60 + [level / 1.323] * 60)
    bars = _with(bars, 0, open=18.15, high=18.45, low=18.17, close=18.29)
    split = Split(effective_date=bars[60].day, factor=1.323)
    return bars, split


# ------------------------------------------------------------ the rule itself

@pytest.mark.parametrize(
    "fields, fragment",
    [
        ({"open": 18.15, "low": 18.17}, "open 18.15 is below low 18.17"),
        ({"open": 62.7457, "high": 62.5718}, "above high"),
        ({"close": 30.0}, "close 30 is above high"),
        ({"close": 10.0}, "close 10 is below low"),
        ({"low": 25.0, "high": 15.0, "open": 20.0, "close": 20.0}, "low 25 is above high 15"),
        ({"low": -1.0}, "not a positive finite price"),
        ({"high": math.inf}, "not a positive finite price"),
        ({"open": math.nan}, "not a positive finite price"),
    ],
)
def test_an_inconsistent_bar_is_named_with_its_reason(fields, fragment):
    bar = _with(_bars([20.0]), 0, **fields)[0]
    assert fragment in (ohlc_defect(bar) or "")


def test_a_consistent_bar_passes_including_at_its_own_extremes():
    # open == low and close == high is a real session (opened at the low, closed
    # at the high), so the comparison must be inclusive.
    bar = PriceBar(day=START, open=10.0, high=12.0, low=10.0, close=12.0, volume=1.0)
    assert ohlc_defect(bar) is None
    flat = PriceBar(day=START, open=5.0, high=5.0, low=5.0, close=5.0, volume=1.0)
    assert ohlc_defect(flat) is None


# --------------------------------------- malformed input BEFORE reconciliation

def test_the_production_crash_is_reproduced_without_the_repair():
    """The counterexample: the reconciler alone, handed WDC's bar, still refuses.
    That refusal is right and stays -- it is the last line of defence -- but it
    is now a TYPED error a caller can report per security."""
    bars, split = _wdc_shaped()
    with pytest.raises(BarIntegrityError, match="2007-01-03.*OHLC invariant") as caught:
        reconcile_splits(bars, [split])
    assert isinstance(caught.value, ValueError)  # every older caller still sees one
    assert caught.value.day == bars[0].day


def test_repair_removes_the_malformed_bar_before_reconciliation_can_see_it():
    bars, split = _wdc_shaped()
    repaired, anomalies = repair_bars(bars)

    assert [a.kind for a in anomalies] == [OHLC_INCONSISTENT]
    assert anomalies[0].day == bars[0].day
    assert "open 18.15 is below low 18.17" in anomalies[0].detail
    assert bars[0].day not in {b.day for b in repaired}

    rebased, checks = reconcile_splits(repaired, [split])
    assert [c.verdict for c in checks] == [SplitVerdict.UNADJUSTED]
    assert all(ohlc_defect(b) is None for b in rebased)


def test_a_malformed_bar_no_split_touches_is_removed_too():
    """MS and ORLY: the bars the old rule never checked because nothing rebased
    them. They used to be persisted as they came."""
    bars = _with(_bars([60.0] * 40), 20, open=59.3413, high=61.437, low=60.0536,
                 close=60.9234)
    repaired, anomalies = repair_bars(bars)
    rebased, checks = reconcile_splits(repaired, [])
    assert [a.index for a in anomalies] == [20]
    assert len(rebased) == 39 and checks == []
    assert all(ohlc_defect(b) is None for b in rebased)


def test_removal_drops_the_whole_bar_and_never_edits_a_price():
    """No clamping, no substituted open, no kept close: every bar that survives is
    byte-for-byte a bar the vendor sent."""
    bars, _ = _wdc_shaped()
    repaired, _ = repair_bars(bars)
    assert set(repaired) <= set(bars)


# ----------------------------------------------- valid split-adjusted history

def test_clean_unadjusted_history_is_rebased_exactly_and_nothing_is_removed():
    level = 18.29
    bars = _bars([level] * 60 + [level / 1.323] * 60)
    split = Split(effective_date=bars[60].day, factor=1.323)

    repaired, anomalies = repair_bars(bars)
    rebased, checks = reconcile_splits(repaired, [split])

    assert anomalies == []
    assert checks[0].verdict is SplitVerdict.UNADJUSTED
    for before, after in zip(bars[:60], rebased[:60]):
        assert after.close == pytest.approx(before.close / 1.323)
        assert after.open == pytest.approx(before.open / 1.323)
    assert rebased[60:] == bars[60:]


def test_clean_already_adjusted_history_is_left_alone():
    bars = _bars([100.0] * 120)
    split = Split(effective_date=bars[60].day, factor=4.0)
    repaired, anomalies = repair_bars(bars)
    rebased, checks = reconcile_splits(repaired, [split])
    assert anomalies == [] and rebased == bars
    assert checks[0].verdict is SplitVerdict.ADJUSTED


def test_repair_then_reconcile_is_idempotent_on_the_same_payload():
    bars, split = _wdc_shaped()
    first = reconcile_splits(repair_bars(bars)[0], [split])
    second = reconcile_splits(repair_bars(bars)[0], [split])
    assert first == second


# -------------------------------------------------- counting, and the ceiling

def test_a_bar_that_is_both_a_spike_and_inconsistent_counts_once():
    closes = [10.0] * 30
    closes[15] = 25.0  # +150% then back: a spike reversal
    bars = _with(_bars(closes), 15, open=9.0, low=24.9, high=25.1)  # and open < low
    found = find_bad_bars(bars)
    assert [(a.index, a.kind) for a in found] == [(15, OHLC_INCONSISTENT)]


def test_a_single_bad_bar_in_a_short_window_is_repaired_not_refused():
    """A one-bar refresh window would otherwise read as 33% malformed."""
    bars = _with(_bars([20.0] * 3), 1, open=19.0, low=19.9)
    repaired, anomalies = repair_bars(bars)
    assert len(repaired) == 2 and len(anomalies) == MALFORMED_ALLOWANCE


def test_widespread_inconsistency_is_refused_rather_than_repaired():
    """Fail closed: past the ceiling, dropping bars is reshaping the series."""
    n = 200
    bad = int(MAX_MALFORMED_SHARE * n) + 1
    bars = _bars([20.0] * n)
    for i in range(0, bad * 5, 5):
        bars = _with(bars, i, open=19.0, low=19.9)
    with pytest.raises(BarIntegrityError, match=f"{bad} of {n} price bars"):
        repair_bars(bars)


def test_the_ceiling_admits_exactly_its_own_share():
    n = 200
    at = int(MAX_MALFORMED_SHARE * n)
    bars = _bars([20.0] * n)
    for i in range(0, at * 5, 5):
        bars = _with(bars, i, open=19.0, low=19.9)
    repaired, anomalies = repair_bars(bars)
    assert len(anomalies) == at and len(repaired) == n - at


# ---------------------------------------- onboarding reports, never crashes

class _NoWrites:
    """A connection that fails the test if anything touches it."""

    def __getattr__(self, name):
        raise AssertionError(f"conn.{name} used: a refused security must write nothing")


def test_onboard_ticker_turns_an_integrity_refusal_into_a_failed_result(monkeypatch):
    from ramos.pipeline import onboard

    def refuse(*a, **k):
        raise BarIntegrityError("12 of 300 price bars are internally inconsistent",
                                day=START)

    monkeypatch.setattr(onboard, "load_security", refuse)
    result = onboard.onboard_ticker(_NoWrites(), object(), "wdc")

    assert result.ok is False and result.ticker == "WDC"
    assert "WDC" in result.error and "integrity check" in result.error
    assert "nothing was stored" in result.error
    assert "12 of 300" in result.error
    assert "http" not in result.error.lower()


def test_onboard_ticker_does_not_swallow_a_programming_error(monkeypatch):
    """The catch is the typed error and nothing wider. A plain `ValueError` is
    what a bug raises, and reporting it as the vendor's bad data would hide it."""
    from ramos.pipeline import onboard

    def bug(*a, **k):
        raise ValueError("a programming error")

    monkeypatch.setattr(onboard, "load_security", bug)
    with pytest.raises(ValueError, match="a programming error"):
        onboard.onboard_ticker(_NoWrites(), object(), "WDC")
