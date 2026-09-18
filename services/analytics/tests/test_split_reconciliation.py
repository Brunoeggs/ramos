"""The split reconciler: does a vendor history agree with its own split records?

Needs no database and no vendor. Every fixture is synthetic and deterministic,
because the thing under test decides whether financial history gets rewritten and
a test that depended on a live response could not be trusted to fail.

The defect these exist for: CLIP's 4:1 reverse split of 2024-06-17 arrived
unadjusted, so a Treasury-bill fund reported 173% annualized volatility. Neither
existing detector could see it -- `find_spike_reversals` needs the move undone
within two bars and `find_leading_outlier` only inspects the first bar, while an
unadjusted split is a permanent level shift in the middle of a series.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from ramos.marketdata.anomalies import (
    SPLIT_CLAIM_FRACTION,
    SPLIT_MAX_GAP_DAYS,
    SPLIT_MIN_SEPARATION,
    SplitVerdict,
    check_splits,
    classify_split,
    reconcile_splits,
    reference_integrity_failures,
    unresolved_splits,
)
from ramos.marketdata.corporate_actions import cumulative_split_factor
from ramos.marketdata.types import PriceBar, Split

START = date(2024, 1, 1)


def _bars(closes, start=START):
    """One bar per weekday. OHLC is built around the close so the invariant holds."""
    out, day = [], start
    for close in closes:
        while day.weekday() >= 5:
            day += timedelta(days=1)
        out.append(
            PriceBar(
                day=day,
                open=close * 0.999,
                high=close * 1.001,
                low=close * 0.998,
                close=close,
                volume=1000.0,
            )
        )
        day += timedelta(days=1)
    return out


def _flat(level, n):
    return [level] * n


# ------------------------------------------------------------------ 1, 4: CLIP

def test_an_unadjusted_reverse_split_is_detected():
    """CLIP's shape: 25 before, 100 after, factor 0.25."""
    bars = _bars(_flat(25.08, 30) + _flat(100.28, 30))
    split = Split(effective_date=bars[30].day, factor=0.25)
    check = classify_split(bars, split)
    assert check.verdict is SplitVerdict.UNADJUSTED
    assert check.observed_ratio == pytest.approx(100.28 / 25.08, rel=1e-9)


def test_an_unadjusted_reverse_split_is_rebased_onto_the_current_basis():
    bars = _bars(_flat(25.08, 30) + _flat(100.28, 30))
    split = Split(effective_date=bars[30].day, factor=0.25)
    repaired, checks = reconcile_splits(bars, [split])

    assert [c.verdict for c in checks] == [SplitVerdict.UNADJUSTED]
    # Before the effective date: divided by 0.25, i.e. multiplied by four.
    assert repaired[29].close == pytest.approx(25.08 / 0.25)
    # On and after: untouched.
    assert repaired[30].close == pytest.approx(100.28)
    # And the discontinuity is gone.
    step = repaired[30].close / repaired[29].close
    assert step == pytest.approx(1.0, abs=0.01)


# ------------------------------------------------------------ 2, 3: forward, adjusted

def test_an_already_adjusted_forward_split_is_left_alone():
    """The 16 healthy histories: no jump at the effective date."""
    bars = _bars(_flat(120.0, 30) + _flat(121.0, 30))
    split = Split(effective_date=bars[30].day, factor=10.0)
    repaired, checks = reconcile_splits(bars, [split])
    assert [c.verdict for c in checks] == [SplitVerdict.ADJUSTED]
    assert [b.close for b in repaired] == [b.close for b in bars]


def test_an_unadjusted_forward_split_is_rebased_downward():
    """A 10:1 forward split the vendor missed: 1200 before, 120 after."""
    bars = _bars(_flat(1200.0, 30) + _flat(120.0, 30))
    split = Split(effective_date=bars[30].day, factor=10.0)
    repaired, checks = reconcile_splits(bars, [split])
    assert [c.verdict for c in checks] == [SplitVerdict.UNADJUSTED]
    assert repaired[29].close == pytest.approx(120.0)
    assert repaired[30].close == pytest.approx(120.0)


# --------------------------------------------------------- 8: genuine market move

def test_a_genuine_large_move_on_the_effective_date_is_not_mistaken_for_a_basis_change():
    """TSLA really did rise 12.6% on its own 5:1 split date.

    This is the case the fail-closed corridor exists to survive: a real move in
    the same direction as the split, on the same day.
    """
    bars = _bars(_flat(100.0, 30) + _flat(112.57, 30))
    split = Split(effective_date=bars[30].day, factor=5.0)
    check = classify_split(bars, split)
    assert check.verdict is SplitVerdict.ADJUSTED


def test_a_move_matching_neither_hypothesis_quarantines_rather_than_guessing():
    """Halfway between "no jump" and "1/f" is exactly where a guess would be wrong."""
    bars = _bars(_flat(100.0, 30) + _flat(200.0, 30))
    split = Split(effective_date=bars[30].day, factor=0.25)  # 1/f = 4, observed 2
    check = classify_split(bars, split)
    assert check.verdict is SplitVerdict.INDETERMINATE
    assert check.blocks_analytics


# --------------------------------------------- 5, 6, 9: missing bars, malformed, refusal

def test_an_effective_date_outside_the_series_is_not_applicable():
    bars = _bars(_flat(100.0, 30))
    before = classify_split(bars, Split(effective_date=date(2020, 1, 2), factor=4.0))
    after = classify_split(bars, Split(effective_date=date(2030, 1, 2), factor=4.0))
    assert before.verdict is SplitVerdict.NOT_APPLICABLE
    assert after.verdict is SplitVerdict.NOT_APPLICABLE
    assert not before.repairable and not after.repairable


def test_no_bars_at_all_is_not_applicable():
    check = classify_split([], Split(effective_date=START, factor=4.0))
    assert check.verdict is SplitVerdict.NOT_APPLICABLE


@pytest.mark.parametrize("factor", [0.0, -2.0, float("nan"), float("inf")])
def test_a_malformed_factor_never_repairs(factor):
    bars = _bars(_flat(25.0, 30) + _flat(100.0, 30))
    check = classify_split(bars, Split(effective_date=bars[30].day, factor=factor))
    assert check.verdict is SplitVerdict.INDETERMINATE
    assert not check.repairable


def test_a_factor_too_near_one_cannot_be_discriminated():
    """At f=1.1 the two hypotheses are 0.095 apart in log space -- inside a normal
    day's move. The reconciler must refuse rather than pick one."""
    assert abs(SPLIT_MIN_SEPARATION) > 0.0
    bars = _bars(_flat(100.0, 30) + _flat(100.5, 30))
    check = classify_split(bars, Split(effective_date=bars[30].day, factor=1.1))
    assert check.verdict is SplitVerdict.INDETERMINATE


def test_a_wide_gap_around_the_effective_date_refuses():
    """A hole could hide a real move, so no ratio is read across one.

    Measured in CALENDAR DAYS. An earlier version of the guard counted bars, and
    this test is what proved that vacuous: the bracketing bars are by definition
    adjacent in the list, so an index distance is always 1 and the check could
    never fire however large the hole.
    """
    bars = _bars(_flat(25.0, 30) + _flat(100.0, 30))
    eff = bars[30].day
    # Delete the bars either side of the date, leaving a hole wider than the limit.
    thinned = [
        b for b in bars
        if not (eff - timedelta(days=SPLIT_MAX_GAP_DAYS) <= b.day < eff)
    ]
    check = classify_split(thinned, Split(effective_date=eff, factor=0.25))
    assert check.verdict is SplitVerdict.INDETERMINATE
    assert "gap" in check.detail


def test_a_non_positive_price_at_the_boundary_refuses():
    bars = _bars(_flat(25.0, 30) + _flat(100.0, 30))
    broken = list(bars)
    broken[29] = PriceBar(day=bars[29].day, open=0.0, high=0.0, low=0.0,
                          close=0.0, volume=0.0)
    check = classify_split(broken, Split(effective_date=bars[30].day, factor=0.25))
    assert check.verdict is SplitVerdict.INDETERMINATE


def test_an_indeterminate_split_never_alters_a_price():
    """Fail closed: quarantine is a refusal to touch the data, not a partial repair."""
    bars = _bars(_flat(100.0, 30) + _flat(200.0, 30))
    split = Split(effective_date=bars[30].day, factor=0.25)
    repaired, checks = reconcile_splits(bars, [split])
    assert checks[0].verdict is SplitVerdict.INDETERMINATE
    assert [b.close for b in repaired] == [b.close for b in bars]


# ------------------------------------------------------------------ 7: duplicates

def test_a_duplicated_split_record_is_applied_once():
    """The same (date, factor) twice is a repeated row, not a squared factor."""
    bars = _bars(_flat(25.0, 30) + _flat(100.0, 30))
    split = Split(effective_date=bars[30].day, factor=0.25)
    once, _ = reconcile_splits(bars, [split])
    twice, checks = reconcile_splits(bars, [split, split, split])
    assert len(checks) == 1
    assert [b.close for b in twice] == [b.close for b in once]
    assert twice[29].close == pytest.approx(100.0)


# ------------------------------------------------- 11, 12: multiple splits, ordering

def _two_split_series():
    """Unadjusted through both: 10 -> 40 at the first, 40 -> 80 at the second."""
    bars = _bars(_flat(10.0, 20) + _flat(40.0, 20) + _flat(80.0, 20))
    first = Split(effective_date=bars[20].day, factor=0.25)   # x4
    second = Split(effective_date=bars[40].day, factor=0.5)   # x2
    return bars, first, second


def test_two_sequential_unadjusted_splits_compose_without_double_adjusting():
    bars, first, second = _two_split_series()
    repaired, checks = reconcile_splits(bars, [first, second])
    assert [c.verdict for c in checks] == [SplitVerdict.UNADJUSTED] * 2
    # Oldest segment sits behind both: 10 / (0.25 * 0.5) = 80.
    assert repaired[0].close == pytest.approx(80.0)
    # Middle segment sits behind the second only: 40 / 0.5 = 80.
    assert repaired[20].close == pytest.approx(80.0)
    # Newest segment is already current.
    assert repaired[40].close == pytest.approx(80.0)


def test_the_result_does_not_depend_on_split_record_ordering():
    bars, first, second = _two_split_series()
    forward, _ = reconcile_splits(bars, [first, second])
    reverse, _ = reconcile_splits(bars, [second, first])
    assert [b.close for b in forward] == [b.close for b in reverse]


def test_only_the_unadjusted_split_is_applied_when_one_of_two_is_healthy():
    """A history the vendor rebased for one split and not the other.

    This is the case a blanket application of every stored factor would ruin.
    """
    bars = _bars(_flat(50.0, 20) + _flat(50.5, 20) + _flat(202.0, 20))
    healthy = Split(effective_date=bars[20].day, factor=2.0)   # no jump -> adjusted
    broken = Split(effective_date=bars[40].day, factor=0.25)   # x4 jump -> unadjusted
    repaired, checks = reconcile_splits(bars, [healthy, broken])
    verdicts = {c.effective_date: c.verdict for c in checks}
    assert verdicts[bars[20].day] is SplitVerdict.ADJUSTED
    assert verdicts[bars[40].day] is SplitVerdict.UNADJUSTED
    # Everything before the broken split is multiplied by four, and by four only.
    assert repaired[0].close == pytest.approx(200.0)
    assert repaired[20].close == pytest.approx(202.0)
    assert repaired[40].close == pytest.approx(202.0)


def test_the_repair_agrees_with_the_documented_cumulative_contract():
    """The reconciler must not invent its own orientation.

    `cumulative_split_factor` is the module that documents it -- "a price quoted
    on `on` is divided by this" -- and this asserts the repair is that function,
    not a second opinion about which side of the date to transform.
    """
    bars, first, second = _two_split_series()
    repaired, _ = reconcile_splits(bars, [first, second])
    applied = [first, second]
    for original, fixed in zip(bars, repaired):
        expected = original.close / cumulative_split_factor(applied, original.day)
        assert fixed.close == pytest.approx(expected)


def test_two_splits_inside_one_bar_bracket_refuse_rather_than_compete():
    """Two effective dates between the SAME two bars contaminate one ratio.

    Splits on adjacent trading days are fine -- each gets its own clean bracket.
    The problem is only when a missing bar leaves both dates inside one gap, so
    the single observed ratio would carry both factors and belong to neither.
    """
    bars = _bars(_flat(25.0, 30) + _flat(100.0, 30))
    missing = bars[30].day
    thinned = [b for b in bars if b.day != missing]
    crowd = [Split(effective_date=missing, factor=0.25),
             Split(effective_date=missing + timedelta(days=1), factor=0.5)]
    checks = check_splits(thinned, crowd)
    assert all(c.verdict is SplitVerdict.INDETERMINATE for c in checks)
    assert any("bracket" in c.detail for c in checks)


# ---------------------------------------------------------------- 13: OHLC invariant

def test_every_field_of_a_rebased_bar_moves_together():
    bars = _bars(_flat(25.08, 30) + _flat(100.28, 30))
    split = Split(effective_date=bars[30].day, factor=0.25)
    repaired, _ = reconcile_splits(bars, [split])
    source, fixed = bars[0], repaired[0]
    for field in ("open", "high", "low", "close"):
        assert getattr(fixed, field) == pytest.approx(getattr(source, field) * 4.0)


def test_the_ohlc_invariant_survives_every_rebased_bar():
    bars = _bars(_flat(25.08, 30) + _flat(100.28, 30))
    split = Split(effective_date=bars[30].day, factor=0.25)
    repaired, _ = reconcile_splits(bars, [split])
    for bar in repaired:
        assert bar.low <= min(bar.open, bar.close)
        assert max(bar.open, bar.close) <= bar.high


def test_volume_is_not_rescaled():
    """Documented decision: nothing consumes bar volume analytically and the
    vendor states no convention for share counts across a split, so rebasing it
    would assert something unverifiable."""
    bars = _bars(_flat(25.08, 30) + _flat(100.28, 30))
    split = Split(effective_date=bars[30].day, factor=0.25)
    repaired, _ = reconcile_splits(bars, [split])
    assert [b.volume for b in repaired] == [b.volume for b in bars]


def test_a_malformed_source_bar_raises_rather_than_persisting():
    bars = _bars(_flat(25.0, 30) + _flat(100.0, 30))
    broken = list(bars)
    broken[0] = PriceBar(day=bars[0].day, open=25.0, high=1.0, low=99.0,
                         close=25.0, volume=1.0)
    with pytest.raises(ValueError, match="OHLC invariant"):
        reconcile_splits(broken, [Split(effective_date=bars[30].day, factor=0.25)])


# ----------------------------------------------------------------- 10: idempotence

def test_repeated_ingestion_of_the_same_vendor_payload_converges():
    """THE HARD REQUIREMENT.

    The vendor keeps returning the unadjusted history, so every ingest must
    perform exactly one correction on the fresh payload and persist the same
    canonical result. The correction is never applied to already-corrected rows,
    because this runs on what the vendor just sent.
    """
    payload = _bars(_flat(25.08, 30) + _flat(100.28, 30))
    split = Split(effective_date=payload[30].day, factor=0.25)

    first, _ = reconcile_splits(payload, [split])
    second, _ = reconcile_splits(payload, [split])   # the same payload again
    assert [b.close for b in first] == [b.close for b in second]


def test_a_corrected_series_is_a_fixed_point_of_the_reconciler():
    """Belt and braces: if corrected bars were ever fed back in -- which the
    pipeline does not do -- they must be recognised as adjusted and left alone."""
    payload = _bars(_flat(25.08, 30) + _flat(100.28, 30))
    split = Split(effective_date=payload[30].day, factor=0.25)
    corrected, _ = reconcile_splits(payload, [split])
    again, checks = reconcile_splits(corrected, [split])
    assert [c.verdict for c in checks] == [SplitVerdict.ADJUSTED]
    assert [b.close for b in again] == [b.close for b in corrected]


# ------------------------------------------------------------------ provenance

def test_a_verdict_carries_everything_needed_to_re_derive_it():
    bars = _bars(_flat(25.08, 30) + _flat(100.28, 30))
    split = Split(effective_date=bars[30].day, factor=0.25)
    detail = classify_split(bars, split).as_detail()
    for key in ("effective_date", "split_factor", "observed_ratio",
                "expected_if_unadjusted", "verdict", "detail",
                "before_day", "after_day", "reconciler_version"):
        assert key in detail, key
    assert detail["split_factor"] == 0.25
    assert detail["expected_if_unadjusted"] == pytest.approx(4.0)
    assert detail["verdict"] == "unadjusted"


def test_the_claim_band_leaves_a_deliberate_unclaimed_corridor():
    """If either hypothesis ever claimed half the separation there would be no
    fail-closed region left, and an ambiguous ratio would be forced into a guess.
    """
    assert 0.0 < SPLIT_CLAIM_FRACTION < 0.5


# ------------------------------------------------------- reference-build gate

REFERENCE_SET = ("SHY", "IEF", "TLT", "AGG", "LQD", "HYG",
                 "SPY", "QQQ", "IWM", "VXUS", "GLD")


def _clean_entry(n=800):
    return (_bars(_flat(100.0, n)), [])


def test_the_gate_passes_a_clean_reference_universe():
    series = {t: _clean_entry() for t in REFERENCE_SET}
    assert reference_integrity_failures(series, REFERENCE_SET, minimum_bars=757) == []


def test_the_gate_fails_on_an_unresolved_split_rather_than_excluding_the_asset():
    """An INDETERMINATE split must stop the build, not quietly drop the asset."""
    series = {t: _clean_entry() for t in REFERENCE_SET}
    bars = _bars(_flat(100.0, 400) + _flat(200.0, 400))
    series["SHY"] = (bars, [Split(effective_date=bars[400].day, factor=0.25)])
    failures = reference_integrity_failures(series, REFERENCE_SET, minimum_bars=757)
    assert [f.ticker for f in failures] == ["SHY"]
    assert "unresolved split" in failures[0].reason


def test_the_gate_fails_on_a_missing_reference_asset():
    series = {t: _clean_entry() for t in REFERENCE_SET if t != "GLD"}
    failures = reference_integrity_failures(series, REFERENCE_SET, minimum_bars=757)
    assert [f.ticker for f in failures] == ["GLD"]
    assert "absent" in failures[0].reason


def test_the_gate_fails_on_insufficient_history():
    series = {t: _clean_entry() for t in REFERENCE_SET}
    series["VXUS"] = _clean_entry(n=100)
    failures = reference_integrity_failures(series, REFERENCE_SET, minimum_bars=757)
    assert [f.ticker for f in failures] == ["VXUS"]


def test_the_gate_admits_a_repairable_split_because_it_has_been_repaired():
    """An UNADJUSTED verdict is not a blocker: by the time a caller holds these
    bars they have been through `reconcile_splits`, so the series is already on
    one basis and the verdict is recorded in `data_quality_flag`."""
    raw = _bars(_flat(25.0, 400) + _flat(100.0, 400))
    split = Split(effective_date=raw[400].day, factor=0.25)
    repaired, _ = reconcile_splits(raw, [split])
    series = {t: _clean_entry() for t in REFERENCE_SET}
    series["AGG"] = (repaired, [split])
    assert reference_integrity_failures(series, REFERENCE_SET, minimum_bars=757) == []


def test_unresolved_splits_names_only_the_indeterminate_ones():
    bars = _bars(_flat(25.0, 30) + _flat(100.0, 30))
    repairable = Split(effective_date=bars[30].day, factor=0.25)
    assert unresolved_splits(bars, [repairable]) == []
