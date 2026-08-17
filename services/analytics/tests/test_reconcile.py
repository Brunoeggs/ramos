"""The reconciliation classifier, tested against series whose basis is known.

This is the load-bearing test of Phase 0. If the classifier is wrong, we either
double-count dividends or omit them, and neither error announces itself.
"""

from __future__ import annotations

from datetime import date

import pytest

from ramos.marketdata.reconcile import (
    classify_adjustment_basis,
    classify_by_ex_dates,
    classify_by_precision,
)
from ramos.marketdata.types import AdjustmentBasis, Confidence
from tests.synthetic import (
    build_price_only,
    build_total_return,
    make_price_path,
    with_split,
)


@pytest.fixture(scope="module")
def path():
    return make_price_path(n=1500, start=date(2015, 1, 2))


# ------------------------------------------------------------------ ex-date test


def test_ex_date_test_identifies_price_only(path):
    days, prices = path
    bars, divs = build_price_only(days, prices, annual_yield=0.03)
    verdict = classify_by_ex_dates(bars, divs)
    assert verdict["basis"] is AdjustmentBasis.PRICE_RETURN
    # A 3% yielder gives a clearly separable signal.
    assert abs(verdict["z_total"]) > 2.0


def test_ex_date_test_identifies_total_return(path):
    days, prices = path
    bars, divs = build_total_return(days, prices, annual_yield=0.03)
    verdict = classify_by_ex_dates(bars, divs)
    assert verdict["basis"] is AdjustmentBasis.TOTAL_RETURN
    assert abs(verdict["z_price"]) > 2.0


def test_ex_date_test_abstains_when_yield_too_small_to_separate(path):
    """Honest abstention beats a confident guess.

    A 40bp annual yield cannot be distinguished from zero against ~1.2% daily noise,
    and the classifier must say so rather than pick.
    """
    days, prices = path
    bars, divs = build_price_only(days, prices, annual_yield=0.004)
    verdict = classify_by_ex_dates(bars, divs)
    assert verdict["basis"] is None
    assert "separable" in str(verdict["reason"])


def test_ex_date_test_excludes_special_distributions(path):
    """A huge one-off distribution must not dominate mean D/P.

    Motivated by AT&T, where the 2022 Warner spin-off inflates mean D/P to 2.3% and
    flips the verdict if included.
    """
    days, prices = path
    bars, divs = build_price_only(days, prices, annual_yield=0.03)
    from ramos.marketdata.types import Dividend

    spun = list(divs)
    huge_day = days[500]
    spun.append(
        Dividend(ex_date=huge_day, amount=prices[500] * 0.30, amount_on_current_basis=prices[500] * 0.30)
    )
    verdict = classify_by_ex_dates(bars, spun)
    assert verdict["excluded_special"] >= 1
    assert verdict["basis"] is AdjustmentBasis.PRICE_RETURN


def test_ex_date_test_requires_minimum_events(path):
    days, prices = path
    short_days, short_prices = days[:120], prices[:120]
    bars, divs = build_price_only(short_days, short_prices, annual_yield=0.03)
    verdict = classify_by_ex_dates(bars, divs)
    assert verdict["basis"] is None


# ---------------------------------------------------------------- precision test


def test_precision_test_identifies_price_only(path):
    """Unadjusted closes are clean to <=4dp, so nothing looks dirty."""
    days, prices = path
    bars, divs = build_price_only(days, prices, annual_yield=0.03)
    verdict = classify_by_precision(bars, [])
    assert verdict["basis"] is AdjustmentBasis.PRICE_RETURN
    assert verdict["dirty_fraction"] < 0.05


def test_precision_test_identifies_total_return(path):
    """Back-adjustment divides by a non-integer factor, leaving long decimals."""
    days, prices = path
    bars, divs = build_total_return(days, prices, annual_yield=0.03)
    verdict = classify_by_precision(bars, [])
    assert verdict["basis"] is AdjustmentBasis.TOTAL_RETURN
    assert verdict["dirty_fraction"] > 0.20


def test_precision_test_survives_an_integer_split(path):
    """A 4:1 split keeps prices clean, so it must not be mistaken for adjustment."""
    days, prices = path
    bars, divs = build_price_only(days, prices, annual_yield=0.03)
    split_bars, split_divs, splits = with_split(bars, divs, days[800], factor=4.0)
    verdict = classify_by_precision(split_bars, splits)
    assert verdict["basis"] is AdjustmentBasis.PRICE_RETURN


def test_precision_test_detects_adjustment_even_with_a_split(path):
    days, prices = path
    bars, divs = build_total_return(days, prices, annual_yield=0.03)
    split_bars, split_divs, splits = with_split(bars, divs, days[800], factor=4.0)
    verdict = classify_by_precision(split_bars, splits)
    assert verdict["basis"] is AdjustmentBasis.TOTAL_RETURN


def test_precision_test_low_yield_still_detected(path):
    """The precision detector's advantage: it works where the ex-date test cannot."""
    days, prices = path
    bars, divs = build_total_return(days, prices, annual_yield=0.003)
    verdict = classify_by_precision(bars, [])
    assert verdict["basis"] is AdjustmentBasis.TOTAL_RETURN


# -------------------------------------------------------------------- combined


def test_combined_agreement_yields_high_confidence(path):
    days, prices = path
    bars, divs = build_price_only(days, prices, annual_yield=0.03)
    result = classify_adjustment_basis(bars, divs, [])
    assert result.basis is AdjustmentBasis.PRICE_RETURN
    assert result.confidence is Confidence.HIGH
    assert result.is_actionable
    assert any("agree" in n for n in result.notes)


def test_combined_agreement_total_return(path):
    days, prices = path
    bars, divs = build_total_return(days, prices, annual_yield=0.03)
    result = classify_adjustment_basis(bars, divs, [])
    assert result.basis is AdjustmentBasis.TOTAL_RETURN
    assert result.confidence is Confidence.HIGH


def test_combined_falls_back_to_precision_for_low_yield(path):
    """Where the statistical test abstains, the deterministic one still decides."""
    days, prices = path
    bars, divs = build_total_return(days, prices, annual_yield=0.002)
    result = classify_adjustment_basis(bars, divs, [])
    assert result.basis is AdjustmentBasis.TOTAL_RETURN
    # A single detector never claims HIGH confidence.
    assert result.confidence is not Confidence.HIGH


def test_combined_reports_yield_impact(path):
    days, prices = path
    bars, divs = build_price_only(days, prices, annual_yield=0.03)
    result = classify_adjustment_basis(bars, divs, [])
    # ~3%/yr is the cost of getting this security's basis wrong.
    assert 0.02 < result.annualized_yield_impact < 0.045


def test_no_dividends_means_basis_is_immaterial(path):
    """A non-payer cannot be misclassified in a way that matters."""
    days, prices = path
    bars, _ = build_price_only(days, prices, annual_yield=0.0)
    result = classify_adjustment_basis(bars, [], [])
    assert result.basis is AdjustmentBasis.PRICE_RETURN
    assert result.annualized_yield_impact == pytest.approx(0.0)


def test_short_history_is_unknown():
    days, prices = make_price_path(n=20)
    bars, divs = build_price_only(days, prices)
    result = classify_adjustment_basis(bars, divs, [])
    assert result.basis is AdjustmentBasis.UNKNOWN
    assert not result.is_actionable
