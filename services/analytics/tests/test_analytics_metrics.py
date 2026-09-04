"""Metric families, validated against formulas rather than against themselves.

Where a metric has a closed form, the test computes it a second way — from the
wealth path, from the order statistics, from the squared weights — instead of
asserting that the function agrees with what the function returned last time.
"""

from __future__ import annotations

import math
from datetime import date, timedelta

import pytest

from ramos.analytics.metrics import (
    MIN_DAYS_FOR_ANNUALIZED_RETURN,
    MIN_DAYS_FOR_RATIO,
    MIN_DAYS_FOR_VOLATILITY,
    calendar_years,
    concentration_metrics,
    contribution,
    drawdown_curve,
    drawdown_episodes,
    drawdown_metrics,
    return_metrics,
    risk_adjusted_metrics,
    risk_metrics,
)
from ramos.analytics.series import build_portfolio_series
from ramos.analytics.stats import percentile, stdev
from ramos.analytics.types import MetricStatus, PortfolioSeries
from ramos.portfolio.types import RebalancePolicy

TRADING_DAYS = 252


def sessions(n: int, start: date = date(2020, 1, 1)) -> list[date]:
    """`n` consecutive weekdays. The calendar only has to be monotonic and
    plausible for these tests; alignment is `marketdata.calendar`'s job."""
    out: list[date] = []
    day = start
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


def series_of(returns, days=None, ticker="ONE") -> PortfolioSeries:
    """A one-asset portfolio, so the portfolio series is exactly `returns`."""
    days = days or sessions(len(returns))
    return build_portfolio_series(
        days=days,
        asset_returns={ticker: list(returns)},
        target_weights={ticker: 1.0},
        policy=RebalancePolicy.NONE,
    )


# ============================================================ return family


def test_cumulative_return_compounds():
    """+10% then -10% is -1%, not zero. The classic arithmetic trap, asserted."""
    metrics = return_metrics(series_of([0.10, -0.10]))
    assert metrics.cumulative.value == pytest.approx(-0.01, abs=1e-15)


def test_annualized_return_matches_start_and_end_wealth():
    """Independent validation: CAGR from the wealth ratio and the elapsed years,
    computed here without touching the engine's own code path."""
    daily = 0.0004
    n = 3 * TRADING_DAYS
    metrics = return_metrics(series_of([daily] * n), trading_days_per_year=TRADING_DAYS)

    ending_wealth = (1.0 + daily) ** n
    expected = ending_wealth ** (TRADING_DAYS / n) - 1.0

    assert metrics.annualized.value == pytest.approx(expected, rel=1e-12)
    # And a constant daily return must annualize back to that same daily rate.
    assert metrics.annualized.value == pytest.approx(
        (1.0 + daily) ** TRADING_DAYS - 1.0, rel=1e-12
    )


def test_a_short_window_declines_to_annualize_rather_than_extrapolating():
    metrics = return_metrics(series_of([0.001] * 60))
    assert metrics.annualized.value is None
    assert metrics.annualized.status is MetricStatus.INSUFFICIENT_HISTORY
    assert str(MIN_DAYS_FOR_ANNUALIZED_RETURN) in metrics.annualized.note
    # The cumulative return is still a fact and is still reported.
    assert metrics.cumulative.is_available


def test_a_total_loss_has_no_growth_rate():
    returns = [0.0] * (MIN_DAYS_FOR_ANNUALIZED_RETURN - 1) + [-1.0]
    metrics = return_metrics(series_of(returns))
    assert metrics.annualized.value is None
    assert metrics.annualized.status is MetricStatus.NOT_APPLICABLE


def test_best_and_worst_days_carry_their_dates():
    days = sessions(4)
    metrics = return_metrics(series_of([0.01, 0.05, -0.03, 0.0], days))
    assert metrics.best_day.value == pytest.approx(0.05)
    assert metrics.best_day_on == days[1]
    assert metrics.worst_day.value == pytest.approx(-0.03)
    assert metrics.worst_day_on == days[2]


def test_positive_day_frequency_is_a_fraction_of_the_window():
    metrics = return_metrics(series_of([0.01, -0.01, 0.01, 0.0]))
    assert metrics.positive_days.value == pytest.approx(0.5)


def test_calendar_years_compound_within_the_year_and_mark_partial_ones():
    days = [date(2023, 11, 1), date(2023, 12, 1), date(2024, 1, 3), date(2024, 12, 31)]
    years = calendar_years(series_of([0.10, 0.10, 0.05, 0.05], days))

    assert [y.label for y in years] == ["2023", "2024"]
    assert years[0].ret == pytest.approx(1.10 * 1.10 - 1.0, abs=1e-15)
    assert years[1].ret == pytest.approx(1.05 * 1.05 - 1.0, abs=1e-15)
    # 2023 is only covered from November, so it is not a full calendar year.
    assert years[0].complete is False
    assert years[1].complete is True


def test_a_year_the_window_only_partly_covers_is_marked_incomplete_at_either_end():
    """Both ends matter: an analysis that starts in March and one that ends in
    August each produce a year-shaped number that is not a year."""
    late_start = calendar_years(
        series_of([0.05, 0.05], [date(2024, 3, 1), date(2024, 12, 31)])
    )
    early_end = calendar_years(
        series_of([0.05, 0.05], [date(2024, 1, 3), date(2024, 8, 1)])
    )
    assert late_start[0].complete is False
    assert early_end[0].complete is False


def test_a_year_missing_its_first_weeks_is_not_a_complete_year():
    """The exchange is shut for a day or two around New Year, never for weeks.

    A grace period wide enough to accept a window opening on 22 January would
    label a year missing fifteen sessions — six percent of it — as complete, and
    its compounded return would then sit in a calendar-year column inviting a
    comparison against years that really are whole.
    """
    late = calendar_years(
        series_of([0.05, 0.05], [date(2024, 1, 22), date(2024, 12, 31)])
    )
    assert late[0].complete is False

    whole = calendar_years(
        series_of([0.05, 0.05], [date(2024, 1, 2), date(2024, 12, 31)])
    )
    assert whole[0].complete is True


def test_an_empty_window_reports_insufficient_history_not_zero():
    metrics = return_metrics(series_of([]))
    assert metrics.cumulative.value is None
    assert metrics.cumulative.status is MetricStatus.INSUFFICIENT_HISTORY


# ============================================================ risk family


def test_annualized_volatility_matches_sample_stdev_times_root_252():
    returns = [0.01, -0.02, 0.015, 0.0, -0.005] * 20
    metrics = risk_metrics(series_of(returns), trading_days_per_year=TRADING_DAYS)

    expected = stdev(returns) * math.sqrt(TRADING_DAYS)
    assert metrics.volatility.value == pytest.approx(expected, rel=1e-12)


def test_a_constant_return_series_has_no_volatility():
    metrics = risk_metrics(series_of([0.001] * 100))
    assert metrics.volatility.value == pytest.approx(0.0, abs=1e-15)


def test_downside_deviation_ignores_the_upside():
    """Gains are not risk. A series with the same dispersion but no losses must
    have zero downside deviation."""
    losing = risk_metrics(series_of([0.02, -0.02] * 50))
    winning = risk_metrics(series_of([0.04, 0.0] * 50))

    assert losing.downside.value > 0
    assert winning.downside.value == pytest.approx(0.0, abs=1e-15)
    # Same standard deviation, very different downside.
    assert losing.volatility.value == pytest.approx(winning.volatility.value, rel=1e-12)


def test_downside_deviation_divides_by_every_observation():
    """Target semideviation, the standard definition: one bad day in a hundred
    must not be scaled as though every day were bad."""
    returns = [-0.10] + [0.0] * 99
    metrics = risk_metrics(series_of(returns), trading_days_per_year=1)
    assert metrics.downside.value == pytest.approx(math.sqrt(0.01 / 100), abs=1e-15)


def test_value_at_risk_is_the_empirical_percentile_shown_as_a_loss():
    returns = [(i - 100) / 1000 for i in range(200)]
    metrics = risk_metrics(series_of(returns))

    assert metrics.var_95.value == pytest.approx(-percentile(returns, 0.05), rel=1e-12)
    assert metrics.var_95.value > 0, "a loss is reported as a positive number"
    # 99% VaR is a deeper loss than 95% VaR, always.
    assert metrics.var_99.value > metrics.var_95.value


def test_conditional_var_is_the_mean_of_the_tail_beyond_var():
    returns = [(i - 100) / 1000 for i in range(200)]
    metrics = risk_metrics(series_of(returns))
    cut = percentile(returns, 0.05)
    tail = [r for r in returns if r <= cut]
    assert metrics.cvar_95.value == pytest.approx(-sum(tail) / len(tail), rel=1e-12)
    assert metrics.cvar_95.value > metrics.var_95.value


def test_a_short_window_declines_to_state_a_volatility():
    metrics = risk_metrics(series_of([0.01] * (MIN_DAYS_FOR_VOLATILITY - 1)))
    assert metrics.volatility.value is None
    assert metrics.volatility.status is MetricStatus.INSUFFICIENT_HISTORY


def test_skew_and_kurtosis_are_absent_rather_than_nan_on_a_flat_series():
    """A series with zero dispersion divides by zero in the third and fourth
    moments. It must come back absent, never as NaN — and because the window is
    long enough, the reason is that the series has no shape, not that it is short."""
    metrics = risk_metrics(series_of([0.0] * 200))
    assert metrics.skew.value is None
    assert metrics.kurtosis.value is None
    assert metrics.skew.status is MetricStatus.NOT_APPLICABLE
    assert "dispersion" in metrics.skew.note


def test_higher_moments_are_gated_at_least_as_hard_as_the_volatility_beside_them():
    """Skew and kurtosis are noisier estimators than a standard deviation, not
    less noisy ones. Publishing a kurtosis from three observations on a panel that
    withholds volatility from the same three would be self-contradictory."""
    metrics = risk_metrics(series_of([0.01, -0.02, 0.005, 0.001]))
    assert metrics.volatility.status is MetricStatus.INSUFFICIENT_HISTORY
    assert metrics.skew.status is MetricStatus.INSUFFICIENT_HISTORY
    assert metrics.kurtosis.status is MetricStatus.INSUFFICIENT_HISTORY


# ============================================================ drawdown


def test_drawdown_is_measured_against_the_running_peak_not_the_previous_day():
    """Five consecutive small losses are one large drawdown. No comparison of
    neighbouring returns finds it, which is why this is read off wealth."""
    _, curve = drawdown_curve([-0.02] * 5)
    expected = 0.98**5 - 1.0
    assert curve[-1] == pytest.approx(expected, abs=1e-15)


def test_maximum_drawdown_matches_a_running_maximum_computed_independently():
    returns = [0.05, -0.10, 0.02, -0.15, 0.30, -0.04, 0.01]

    wealth, curve = drawdown_curve(returns)
    peak, deepest = 1.0, 0.0
    for level in wealth:
        peak = max(peak, level)
        deepest = min(deepest, level / peak - 1.0)

    metrics = drawdown_metrics(series_of(returns))
    assert metrics.max_drawdown.value == pytest.approx(deepest, abs=1e-15)
    assert min(curve) == pytest.approx(deepest, abs=1e-15)


def test_a_monotonically_rising_series_has_no_drawdown():
    metrics = drawdown_metrics(series_of([0.01] * 50))
    assert metrics.max_drawdown.value == pytest.approx(0.0, abs=1e-15)
    assert metrics.episodes == []
    assert metrics.current_drawdown.value == pytest.approx(0.0, abs=1e-15)
    assert metrics.time_underwater.value == pytest.approx(0.0)


def test_a_monotonically_falling_series_is_one_unrecovered_episode():
    days = sessions(5)
    metrics = drawdown_metrics(series_of([-0.01] * 5, days))

    assert len(metrics.episodes) == 1
    episode = metrics.episodes[0]
    assert episode.recovered is False
    assert episode.recovered_on is None
    assert episode.recovery_days is None
    assert episode.trough_on == days[-1]
    assert metrics.max_drawdown.value == pytest.approx(0.99**5 - 1.0, abs=1e-15)


def test_a_first_period_loss_opens_the_drawdown_at_the_starting_value():
    """The peak is the opening level, so a portfolio that falls on day one is
    immediately underwater rather than reporting no drawdown until it makes a
    high it never made."""
    days = sessions(3)
    metrics = drawdown_metrics(series_of([-0.05, 0.0, 0.0], days))
    assert metrics.max_drawdown.value == pytest.approx(-0.05, abs=1e-15)
    assert metrics.episodes[0].peak_on == days[0]


def test_a_recovered_drawdown_records_where_it_ended():
    days = sessions(4)
    #: down 20%, then back up 25% -> exactly level again on the third day
    metrics = drawdown_metrics(series_of([-0.20, 0.25, 0.01, 0.0], days))

    episode = metrics.episodes[0]
    assert episode.recovered is True
    assert episode.recovered_on == days[1]
    assert episode.depth == pytest.approx(-0.20, abs=1e-15)
    assert episode.decline_days == 1
    assert episode.recovery_days == 1
    assert metrics.current_drawdown.value == pytest.approx(0.0, abs=1e-15)


def test_two_equally_deep_drawdowns_are_both_reported_in_a_stable_order():
    """Ties are ordered by when they happened, not arbitrarily, so the same
    inputs always produce the same table."""
    days = sessions(6)
    returns = [-0.10, 0.10 / 0.9, -0.10, 0.10 / 0.9, 0.0, 0.0]
    episodes = drawdown_episodes(*_curve_for(returns, days))

    assert len(episodes) == 2
    assert episodes[0].depth == pytest.approx(episodes[1].depth, abs=1e-12)
    assert episodes[0].peak_on < episodes[1].peak_on


def _curve_for(returns, days):
    _, curve = drawdown_curve(returns)
    return days, curve


def test_the_underwater_curve_is_never_positive_and_covers_every_day():
    returns = [0.05, -0.10, 0.02, -0.15, 0.30]
    metrics = drawdown_metrics(series_of(returns))
    assert len(metrics.curve) == len(returns)
    assert max(metrics.curve) <= 0.0


def test_ulcer_and_pain_read_depth_and_duration_off_the_same_curve():
    returns = [-0.10, 0.0, 0.0, 0.0]
    metrics = drawdown_metrics(series_of(returns))
    curve = metrics.curve
    assert metrics.ulcer_index.value == pytest.approx(
        math.sqrt(sum(v * v for v in curve) / len(curve)), abs=1e-15
    )
    assert metrics.pain_index.value == pytest.approx(
        -sum(curve) / len(curve), abs=1e-15
    )


def test_an_empty_window_has_no_drawdown_figures():
    metrics = drawdown_metrics(series_of([]))
    assert metrics.max_drawdown.value is None
    assert metrics.max_drawdown.status is MetricStatus.INSUFFICIENT_HISTORY


# ============================================================ risk-adjusted


def _adjusted(returns, rf=0.0, days=None, trading_days=TRADING_DAYS):
    series = series_of(returns, days)
    ret = return_metrics(series, trading_days_per_year=trading_days)
    dd = drawdown_metrics(series)
    return risk_adjusted_metrics(
        series,
        daily_risk_free=[rf] * len(returns),
        mean_annual_risk_free=rf * trading_days,
        annualized_return=ret.annualized,
        max_drawdown=dd.max_drawdown,
        trading_days_per_year=trading_days,
    )


def test_sharpe_is_the_annualized_mean_excess_over_its_own_annualized_deviation():
    returns = [0.01, -0.005, 0.008, -0.002, 0.006] * 40
    rf = 0.0001
    metrics = _adjusted(returns, rf)

    excess = [r - rf for r in returns]
    expected = (
        (sum(excess) / len(excess) * TRADING_DAYS)
        / (stdev(excess) * math.sqrt(TRADING_DAYS))
    )
    assert metrics.sharpe.value == pytest.approx(expected, rel=1e-12)


def test_a_higher_risk_free_rate_lowers_sharpe():
    returns = [0.001] * 200
    low = _adjusted([r + (-1) ** i * 0.004 for i, r in enumerate(returns)], 0.0)
    high = _adjusted([r + (-1) ** i * 0.004 for i, r in enumerate(returns)], 0.0005)
    assert high.sharpe.value < low.sharpe.value


def test_sortino_uses_only_the_downside_and_therefore_exceeds_sharpe_when_losses_are_rare():
    returns = ([0.01] * 9 + [-0.03]) * 20
    metrics = _adjusted(returns, 0.0)
    assert metrics.sortino.value > metrics.sharpe.value
    # Its denominator is published rather than buried inside the ratio.
    assert metrics.sortino_downside.is_available


def test_a_portfolio_that_never_trails_the_risk_free_rate_has_no_sortino():
    """A zero denominator must not become infinity. It becomes an explicit
    'not applicable' with a sentence saying why."""
    metrics = _adjusted([0.001] * 200, 0.0)
    assert metrics.sortino.value is None
    assert metrics.sortino.status is MetricStatus.NOT_APPLICABLE
    assert "downside" in metrics.sortino.note


def test_a_flat_excess_series_has_no_sharpe_rather_than_an_infinite_one():
    metrics = _adjusted([0.0002] * 200, 0.0002)
    assert metrics.sharpe.value is None
    assert metrics.sharpe.status is MetricStatus.NOT_APPLICABLE


def test_missing_risk_free_data_makes_the_ratios_unavailable_not_zero():
    """Measuring Sharpe against an assumed zero rate would overstate every
    result. Saying so is the only honest option."""
    series = series_of([0.01, -0.01] * 100)
    ret = return_metrics(series)
    dd = drawdown_metrics(series)
    metrics = risk_adjusted_metrics(
        series,
        daily_risk_free=None,
        annualized_return=ret.annualized,
        max_drawdown=dd.max_drawdown,
    )
    assert metrics.sharpe.status is MetricStatus.UNAVAILABLE
    assert metrics.sortino.status is MetricStatus.UNAVAILABLE
    assert metrics.mean_risk_free.status is MetricStatus.UNAVAILABLE
    assert metrics.sharpe.value is None
    # Calmar needs no rate, so it survives.
    assert metrics.calmar.status is not MetricStatus.UNAVAILABLE


def test_a_short_window_declines_to_state_a_ratio():
    metrics = _adjusted([0.01, -0.01] * ((MIN_DAYS_FOR_RATIO - 2) // 2), 0.0)
    assert metrics.sharpe.status is MetricStatus.INSUFFICIENT_HISTORY


def test_calmar_divides_the_annualized_return_by_the_deepest_drawdown():
    returns = [0.001] * 300 + [-0.05] + [0.001] * 300
    series = series_of(returns)
    ret = return_metrics(series)
    dd = drawdown_metrics(series)
    metrics = risk_adjusted_metrics(
        series,
        daily_risk_free=[0.0] * len(returns),
        mean_annual_risk_free=0.0,
        annualized_return=ret.annualized,
        max_drawdown=dd.max_drawdown,
    )
    assert metrics.calmar.value == pytest.approx(
        ret.annualized.value / abs(dd.max_drawdown.value), rel=1e-12
    )


def test_calmar_is_not_applicable_when_there_was_never_a_drawdown():
    metrics = _adjusted([0.001] * 300, 0.0)
    assert metrics.calmar.value is None
    assert metrics.calmar.status is MetricStatus.NOT_APPLICABLE


# ============================================================ concentration


def test_hhi_is_the_sum_of_squared_weights():
    weights = {"A": 0.5, "B": 0.3, "C": 0.2}
    metrics = concentration_metrics(weights)
    assert metrics.hhi.value == pytest.approx(0.25 + 0.09 + 0.04, abs=1e-15)


def test_effective_holdings_is_the_reciprocal_of_hhi():
    """Four equal positions must read as four effective holdings."""
    metrics = concentration_metrics({c: 0.25 for c in "ABCD"})
    assert metrics.hhi.value == pytest.approx(0.25, abs=1e-15)
    assert metrics.effective_holdings.value == pytest.approx(4.0, abs=1e-12)


def test_a_single_position_is_maximally_concentrated():
    metrics = concentration_metrics({"ONE": 1.0})
    assert metrics.hhi.value == pytest.approx(1.0)
    assert metrics.effective_holdings.value == pytest.approx(1.0)
    assert metrics.largest.value == pytest.approx(1.0)
    assert metrics.largest_ticker == "ONE"


def test_top_five_and_ten_stop_at_the_number_of_holdings():
    metrics = concentration_metrics({c: 1 / 3 for c in "ABC"})
    assert metrics.top_5.value == pytest.approx(1.0, abs=1e-12)
    assert metrics.top_10.value == pytest.approx(1.0, abs=1e-12)


def test_shorts_cannot_cancel_a_book_into_looking_diversified():
    """Signed weights would net to zero and report perfect diversification. Gross
    weights report a two-position book, which is what it is."""
    metrics = concentration_metrics({"LONG": 1.0, "SHORT": -1.0})
    assert metrics.hhi.value == pytest.approx(0.5, abs=1e-15)
    assert metrics.effective_holdings.value == pytest.approx(2.0, abs=1e-12)


def test_an_empty_book_reports_not_applicable_rather_than_dividing_by_zero():
    metrics = concentration_metrics({})
    assert metrics.hhi.value is None
    assert metrics.hhi.status is MetricStatus.NOT_APPLICABLE


# ============================================================ contribution


def _two_asset(policy=RebalancePolicy.QUARTERLY):
    days = sessions(300)
    a = [0.0008 if i % 3 else -0.0015 for i in range(300)]
    b = [-0.0004 if i % 5 else 0.0021 for i in range(300)]
    return build_portfolio_series(
        days=days,
        asset_returns={"A": a, "B": b},
        target_weights={"A": 0.6, "B": 0.4},
        policy=policy,
    )


@pytest.mark.parametrize(
    "policy",
    [RebalancePolicy.NONE, RebalancePolicy.MONTHLY, RebalancePolicy.QUARTERLY],
)
def test_contributions_reconcile_exactly_to_the_compounded_portfolio_return(policy):
    """The reconciliation the architecture asks for. Not "close to" — the linking
    makes it exact to floating-point precision."""
    result = contribution(_two_asset(policy))

    assert result.linked is True
    assert result.total == pytest.approx(result.portfolio_return, abs=1e-12)
    assert abs(result.residual) < 1e-12


def test_an_unlinked_sum_would_not_reconcile_which_is_why_linking_exists():
    """Guards the reason for the convention: the naive sum of daily contributions
    is measurably wrong over a long window, so a test that only checked the naive
    sum would pass while the number on screen was wrong."""
    series = _two_asset()
    naive = sum(sum(series.contributions[t]) for t in series.tickers)
    result = contribution(series)
    assert abs(naive - result.portfolio_return) > abs(result.residual)


def test_a_single_holding_contributes_the_whole_return():
    series = series_of([0.01, -0.02, 0.03] * 50)
    result = contribution(series)
    assert len(result.entries) == 1
    assert result.entries[0].contribution == pytest.approx(
        result.portfolio_return, abs=1e-12
    )
    assert result.entries[0].own_return == pytest.approx(
        result.portfolio_return, abs=1e-12
    )


def test_contributors_and_detractors_split_by_sign_and_rank_by_size():
    days = sessions(120)
    series = build_portfolio_series(
        days=days,
        asset_returns={
            "UP": [0.004] * 120,
            "DOWN": [-0.003] * 120,
            "FLAT": [0.0] * 120,
        },
        target_weights={"UP": 0.4, "DOWN": 0.4, "FLAT": 0.2},
        policy=RebalancePolicy.MONTHLY,
    )
    result = contribution(series)

    assert [c.ticker for c in result.contributors] == ["UP"]
    assert [d.ticker for d in result.detractors] == ["DOWN"]
    assert result.entries[0].ticker == "UP"


def test_a_zero_return_window_still_links():
    """R = 0 makes the linking coefficient a limit rather than a quotient. It
    must not become NaN."""
    days = sessions(4)
    series = build_portfolio_series(
        days=days,
        asset_returns={"A": [0.0] * 4, "B": [0.0] * 4},
        target_weights={"A": 0.5, "B": 0.5},
        policy=RebalancePolicy.NONE,
    )
    result = contribution(series)
    assert result.linked is True
    assert result.total == pytest.approx(0.0, abs=1e-15)


def test_a_total_loss_falls_back_to_the_unlinked_sum_and_says_so():
    days = sessions(3)
    series = build_portfolio_series(
        days=days,
        asset_returns={"A": [0.0, -1.0, 0.0]},
        target_weights={"A": 1.0},
        policy=RebalancePolicy.NONE,
    )
    result = contribution(series)
    assert result.linked is False
    assert "cannot be linked" in result.note
    assert all(math.isfinite(e.contribution) for e in result.entries)


def test_contribution_of_an_empty_window_is_empty_rather_than_an_error():
    result = contribution(series_of([]))
    assert result.entries == []
    assert result.total == 0.0


# ============================================================ no NaN anywhere


@pytest.mark.parametrize(
    "returns",
    [
        [],
        [0.0],
        [0.0] * 400,
        [-1.0] + [0.0] * 399,
        [0.001] * 400,
        [-0.001] * 400,
        [0.5, -0.5] * 200,
    ],
)
def test_no_metric_family_ever_emits_nan_or_infinity(returns):
    """The boundary rule, swept across the degenerate series that produce them:
    flat lines, total losses, zero denominators and empty windows."""
    series = series_of(returns)
    ret = return_metrics(series)
    risk = risk_metrics(series)
    dd = drawdown_metrics(series)
    adjusted = risk_adjusted_metrics(
        series,
        daily_risk_free=[0.0] * len(returns),
        mean_annual_risk_free=0.0,
        annualized_return=ret.annualized,
        max_drawdown=dd.max_drawdown,
    )
    conc = concentration_metrics(series.final_weights())

    everything = (
        ret.all() + risk.all() + dd.all() + adjusted.all() + conc.all()
    )
    for metric in everything:
        assert metric.value is None or math.isfinite(metric.value), metric
        # An absent value always comes with a sentence explaining itself.
        assert metric.value is not None or metric.note, metric


# ============================================================ overflow


#: A return large enough to overflow the wealth path. Impossible from real bars,
#: which is exactly why it is worth a test: the guards below only ever run on data
#: that has already gone wrong, so nothing else would exercise them.
OVERFLOW = 1e300


def test_an_overflowing_series_does_not_report_a_confident_no_drawdown():
    """The worst failure mode available here, guarded explicitly.

    Every IEEE comparison against NaN is False, so `value < 0.0` reads a NaN in
    the underwater curve as "at the peak". Scanning such a curve produced a
    maximum drawdown of exactly 0.00% with status `available` and a note reading
    "the portfolio never closed below a previous peak" — a confidently wrong claim
    about a portfolio whose wealth path had blown up.
    """
    metrics = drawdown_metrics(series_of([OVERFLOW, OVERFLOW, -0.01]))

    assert metrics.max_drawdown.value is None
    assert metrics.max_drawdown.status is MetricStatus.NOT_APPLICABLE
    assert "not a real number" in metrics.max_drawdown.note
    assert metrics.episodes == []
    # And every figure read off the same curve refuses together.
    for metric in metrics.all():
        assert metric.value is None


def test_an_overflowing_series_refuses_to_claim_its_contributions_are_linked():
    """`log1p(inf) / inf` is NaN, which poisoned every contribution while the
    result still reported `linked=True` — a reconciliation guarantee asserted over
    numbers that were not numbers."""
    result = contribution(series_of([OVERFLOW, OVERFLOW, -0.01]))

    assert result.linked is False
    assert "too large to compound" in result.note
    assert math.isfinite(result.total)
    assert math.isfinite(result.portfolio_return)
    assert math.isfinite(result.residual)


def test_a_still_open_drawdown_is_never_ranked_out_of_a_shortened_table():
    """Episodes are ranked deepest first, so a portfolio with deeper history can
    push its current, unrecovered drawdown off a truncated list — hiding the one
    episode with no recovery date and the one a reader most needs."""
    # Three deep, fully recovered falls, then a shallow one still open at the end.
    returns = []
    for _ in range(3):
        returns += [-0.40, 0.40 / 0.60, 0.0]
    returns += [-0.05, 0.0]

    metrics = drawdown_metrics(series_of(returns))
    open_episodes = [e for e in metrics.episodes if not e.recovered]
    assert len(open_episodes) == 1

    shown = metrics.notable(limit=2)
    assert len(shown) == 2
    assert open_episodes[0] in shown, "the unrecovered episode was ranked away"


def test_notable_returns_the_deepest_when_nothing_is_still_open():
    metrics = drawdown_metrics(series_of([-0.20, 0.25, -0.05, 0.06, 0.0]))
    assert all(e.recovered for e in metrics.episodes)
    assert metrics.notable(limit=1) == metrics.episodes[:1]
