"""The three metrics that did not already exist. Pure: no database.

Exact fixtures, hand-computed, because the point of each of these is its formula
and a test that only checks the sign proves nothing about it.
"""

from __future__ import annotations

from datetime import date

import pytest

from ramos.analytics.metrics import PeriodReturn
from ramos.analytics.types import MetricStatus
from ramos.comparison import extras


def _months(returns: list[float], *, complete: bool = True, year: int = 2025):
    """One `PeriodReturn` per month, labelled the way `calendar_months` labels."""
    out = []
    for i, ret in enumerate(returns):
        y = year + i // 12
        m = i % 12 + 1
        out.append(
            PeriodReturn(
                f"{y}-{m:02d}",
                date(y, m, 1),
                date(y, m, 28),
                ret,
                20,
                complete,
            )
        )
    return out


# ============================================================== gain to pain


def test_gain_to_pain_is_the_sum_over_the_absolute_negative_sum() -> None:
    """Hand-computed. Twelve months: nine at +2%, three at -3%.

        sum(all)      = 9(0.02) + 3(-0.03) = 0.18 - 0.09 = 0.09
        |sum(losses)| = 0.09
        ratio         = 1.0
    """
    got = extras.gain_to_pain(_months([0.02] * 9 + [-0.03] * 3))
    assert got.status is MetricStatus.AVAILABLE
    assert got.value == pytest.approx(1.0, abs=1e-12)
    assert got.unit == "ratio"


def test_gain_to_pain_is_schwagers_definition_not_the_profit_factor() -> None:
    """The two differ by exactly 1.0, and reporting one as the other overstates
    by a whole unit on a figure whose interesting range is 0.5 to 2.0.

        sum(all)      = 10(0.03) + 2(-0.05) = 0.30 - 0.10 = 0.20
        |sum(losses)| = 0.10
        this          = 2.0
        profit factor = 0.30 / 0.10 = 3.0
    """
    got = extras.gain_to_pain(_months([0.03] * 10 + [-0.05] * 2))
    assert got.value == pytest.approx(2.0, abs=1e-12)
    assert got.value != pytest.approx(3.0)


def test_gain_to_pain_counts_only_complete_months() -> None:
    """A window ending on the 9th contributes nine days as though they were a
    month, which flatters or punishes the ratio on those nine days alone."""
    partial = _months([-0.40], complete=False, year=2026)
    clean = _months([0.02] * 9 + [-0.03] * 3)
    with_partial = extras.gain_to_pain(clean + partial)
    without = extras.gain_to_pain(clean)
    assert with_partial.value == pytest.approx(without.value, abs=1e-12)


def test_gain_to_pain_refuses_a_short_window() -> None:
    got = extras.gain_to_pain(_months([0.01] * 11))
    assert got.status is MetricStatus.INSUFFICIENT_HISTORY
    assert got.value is None
    assert "11 complete calendar months" in got.note


def test_a_book_with_no_losing_month_has_no_ratio() -> None:
    """Undefined, not infinite. "Gain per unit of pain" when there was no pain is
    not a large number; it is not a number."""
    got = extras.gain_to_pain(_months([0.01] * 14))
    assert got.status is MetricStatus.NOT_APPLICABLE
    assert got.value is None
    assert "no pain" in got.note


def test_gain_to_pain_is_never_infinite_or_nan() -> None:
    for returns in ([0.0] * 14, [1e-18] * 14, [-0.0] * 14):
        got = extras.gain_to_pain(_months(returns))
        assert got.value is None or abs(got.value) < 1e12


# =========================================================== batting average


def test_batting_average_is_the_share_of_months_that_beat_the_benchmark() -> None:
    """Twelve shared months, the subject ahead in nine. 9/12 = 0.75."""
    mine = _months([0.03] * 9 + [0.00] * 3)
    theirs = _months([0.01] * 9 + [0.02] * 3)
    got = extras.batting_average(mine, theirs)
    assert got.status is MetricStatus.AVAILABLE
    assert got.value == pytest.approx(0.75, abs=1e-12)
    assert "9 of 12" in got.note


def test_a_tie_is_not_a_win() -> None:
    """Counted in the denominator and not the numerator. The conservative
    direction, and the only one that keeps "beat" meaning beat."""
    mine = _months([0.02] * 6 + [0.01] * 6)
    theirs = _months([0.01] * 6 + [0.01] * 6)
    got = extras.batting_average(mine, theirs)
    assert got.value == pytest.approx(6 / 12, abs=1e-12)
    assert "6 tied and counted as not won" in got.note


def test_only_months_both_subjects_report_are_counted() -> None:
    """A month one covers and the other does not is not a month either won."""
    mine = _months([0.02] * 14)
    theirs = _months([0.01] * 12)
    got = extras.batting_average(mine, theirs)
    assert got.value == pytest.approx(1.0, abs=1e-12)
    assert "12 shared complete months" in got.note


def test_batting_average_ignores_incomplete_months_on_either_side() -> None:
    mine = _months([0.05] * 12) + _months([0.99], complete=False, year=2026)
    theirs = _months([0.01] * 12) + _months([-0.99], complete=False, year=2026)
    got = extras.batting_average(mine, theirs)
    assert "12 shared" in got.note


def test_batting_average_refuses_a_short_shared_window() -> None:
    got = extras.batting_average(_months([0.02] * 11), _months([0.01] * 11))
    assert got.status is MetricStatus.INSUFFICIENT_HISTORY
    assert got.value is None


def test_batting_average_is_benchmark_relative_and_not_positive_periods() -> None:
    """The architectural half of the definition.

    Every month here is negative, so a "share of positive periods" reading would
    be 0.00. The subject nonetheless beat the benchmark every single month, so the
    benchmark-relative figure is 1.00. The two definitions are not variants of
    each other, and this codebase already publishes the first as
    `ReturnMetrics.positive_days`.
    """
    mine = _months([-0.01] * 12)
    theirs = _months([-0.05] * 12)
    got = extras.batting_average(mine, theirs)
    assert got.value == pytest.approx(1.0, abs=1e-12)


# ==================================================================== M squared


def test_m_squared_is_sharpe_times_benchmark_vol_plus_the_risk_free_rate() -> None:
    """Hand-computed: 0.80 × 0.16 + 0.04 = 0.128 + 0.04 = 0.168."""
    got = extras.m_squared(0.80, 0.16, 0.04)
    assert got.status is MetricStatus.AVAILABLE
    assert got.value == pytest.approx(0.168, abs=1e-12)


def test_m_squared_is_in_return_units_not_a_ratio() -> None:
    """That is the whole reason to have it beside Sharpe: it answers "what would
    this have returned at the market's risk" in the same currency as every other
    figure in the row."""
    got = extras.m_squared(1.0, 0.20, 0.03)
    assert got.unit == "fraction"
    assert got.value == pytest.approx(0.23, abs=1e-12)


def test_m_squared_never_reorders_subjects() -> None:
    """A monotone transform of Sharpe for a fixed benchmark. That is what makes
    it safe: it adds interpretability and no new claim."""
    vol, rf = 0.18, 0.02
    sharpes = [-0.4, 0.0, 0.3, 0.31, 1.9]
    values = [extras.m_squared(s, vol, rf).value for s in sharpes]
    assert values == sorted(values)


@pytest.mark.parametrize(
    "sharpe,vol,rf,status",
    [
        (None, 0.16, 0.04, MetricStatus.UNAVAILABLE),
        (0.8, None, 0.04, MetricStatus.UNAVAILABLE),
        (0.8, 0.16, None, MetricStatus.UNAVAILABLE),
        (0.8, 0.0, 0.04, MetricStatus.NOT_APPLICABLE),
        (0.8, -0.01, 0.04, MetricStatus.NOT_APPLICABLE),
    ],
)
def test_m_squared_distinguishes_a_missing_input_from_an_undefined_one(
    sharpe, vol, rf, status
) -> None:
    """`unavailable` means an input is absent; `not_applicable` means the answer
    does not exist. They need different sentences in front of a reader."""
    got = extras.m_squared(sharpe, vol, rf)
    assert got.status is status
    assert got.value is None
    assert got.note


def test_a_negative_sharpe_gives_an_m_squared_below_the_risk_free_rate() -> None:
    """Sign carries through, and it should: a book that lost money at the
    market's volatility would have returned less than cash."""
    got = extras.m_squared(-0.5, 0.20, 0.04)
    assert got.value == pytest.approx(-0.06, abs=1e-12)
    assert got.value < 0.04


# ============================================ what is deliberately absent


def test_no_second_calmar_is_computed_here() -> None:
    """ROMAD is the existing Calmar under this codebase's stated convention.

    A second implementation with a different label is duplicate math, and the two
    would eventually disagree about the window. Asserted so a future addition has
    to argue with a test rather than slip in beside it.
    """
    names = [n for n in dir(extras) if not n.startswith("_")]
    for banned in ("romad", "calmar", "return_over_max_drawdown"):
        assert banned not in names, f"{banned} duplicates analytics.metrics._calmar"


def test_no_grade_or_gpa_is_computed_here() -> None:
    """Refused in this codebase with a reason, and it stays refused."""
    names = [n for n in dir(extras) if not n.startswith("_")]
    for banned in ("gpa", "grade", "composite", "score"):
        assert banned not in names, f"{banned} is the refused composite"


def test_no_positive_period_batting_average_is_offered() -> None:
    """`ReturnMetrics.positive_days` already holds that quantity."""
    names = [n for n in dir(extras) if not n.startswith("_")]
    assert "positive_periods" not in names
    assert "positive_months" not in names
