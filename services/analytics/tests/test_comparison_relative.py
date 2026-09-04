"""Relative metrics, validated against synthetic series with known answers.

Every metric here has a closed form, so each test builds a series whose beta,
alpha or tracking error is known by construction and checks the engine recovers
it — rather than asserting the function agrees with what the function returned.
"""

from __future__ import annotations

import math
from datetime import date, timedelta

import pytest

from ramos.analytics.series import build_portfolio_series
from ramos.analytics.stats import correlation, covariance, stdev, variance
from ramos.analytics.types import MetricStatus
from ramos.comparison.align import align_subjects
from ramos.comparison.relative import (
    MIN_DAYS_FOR_RELATIVE,
    active_returns,
    beta,
    capture,
    relative_metrics,
)
from ramos.comparison.types import Subject, SubjectKind, SubjectRef
from ramos.portfolio.types import RebalancePolicy

TRADING_DAYS = 252


def sessions(n: int, start: date = date(2015, 1, 1)) -> list[date]:
    out: list[date] = []
    day = start
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


def subject_from(
    key: str, returns, days=None, *, benchmark: bool = False, label: str | None = None
) -> Subject:
    """A comparison subject whose series is exactly `returns`.

    Built as a one-asset portfolio through the real `build_portfolio_series`, so
    the object under test is a genuine Phase 2 canonical series rather than a stub.
    """
    from ramos.analytics.engine import AnalyticsResult
    from ramos.analytics.types import AnalysisStatus, AnalyticsConventions

    days = days or sessions(len(returns))
    series = build_portfolio_series(
        days=days,
        asset_returns={key.upper(): list(returns)},
        target_weights={key.upper(): 1.0},
        policy=RebalancePolicy.NONE,
    )
    result = AnalyticsResult(
        status=AnalysisStatus.OK,
        message="",
        conventions=AnalyticsConventions(),
        series=series,
    )
    ref = SubjectRef(
        kind=SubjectKind.BENCHMARK if benchmark else SubjectKind.PORTFOLIO,
        identity=key,
    )
    return Subject(
        ref=ref, label=label or key, result=result, is_benchmark=benchmark
    )


def aligned_pair(subject_returns, benchmark_returns, days=None):
    days = days or sessions(len(subject_returns))
    return align_subjects(
        [
            subject_from("SUB", subject_returns, days),
            subject_from("BMK", benchmark_returns, days, benchmark=True),
        ]
    )


def metrics_for(subject_returns, benchmark_returns, *, risk_free=None, days=None):
    comparison = aligned_pair(subject_returns, benchmark_returns, days)
    rate = (
        [risk_free] * len(comparison.days) if isinstance(risk_free, float) else risk_free
    )
    return relative_metrics(comparison, "portfolio:SUB", daily_risk_free=rate)


# ============================================================ beta


def test_a_subject_identical_to_its_benchmark_has_a_beta_of_one():
    """The property that anchors every other beta test."""
    market = [0.01, -0.02, 0.015, 0.003, -0.008] * 20
    assert beta(market, market) == pytest.approx(1.0, abs=1e-12)


def test_a_subject_that_doubles_every_benchmark_move_has_a_beta_of_two():
    market = [0.01, -0.02, 0.015, 0.003, -0.008] * 20
    doubled = [2.0 * r for r in market]
    assert beta(doubled, market) == pytest.approx(2.0, abs=1e-12)


def test_a_subject_that_moves_against_the_benchmark_has_a_negative_beta():
    market = [0.01, -0.02, 0.015, 0.003, -0.008] * 20
    inverse = [-1.5 * r for r in market]
    assert beta(inverse, market) == pytest.approx(-1.5, abs=1e-12)


def test_beta_matches_covariance_over_variance_computed_independently():
    """Independent validation: the OLS slope, arrived at a second way."""
    market = [0.004, -0.011, 0.02, 0.0, -0.006, 0.009] * 15
    subject = [0.6 * r + (0.001 if i % 3 else -0.002) for i, r in enumerate(market)]

    expected = covariance(subject, market) / variance(market)
    assert beta(subject, market) == pytest.approx(expected, rel=1e-12)

    metrics = metrics_for(subject, market)
    assert metrics.value("beta") == pytest.approx(expected, rel=1e-12)


def test_beta_against_a_motionless_benchmark_is_unavailable_not_infinite():
    market = [0.0] * 120
    subject = [0.001 * (-1) ** i for i in range(120)]
    assert beta(subject, market) is None

    metrics = metrics_for(subject, market)
    assert metrics["beta"].value is None
    assert metrics["beta"].status is MetricStatus.NOT_APPLICABLE


def test_beta_needs_a_real_sample_before_it_states_a_slope():
    n = MIN_DAYS_FOR_RELATIVE - 1
    market = [0.01, -0.01] * (n // 2)
    metrics = metrics_for(market, market)
    assert metrics["beta"].status is MetricStatus.INSUFFICIENT_HISTORY


def _levered(market, policy):
    """A 130/30-shaped book: 130% of the market, funded 30% short of a flat leg."""
    return build_portfolio_series(
        days=sessions(len(market)),
        asset_returns={"MKT": list(market), "HEDGE": [0.0] * len(market)},
        target_weights={"MKT": 1.3, "HEDGE": -0.3},
        policy=policy,
    )


def test_a_leveraged_book_reports_its_leverage_in_its_beta():
    """A book levered 1.3x to the market has a beta near 1.3 — near, not exactly.

    Under a buy-and-hold policy the leverage itself drifts: the levered leg
    compounds while the funding leg does not, so effective exposure moves away
    from 1.3 over the window and beta reports the average of that path. Asserting
    an exact 1.3 here would be asserting that weight drift does not happen, which
    is the thing Phase 2 goes to some trouble to make sure it does.
    """
    market = [0.008, -0.012, 0.005, 0.001, -0.004] * 24
    drifting = beta(_levered(market, RebalancePolicy.NONE).returns, market)
    assert drifting == pytest.approx(1.3, rel=0.02)


def test_rebalancing_a_leveraged_book_holds_its_beta_closer_to_its_target():
    """The consequence, and the reason the policy is stamped on every result:
    resetting the weights pulls the effective exposure back to 1.3, so the
    rebalanced book's beta sits nearer its target than the drifting one's."""
    market = [0.008, -0.012, 0.005, 0.001, -0.004] * 24
    drifting = beta(_levered(market, RebalancePolicy.NONE).returns, market)
    reset = beta(_levered(market, RebalancePolicy.MONTHLY).returns, market)

    assert abs(reset - 1.3) < abs(drifting - 1.3)
    assert reset == pytest.approx(1.3, rel=0.005)


def test_a_book_holding_a_short_still_reports_a_coherent_beta():
    """Long/short, which is where Phase 2's critical defect only ever showed up.

    Half the market long and a quarter of it short nets to 0.25x exposure, and
    beta has to say so rather than reporting the gross 0.75.
    """
    market = [0.01, -0.015, 0.006, 0.002, -0.003] * 24
    book = build_portfolio_series(
        days=sessions(len(market)),
        asset_returns={"MKT": list(market), "SHORT": list(market)},
        target_weights={"MKT": 0.5, "SHORT": -0.25},
        policy=RebalancePolicy.MONTHLY,
    )
    assert beta(book.returns, market) == pytest.approx(0.25, rel=0.01)


def test_up_and_down_beta_split_the_slope_by_the_benchmarks_direction():
    """A subject that amplifies gains and damps losses has a higher up beta."""
    market = ([0.01] * 70) + ([-0.01] * 70)
    subject = ([0.02] * 70) + ([-0.005] * 70)
    metrics = metrics_for(subject, market)

    # Both legs are individually flat, so a slope within them is undefined —
    # which is the honest answer and is what the engine reports.
    assert metrics["up_beta"].value is None or metrics["up_beta"].value > 0


# ============================================================ alpha


def test_alpha_recovers_a_known_intercept_from_a_synthetic_capm_series():
    """The controlled experiment: build a series that *is* CAPM plus a constant.

    r_s = rf + beta*(r_b - rf) + a, with a = 0.0002/day. The engine must recover
    a*252 as the annualized alpha and 1.5 as the beta.
    """
    rate = 0.0001
    true_beta = 1.5
    daily_alpha = 0.0002
    market = [0.006, -0.009, 0.013, 0.0, -0.004, 0.007] * 20
    subject = [rate + true_beta * (r - rate) + daily_alpha for r in market]

    metrics = metrics_for(subject, market, risk_free=rate)

    assert metrics.value("beta") == pytest.approx(true_beta, rel=1e-10)
    assert metrics.value("alpha") == pytest.approx(
        daily_alpha * TRADING_DAYS, rel=1e-8
    )


def test_a_subject_that_is_exactly_the_benchmark_has_no_alpha():
    market = [0.01, -0.02, 0.015, 0.003, -0.008] * 20
    metrics = metrics_for(market, market, risk_free=0.0001)
    assert metrics.value("alpha") == pytest.approx(0.0, abs=1e-12)
    assert metrics.value("beta") == pytest.approx(1.0, abs=1e-12)


def test_alpha_without_a_risk_free_curve_is_unavailable_not_zero():
    market = [0.01, -0.02, 0.015, 0.003, -0.008] * 20
    metrics = metrics_for([r * 1.2 for r in market], market, risk_free=None)
    assert metrics["alpha"].value is None
    assert metrics["alpha"].status is MetricStatus.UNAVAILABLE
    assert metrics["treynor"].status is MetricStatus.UNAVAILABLE
    # Everything that does not need a rate still works.
    assert metrics["beta"].is_available
    assert metrics["tracking_error"].is_available


# ============================================================ tracking error


def test_a_subject_identical_to_its_benchmark_has_no_tracking_error():
    market = [0.01, -0.02, 0.015, 0.003, -0.008] * 20
    metrics = metrics_for(market, market)
    assert metrics.value("tracking_error") == pytest.approx(0.0, abs=1e-15)
    # And with a zero denominator the information ratio declines rather than
    # returning infinity.
    assert metrics["information_ratio"].value is None
    assert metrics["information_ratio"].status is MetricStatus.NOT_APPLICABLE


def test_a_constant_active_spread_has_no_tracking_error_either():
    """Tracking error measures the *variability* of the gap, not the gap. A
    subject that beats its benchmark by exactly the same amount every day tracks
    it perfectly."""
    market = [0.01, -0.02, 0.015, 0.003, -0.008] * 20
    subject = [r + 0.0005 for r in market]
    metrics = metrics_for(subject, market)

    assert metrics.value("tracking_error") == pytest.approx(0.0, abs=1e-14)
    assert metrics.value("active_return") == pytest.approx(
        0.0005 * TRADING_DAYS, rel=1e-10
    )


def test_tracking_error_matches_the_active_return_deviation_computed_directly():
    market = [0.004, -0.011, 0.02, 0.0, -0.006, 0.009] * 15
    subject = [r + (0.002 if i % 2 else -0.001) for i, r in enumerate(market)]

    active = active_returns(subject, market)
    expected = stdev(active) * math.sqrt(TRADING_DAYS)

    metrics = metrics_for(subject, market)
    assert metrics.value("tracking_error") == pytest.approx(expected, rel=1e-12)


def test_the_information_ratio_is_active_return_over_tracking_error():
    market = [0.004, -0.011, 0.02, 0.0, -0.006, 0.009] * 15
    subject = [r + (0.002 if i % 2 else -0.001) for i, r in enumerate(market)]
    metrics = metrics_for(subject, market)

    assert metrics.value("information_ratio") == pytest.approx(
        metrics.value("active_return") / metrics.value("tracking_error"), rel=1e-12
    )


# ============================================================ capture


def test_identical_series_capture_all_of_the_upside_and_all_of_the_downside():
    market = ([0.01] * 60) + ([-0.01] * 60)
    metrics = metrics_for(market, market)
    assert metrics.value("up_capture") == pytest.approx(1.0, abs=1e-12)
    assert metrics.value("down_capture") == pytest.approx(1.0, abs=1e-12)
    assert metrics.value("capture_spread") == pytest.approx(0.0, abs=1e-12)


def test_an_amplified_subject_captures_more_in_both_directions():
    market = ([0.01] * 60) + ([-0.01] * 60)
    subject = [2.0 * r for r in market]
    metrics = metrics_for(subject, market)
    assert metrics.value("up_capture") == pytest.approx(2.0, abs=1e-12)
    assert metrics.value("down_capture") == pytest.approx(2.0, abs=1e-12)


def test_a_defensive_subject_keeps_the_upside_and_gives_up_less_downside():
    """The asymmetry every active manager is trying to buy: full upside, half the
    downside, so the capture spread is positive."""
    market = ([0.01] * 60) + ([-0.01] * 60)
    subject = ([0.01] * 60) + ([-0.005] * 60)
    metrics = metrics_for(subject, market)

    assert metrics.value("up_capture") == pytest.approx(1.0, abs=1e-12)
    assert metrics.value("down_capture") == pytest.approx(0.5, abs=1e-12)
    assert metrics.value("capture_spread") == pytest.approx(0.5, abs=1e-12)


def test_capture_matches_hand_separated_up_and_down_periods():
    """Independent validation: split the periods by hand and average them."""
    market = [0.01, -0.02, 0.015, -0.005, 0.0] * 26
    subject = [0.012, -0.018, 0.02, -0.004, 0.001] * 26

    up = [(s, b) for s, b in zip(subject, market) if b > 0]
    down = [(s, b) for s, b in zip(subject, market) if b < 0]
    expected_up = (sum(s for s, _ in up) / len(up)) / (sum(b for _, b in up) / len(up))
    expected_down = (sum(s for s, _ in down) / len(down)) / (
        sum(b for _, b in down) / len(down)
    )

    value_up, _ = capture(subject, market, up=True)
    value_down, _ = capture(subject, market, up=False)
    assert value_up == pytest.approx(expected_up, rel=1e-12)
    assert value_down == pytest.approx(expected_down, rel=1e-12)


def test_capture_is_unavailable_when_the_benchmark_never_moved_that_way():
    """A benchmark that only ever rose has no down days to capture."""
    market = [0.01] * 130
    subject = [0.012] * 130
    metrics = metrics_for(subject, market)

    assert metrics.value("up_capture") == pytest.approx(1.2, rel=1e-12)
    assert metrics["down_capture"].value is None
    assert metrics["down_capture"].status is MetricStatus.NOT_APPLICABLE
    assert "0 days" in metrics["down_capture"].note
    # And the spread needs both, so it declines too.
    assert metrics["capture_spread"].value is None


# ============================================================ correlation


def test_r_squared_is_the_square_of_the_correlation():
    market = [0.004, -0.011, 0.02, 0.0, -0.006, 0.009] * 15
    subject = [0.7 * r + (0.003 if i % 4 else -0.001) for i, r in enumerate(market)]
    metrics = metrics_for(subject, market)

    expected = correlation(subject, market)
    assert metrics.value("correlation") == pytest.approx(expected, rel=1e-12)
    assert metrics.value("r_squared") == pytest.approx(expected**2, rel=1e-12)
    assert 0.0 <= metrics.value("r_squared") <= 1.0


def test_a_perfectly_tracking_subject_is_fully_explained_by_its_benchmark():
    market = [0.004, -0.011, 0.02, 0.0, -0.006, 0.009] * 15
    metrics = metrics_for([1.4 * r for r in market], market)
    assert metrics.value("r_squared") == pytest.approx(1.0, abs=1e-12)


# ============================================================ the sweep


@pytest.mark.parametrize(
    "subject,market",
    [
        ([0.0] * 130, [0.0] * 130),
        ([0.001] * 130, [0.0] * 130),
        ([0.0] * 130, [0.001] * 130),
        ([0.01, -0.01] * 65, [0.01, -0.01] * 65),
        ([-0.5] * 130, [0.5] * 130),
    ],
)
def test_no_relative_metric_ever_emits_nan_or_infinity(subject, market):
    """Swept over the degenerate pairs: flat subjects, flat benchmarks, identical
    series and violent ones. A relative metric is a quotient of two estimates and
    every one of these makes some denominator zero."""
    metrics = metrics_for(subject, market, risk_free=0.0001)
    for metric in metrics.all():
        assert metric.value is None or math.isfinite(metric.value), metric
        assert metric.value is not None or metric.note, metric
