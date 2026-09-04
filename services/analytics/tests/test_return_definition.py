"""Annualized return is a geometric CAGR, and total return is not the same thing.

§25 of the mandate. Phase 2 already computed both correctly; nothing here changed
an implementation. These tests exist because "verify the definition" is only worth
anything if the verification is pinned -- an arithmetic average would pass every
existing test on a constant-return series, which is the one input on which the two
definitions agree.

The convention this project uses for elapsed time is **trading days over
`trading_days_per_year`**, not calendar days over 365.25. Every example in the
mandate is reproduced below under that convention, and each comes out exactly as
the mandate states, because "two years" of a constant daily return is 504 trading
days and `(1+r)^(252/504)` is the square root.
"""

from __future__ import annotations

import math
from datetime import date, timedelta

import pytest

from ramos.analytics.metrics import (
    MIN_DAYS_FOR_ANNUALIZED_RETURN,
    return_metrics,
)
from ramos.analytics.stats import annualize_return, compound
from ramos.analytics.types import MetricStatus

TRADING_DAYS = 252


def series(returns):
    """The one object every metric is a function of, with only what these need."""
    from ramos.analytics.types import PortfolioSeries

    days = [date(2015, 1, 2) + timedelta(days=i) for i in range(len(returns))]
    return PortfolioSeries(
        days=tuple(days),
        returns=tuple(returns),
        tickers=(),
        weights={},
        contributions={},
        asset_returns={},
    )


def constant_path(total: float, years: int):
    """A daily return that compounds to exactly `total` over `years` years."""
    n = years * TRADING_DAYS
    daily = (1.0 + total) ** (1.0 / n) - 1.0
    return [daily] * n


# ================================================= the mandate's own examples


@pytest.mark.parametrize(
    "total, years, expected",
    [
        (0.21, 2, 0.10),        # 100 -> 121 over two years is 10%, not 10.5%
        (0.44, 2, 0.20),        # 100 -> 144 over two years is 20%
        (-0.20, 2, -0.105572),  # 100 -> 80 over two years
        (0.10, 1, 0.10),        # one year annualizes to itself
        (0.331, 3, 0.10),       # 100 -> 133.1 over three years
    ],
)
def test_annualized_return_is_the_geometric_cagr(total, years, expected):
    metrics = return_metrics(series(constant_path(total, years)), trading_days_per_year=TRADING_DAYS)
    assert metrics.annualized.value == pytest.approx(expected, abs=1e-6)


def test_the_arithmetic_average_would_give_a_different_answer():
    """The discriminating case, and the reason this file exists.

    100 -> 121 over two years: the geometric answer is 10.00% and dividing the
    total by the number of years gives 10.50%. Any implementation that returned
    the second would pass a test written on a single year.
    """
    metrics = return_metrics(series(constant_path(0.21, 2)), trading_days_per_year=TRADING_DAYS)
    assert metrics.annualized.value == pytest.approx(0.10, abs=1e-9)
    assert metrics.annualized.value != pytest.approx(0.21 / 2, abs=1e-4)


def test_total_return_and_annualized_return_are_different_quantities():
    """§25 and confirmation E. They coincide at one year and nowhere else."""
    two_years = return_metrics(series(constant_path(0.21, 2)), trading_days_per_year=TRADING_DAYS)
    assert two_years.cumulative.value == pytest.approx(0.21, abs=1e-9)
    assert two_years.annualized.value == pytest.approx(0.10, abs=1e-9)
    assert two_years.cumulative.value != pytest.approx(
        two_years.annualized.value, abs=1e-3
    )

    one_year = return_metrics(series(constant_path(0.10, 1)), trading_days_per_year=TRADING_DAYS)
    assert one_year.cumulative.value == pytest.approx(
        one_year.annualized.value, abs=1e-9
    )


def test_total_return_is_the_wealth_ratio_less_one():
    """`VT/V0 - 1`, with V0 = 1 by construction of the series."""
    returns = [0.10, -0.10, 0.05]
    wealth = math.prod(1.0 + r for r in returns)
    metrics = return_metrics(series(returns * 100), trading_days_per_year=TRADING_DAYS)
    assert compound(returns) == pytest.approx(wealth - 1.0, abs=1e-15)
    assert metrics.cumulative.value == pytest.approx(
        math.prod(1.0 + r for r in returns * 100) - 1.0, rel=1e-12
    )


# ================================================= fractional years and edges


def test_a_fractional_year_annualizes_on_the_days_it_actually_has():
    """504 days is two years; 378 is a year and a half, and reads as one."""
    n = 378
    daily = 0.0003
    metrics = return_metrics(series([daily] * n), trading_days_per_year=TRADING_DAYS)
    expected = (1.0 + daily) ** TRADING_DAYS - 1.0
    assert metrics.annualized.value == pytest.approx(expected, rel=1e-12)


def test_the_elapsed_time_convention_is_trading_days_over_the_year_length():
    """Stated as an identity rather than trusted: n days at r annualize to
    `(1+r)^(252/n) - 1` where the exponent's denominator is the observation count.
    """
    returns = [0.001] * 630  # two and a half years
    metrics = return_metrics(series(returns), trading_days_per_year=TRADING_DAYS)
    total = compound(returns)
    assert metrics.annualized.value == pytest.approx(
        (1.0 + total) ** (TRADING_DAYS / len(returns)) - 1.0, rel=1e-15
    )


def test_a_short_window_is_refused_rather_than_extrapolated():
    """Under a year, the growth rate is withheld and the total return is not."""
    n = MIN_DAYS_FOR_ANNUALIZED_RETURN - 1
    metrics = return_metrics(series([0.001] * n), trading_days_per_year=TRADING_DAYS)
    assert metrics.annualized.value is None
    assert metrics.annualized.status is MetricStatus.INSUFFICIENT_HISTORY
    assert metrics.cumulative.value is not None


def test_a_large_positive_return_annualizes_geometrically_too():
    """A tenfold gain over five years is 58.49% a year, not 180%."""
    metrics = return_metrics(series(constant_path(9.0, 5)), trading_days_per_year=TRADING_DAYS)
    assert metrics.annualized.value == pytest.approx(10 ** (1 / 5) - 1.0, abs=1e-6)
    assert metrics.annualized.value == pytest.approx(0.584893, abs=1e-5)


def test_a_total_loss_has_no_growth_rate_rather_than_minus_one():
    metrics = return_metrics(series([0.0] * 251 + [-1.0]), trading_days_per_year=TRADING_DAYS)
    assert metrics.annualized.value is None
    assert metrics.annualized.status is MetricStatus.NOT_APPLICABLE


# ================================= there is still exactly one return engine


def test_the_arithmetic_annualizer_is_not_the_return_metric():
    """`annualize_return` exists and is deliberately a different quantity.

    It is the Sharpe/Sortino numerator -- an arithmetic mean times the period
    count -- and it must never be mistaken for the compounded growth rate. On a
    constant path the two differ, which is what this pins.
    """
    daily = 0.001
    n = 504
    arithmetic = annualize_return(daily, TRADING_DAYS)
    geometric = return_metrics(series([daily] * n), trading_days_per_year=TRADING_DAYS).annualized.value
    assert arithmetic == pytest.approx(daily * TRADING_DAYS, rel=1e-12)
    assert geometric == pytest.approx((1.0 + daily) ** TRADING_DAYS - 1.0, rel=1e-12)
    assert arithmetic != pytest.approx(geometric, rel=1e-3)


def test_no_second_geometric_annualizer_exists_in_the_tree():
    """One return engine, asserted over the source rather than assumed.

    The shape `(1 + x) ** (something / n) - 1` is the CAGR. Exactly one site in
    `ramos/` may contain it, plus the risk-free curve's inverse, which converts an
    annual rate *down* to a daily one and is a different direction of the same
    identity.
    """
    import re
    from pathlib import Path

    import ramos

    root = Path(ramos.__file__).parent
    pattern = re.compile(r"\*\*\s*\(\s*[\w.]+\s*/\s*[\w.()]+\s*\)")
    hits = []
    for path in root.rglob("*.py"):
        if "__pycache__" in str(path):
            continue
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if pattern.search(line):
                hits.append(f"{path.relative_to(root)}:{i}")
    # `analytics/metrics.py` is the engine. `rates/riskfree.py` runs the identity
    # in the other direction, turning an annual rate into a daily one.
    # `jobs/verify_data_spine.py` is an operator report that prints a
    # back-of-envelope figure and feeds nothing; it is allowed by name so a new
    # one cannot appear unnoticed.
    allowed = {
        "analytics/metrics.py",
        "rates/riskfree.py",
        "jobs/verify_data_spine.py",
    }
    unexpected = [h for h in hits if h.rsplit(":", 1)[0].replace("\\", "/")
                  not in allowed]
    assert not unexpected, f"a second annualizer appeared: {unexpected}"


def test_the_comparison_row_quotes_the_engine_rather_than_recomputing():
    """The Model Comparison figure is the cockpit's reading, not a second sum."""
    from pathlib import Path

    from ramos.pipeline import batch

    source = Path(batch.__file__).read_text(encoding="utf-8")
    assert 'annualized_return=_reading(bundle, "annualized_return")' in source
    for forbidden in ("** (1 /", "**(1/", "annualize_return("):
        assert forbidden not in source, forbidden
