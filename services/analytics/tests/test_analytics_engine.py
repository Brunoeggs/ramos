"""The analytics service end to end, without a database.

Everything here goes through `analytics.analyze`, which is the function the API
and the screen both call. These are the tests that catch a family being wired to
the wrong series, a status collapsing into a generic error, or a convention that
stops travelling with its result.
"""

from __future__ import annotations

import math
from datetime import date, timedelta

import pytest

from ramos.analytics import AnalysisStatus, SecurityInput, analyze
from ramos.marketdata.types import AdjustmentBasis, ReturnSeries
from ramos.portfolio.types import (
    ConstructionMode,
    Holding,
    PortfolioDraft,
    RebalancePolicy,
    SecurityFacts,
)
from ramos.portfolio.view import build_view
from ramos.rates.riskfree import RiskFreeCurve

START = date(2015, 1, 1)


def sessions(n: int, start: date = START) -> list[date]:
    out: list[date] = []
    day = start
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


def facts_for(ticker: str, days, *, sector="Information Technology", price=100.0, **kw):
    return SecurityFacts(
        ticker=ticker,
        known=True,
        name=f"{ticker} Inc.",
        sector=sector,
        asset_type=kw.pop("asset_type", "equity"),
        price=price,
        price_day=days[-1] if days else None,
        first_day=days[0] if days else None,
        last_day=days[-1] if days else None,
        ipo_date=days[0] if days else None,
        adjustment_basis="price_return",
        **kw,
    )


def security(ticker, days, returns, *, sector="Information Technology", closes=None, **kw):
    return SecurityInput(
        ticker=ticker,
        series=ReturnSeries(
            ticker=ticker,
            days=tuple(days),
            returns=tuple(returns),
            basis=AdjustmentBasis.TOTAL_RETURN,
            source_basis=AdjustmentBasis.PRICE_RETURN,
            dividends_applied=True,
        ),
        sector=sector,
        asset_type=kw.pop("asset_type", "equity"),
        name=f"{ticker} Inc.",
        closes=closes or {},
        **kw,
    )


def model_view(
    weights: dict[str, float],
    days,
    *,
    policy=RebalancePolicy.QUARTERLY,
    sectors: dict[str, str] | None = None,
    **kw,
):
    """A model portfolio resolved against facts.

    Sector lives on the *view's* facts, not on the `SecurityInput` — that is where
    the engine reads it from, so a test that sets it only on the input would pass
    against the wrong source.
    """
    sectors = sectors or {}
    draft = PortfolioDraft(
        name="Test book",
        holdings=tuple(Holding(ticker=t, target_weight=w) for t, w in weights.items()),
        construction_mode=ConstructionMode.WEIGHT_MODEL,
        rebalance_policy=policy,
        **kw,
    )
    return build_view(
        draft,
        {
            t: facts_for(t, days, sector=sectors.get(t, "Information Technology"))
            for t in weights
        },
    )


def flat_curve(rate: float = 0.02) -> RiskFreeCurve:
    return RiskFreeCurve([(date(2000, 1, 1), rate)], tenor="3month")


# ============================================================ the happy path


def _two_year_book():
    days = sessions(520)
    up = [0.0006] * 520
    down = [(-1) ** i * 0.004 + 0.0002 for i in range(520)]
    view = model_view({"AAA": 0.6, "BBB": 0.4}, days, sectors={"BBB": "Health Care"})
    securities = {
        "AAA": security("AAA", days, up),
        "BBB": security("BBB", days, down, sector="Health Care"),
    }
    return view, securities, days


def test_a_valid_portfolio_produces_every_metric_family():
    view, securities, _ = _two_year_book()
    result = analyze(view, securities, risk_free=flat_curve())

    assert result.status is AnalysisStatus.OK
    assert result.returns and result.risk and result.drawdown
    assert result.risk_adjusted and result.concentration and result.contribution
    assert result.returns.cumulative.is_available
    assert result.risk.volatility.is_available
    assert result.risk_adjusted.sharpe.is_available
    assert result.has_series


def test_every_family_reads_the_same_series_object():
    """The architectural guarantee. Volatility, drawdown and contribution must be
    consistent because they are functions of one object, not three rebuildings of
    the same history."""
    view, securities, _ = _two_year_book()
    result = analyze(view, securities, risk_free=flat_curve())

    series = result.series
    assert len(series) == result.window.observations
    assert len(result.drawdown.curve) == len(series)
    # Contribution reconciles to the cumulative return the return family reports.
    assert result.contribution.portfolio_return == pytest.approx(
        result.returns.cumulative.value, abs=1e-12
    )
    assert result.contribution.total == pytest.approx(
        result.returns.cumulative.value, abs=1e-12
    )


def test_the_window_names_the_holding_that_constrains_it():
    """A late listing shortens the window for everything, and the screen has to be
    able to say which holding did it."""
    days = sessions(520)
    late = days[300:]
    view = model_view({"OLD": 0.5, "NEW": 0.5}, days)
    result = analyze(
        view,
        {
            "OLD": security("OLD", days, [0.001] * 520),
            "NEW": security("NEW", late, [0.001] * len(late)),
        },
        risk_free=flat_curve(),
    )

    assert result.status is AnalysisStatus.OK
    assert result.window.start == late[0]
    assert result.window.constraining == ("NEW",)
    assert result.window.observations == len(late)


def test_sessions_only_some_holdings_traded_are_dropped_not_filled():
    """No forward fill, ever: a carried price adds a zero-return day that did not
    happen and flatters volatility."""
    days = sessions(300)
    partial = days[:150] + days[151:]
    view = model_view({"FULL": 0.5, "GAPPY": 0.5}, days)
    result = analyze(
        view,
        {
            "FULL": security("FULL", days, [0.001] * 300),
            "GAPPY": security("GAPPY", partial, [0.001] * len(partial)),
        },
        risk_free=flat_curve(),
    )

    assert result.window.observations == 299
    assert result.window.dropped_days == 1
    codes = {d.code for d in result.diagnostics}
    assert "days_dropped" in codes


def test_exposure_aggregates_signed_weight_by_sector_and_asset_type():
    view, securities, _ = _two_year_book()
    result = analyze(view, securities, risk_free=flat_curve())

    assert set(result.exposure) == {"sector", "asset_type"}
    assert sum(result.exposure["sector"].values()) == pytest.approx(1.0, abs=1e-9)
    assert set(result.exposure["sector"]) == {"Information Technology", "Health Care"}


def test_an_etf_is_exposed_at_its_own_level_and_not_decomposed():
    """Look-through is Phase 4. An ETF contributes its own weight to its own
    bucket here, and approximating its constituents would change concentration in
    a way nobody could audit."""
    days = sessions(300)
    draft = PortfolioDraft(
        name="With an index fund",
        holdings=(Holding("SPY", 0.5), Holding("AAA", 0.5)),
        construction_mode=ConstructionMode.WEIGHT_MODEL,
    )
    view = build_view(
        draft,
        {
            "SPY": facts_for("SPY", days, sector="Unclassified", asset_type="etf"),
            "AAA": facts_for("AAA", days),
        },
    )
    result = analyze(
        view,
        {
            "SPY": security(
                "SPY", days, [0.0004] * 300, sector="Unclassified", asset_type="etf"
            ),
            "AAA": security("AAA", days, [0.0006] * 300),
        },
        risk_free=flat_curve(),
    )

    assert result.exposure["asset_type"]["etf"] == pytest.approx(0.5, abs=1e-9)
    assert result.exposure["sector"]["Unclassified"] == pytest.approx(0.5, abs=1e-9)


# ============================================================ share quantities


def test_share_quantities_are_valued_at_prices_from_the_first_shared_day():
    """Share mode does not treat quantities as weights. It values them at real
    prices on a stated day and then runs the identical engine."""
    days = sessions(300)
    closes_a = {d: 10.0 for d in days}
    closes_b = {d: 40.0 for d in days}

    draft = PortfolioDraft(
        name="Actual book",
        holdings=(Holding("AAA", quantity=100.0), Holding("BBB", quantity=50.0)),
        construction_mode=ConstructionMode.POSITION_ACTUAL,
        rebalance_policy=RebalancePolicy.NONE,
    )
    view = build_view(
        draft,
        {
            "AAA": facts_for("AAA", days, price=10.0),
            "BBB": facts_for("BBB", days, price=40.0),
        },
    )
    result = analyze(
        view,
        {
            "AAA": security("AAA", days, [0.0] * 300, closes=closes_a),
            "BBB": security("BBB", days, [0.0] * 300, closes=closes_b),
        },
        risk_free=flat_curve(),
    )

    assert result.status is AnalysisStatus.OK
    assert result.conventions.valuation_basis == "share_quantities_net_asset_value"
    assert result.conventions.valuation_day == days[0]
    weights = {h.ticker: h.target_weight for h in result.holdings}
    assert weights["AAA"] == pytest.approx(1000 / 3000, abs=1e-12)
    assert weights["BBB"] == pytest.approx(2000 / 3000, abs=1e-12)


def test_a_model_portfolio_stamps_target_weights_as_its_valuation_basis():
    view, securities, _ = _two_year_book()
    result = analyze(view, securities, risk_free=flat_curve())
    assert result.conventions.valuation_basis == "target_weights"
    assert result.conventions.valuation_day is None


def test_holding_shares_untouched_reproduces_revaluing_the_share_counts():
    """The economic check on share mode, run through the whole service."""
    days = sessions(4)
    prices_a = [10.0, 11.0, 12.0, 9.0]
    prices_b = [40.0, 40.0, 44.0, 44.0]
    closes_a = dict(zip(days, prices_a))
    closes_b = dict(zip(days, prices_b))
    returns_a = [0.0] + [prices_a[i] / prices_a[i - 1] - 1 for i in range(1, 4)]
    returns_b = [0.0] + [prices_b[i] / prices_b[i - 1] - 1 for i in range(1, 4)]

    draft = PortfolioDraft(
        name="Actual book",
        holdings=(Holding("AAA", quantity=100.0), Holding("BBB", quantity=50.0)),
        construction_mode=ConstructionMode.POSITION_ACTUAL,
        rebalance_policy=RebalancePolicy.NONE,
    )
    view = build_view(
        draft,
        {
            "AAA": facts_for("AAA", days, price=prices_a[-1]),
            "BBB": facts_for("BBB", days, price=prices_b[-1]),
        },
    )
    result = analyze(
        view,
        {
            "AAA": security("AAA", days, returns_a, closes=closes_a),
            "BBB": security("BBB", days, returns_b, closes=closes_b),
        },
        risk_free=flat_curve(),
    )

    book = [100 * a + 50 * b for a, b in zip(prices_a, prices_b)]
    expected = book[-1] / book[0] - 1.0
    assert result.returns.cumulative.value == pytest.approx(expected, abs=1e-12)


# ============================================================ failure modes


def test_an_invalid_portfolio_is_refused_by_name_and_still_shows_its_composition():
    """Weights that do not total 100% have no analysable history, but the book is
    still describable — so exposure and concentration survive the refusal."""
    days = sessions(300)
    view = model_view({"AAA": 0.6, "BBB": 0.1}, days)
    result = analyze(
        view,
        {
            "AAA": security("AAA", days, [0.001] * 300),
            "BBB": security("BBB", days, [0.001] * 300),
        },
        risk_free=flat_curve(),
    )

    assert result.status is AnalysisStatus.PORTFOLIO_INVALID
    assert result.returns is None
    assert result.has_composition
    assert result.concentration.hhi.is_available
    assert result.exposure["sector"]


def test_a_quarantined_basis_blocks_the_analysis_and_names_the_holding():
    """The data spine's quarantine reaches the analytics layer as its own status.
    Dropping the holding and reporting the rest would analyse a portfolio nobody
    saved."""
    days = sessions(300)
    view = model_view({"GOOD": 0.5, "MURKY": 0.5}, days)
    result = analyze(
        view,
        {
            "GOOD": security("GOOD", days, [0.001] * 300),
            "MURKY": SecurityInput(
                ticker="MURKY",
                problem="quarantined_basis",
                problem_note="MURKY: adjustment basis is UNKNOWN.",
            ),
        },
        risk_free=flat_curve(),
    )

    assert result.status is AnalysisStatus.DATA_QUALITY_BLOCKED
    assert "MURKY" in result.message
    assert result.returns is None
    assert result.has_composition
    assert any(d.code == "quarantined_basis" for d in result.diagnostics)


def test_a_holding_with_no_stored_history_blocks_the_analysis_by_name():
    days = sessions(300)
    view = model_view({"GOOD": 0.5, "EMPTY": 0.5}, days)
    result = analyze(
        view,
        {
            "GOOD": security("GOOD", days, [0.001] * 300),
            "EMPTY": SecurityInput(
                ticker="EMPTY",
                problem="no_history",
                problem_note="EMPTY has no stored bars.",
            ),
        },
        risk_free=flat_curve(),
    )

    assert result.status is AnalysisStatus.NO_HISTORY
    assert "EMPTY" in result.message
    assert result.has_composition


def test_non_overlapping_histories_are_reported_as_such():
    early = sessions(100, date(2010, 1, 1))
    late = sessions(100, date(2020, 1, 1))
    view = model_view({"EARLY": 0.5, "LATE": 0.5}, early)
    result = analyze(
        view,
        {
            "EARLY": security("EARLY", early, [0.001] * 100),
            "LATE": security("LATE", late, [0.001] * 100),
        },
        risk_free=flat_curve(),
    )

    assert result.status is AnalysisStatus.INSUFFICIENT_HISTORY
    assert result.returns is None


def test_a_threshold_policy_with_no_tolerance_fails_as_an_unsupported_policy():
    """Rather than silently falling back to buy-and-hold and labelling the answer
    with the policy that was asked for."""
    days = sessions(300)
    view = model_view({"AAA": 1.0}, days, policy=RebalancePolicy.THRESHOLD)
    # Validation would normally catch this; the engine must not depend on that.
    object.__setattr__(view.validation, "issues", ())
    result = analyze(
        view, {"AAA": security("AAA", days, [0.001] * 300)}, risk_free=flat_curve()
    )
    assert result.status is AnalysisStatus.UNSUPPORTED_POLICY


def test_a_failed_analysis_still_states_the_conventions_it_would_have_used():
    days = sessions(300)
    view = model_view({"AAA": 0.6, "BBB": 0.1}, days)
    result = analyze(view, {}, risk_free=flat_curve())
    assert result.conventions.rebalance_policy == "quarterly"
    assert result.conventions.engine_version
    assert result.conventions.config_hash()


# ============================================================ conventions


def test_the_stamp_records_the_policy_and_the_rebalances_it_produced():
    view, securities, days = _two_year_book()
    result = analyze(view, securities, risk_free=flat_curve())

    stamp = result.conventions
    assert stamp.rebalance_policy == "quarterly"
    assert stamp.rebalance_count == len(result.series.rebalance_days)
    assert stamp.first_rebalance == result.series.rebalance_days[0]
    assert stamp.window_start == result.window.start
    assert stamp.observations == result.window.observations


@pytest.mark.parametrize(
    "change",
    [
        {"policy": RebalancePolicy.NONE},
        {"policy": RebalancePolicy.ANNUAL},
    ],
)
def test_changing_the_rebalance_policy_changes_the_hash_and_the_numbers(change):
    """The cache key has to cover everything that moves a number, or a stored
    result gets served for a configuration that would not produce it."""
    days = sessions(520)
    returns = {
        "AAA": [0.002 if i % 2 else -0.001 for i in range(520)],
        "BBB": [-0.001 if i % 3 else 0.003 for i in range(520)],
    }
    securities = {
        "AAA": security("AAA", days, returns["AAA"]),
        "BBB": security("BBB", days, returns["BBB"]),
    }

    baseline = analyze(
        model_view({"AAA": 0.6, "BBB": 0.4}, days), securities, risk_free=flat_curve()
    )
    altered = analyze(
        model_view({"AAA": 0.6, "BBB": 0.4}, days, **change),
        securities,
        risk_free=flat_curve(),
    )

    assert baseline.conventions.config_hash() != altered.conventions.config_hash()
    assert baseline.returns.cumulative.value != altered.returns.cumulative.value


def test_changing_the_annualization_factor_changes_the_hash():
    view, securities, _ = _two_year_book()
    a = analyze(view, securities, risk_free=flat_curve(), trading_days_per_year=252)
    b = analyze(view, securities, risk_free=flat_curve(), trading_days_per_year=260)
    assert a.conventions.config_hash() != b.conventions.config_hash()
    assert a.risk.volatility.value != b.risk.volatility.value


def test_the_same_inputs_and_config_give_the_same_hash():
    view, securities, _ = _two_year_book()
    a = analyze(view, securities, risk_free=flat_curve())
    b = analyze(view, securities, risk_free=flat_curve())
    assert a.conventions.config_hash() == b.conventions.config_hash()
    assert a.returns.cumulative.value == b.returns.cumulative.value


def test_the_result_is_pinned_to_a_version_not_to_the_portfolio():
    view, securities, _ = _two_year_book()
    result = analyze(
        view,
        securities,
        risk_free=flat_curve(),
        portfolio_version_id="6f1c0a3e-0000-4000-8000-000000000001",
        portfolio_version_no=3,
    )
    assert result.conventions.portfolio_version_no == 3
    assert result.conventions.portfolio_version_id.endswith("0001")


def test_extrapolated_rate_days_are_counted_and_disclosed():
    """The curve ends before the window does, so the last stretch carries the
    nearest observation rather than a measured one. That count is a fact the
    stamp has to carry."""
    days = sessions(300)
    view = model_view({"AAA": 1.0}, days)
    curve = RiskFreeCurve([(days[0], 0.02), (days[100], 0.03)], tenor="3month")
    result = analyze(
        view, {"AAA": security("AAA", days, [0.001] * 300)}, risk_free=curve
    )
    assert result.conventions.risk_free_extrapolated_days == 199


# ============================================================ risk-free


def test_without_a_curve_the_ratios_are_unavailable_and_say_why():
    view, securities, _ = _two_year_book()
    result = analyze(view, securities, risk_free=None)

    assert result.status is AnalysisStatus.OK
    assert result.risk_adjusted.sharpe.value is None
    assert result.risk_adjusted.sharpe.status.value == "unavailable"
    # And everything that does not need a rate still works.
    assert result.returns.cumulative.is_available
    assert result.risk.volatility.is_available
    assert result.drawdown.max_drawdown.is_available
    assert any(d.code == "no_risk_free" for d in result.diagnostics)


def test_an_empty_curve_is_treated_as_no_curve_rather_than_as_a_zero_rate():
    view, securities, _ = _two_year_book()
    result = analyze(view, securities, risk_free=RiskFreeCurve([], tenor="3month"))
    assert result.risk_adjusted.sharpe.status.value == "unavailable"


# ============================================================ the sweep


def test_no_analysis_ever_emits_a_value_that_cannot_be_serialized():
    """Swept over the degenerate books that produce NaN and infinity: a flat
    series, a single holding, a book that only loses."""
    days = sessions(300)
    for weights, returns in (
        ({"AAA": 1.0}, {"AAA": [0.0] * 300}),
        ({"AAA": 1.0}, {"AAA": [-0.002] * 300}),
        ({"AAA": 0.5, "BBB": 0.5}, {"AAA": [0.0] * 300, "BBB": [0.0] * 300}),
    ):
        view = model_view(weights, days)
        result = analyze(
            view,
            {t: security(t, days, r) for t, r in returns.items()},
            risk_free=flat_curve(),
        )
        assert result.status is AnalysisStatus.OK
        families = (
            result.returns.all()
            + result.risk.all()
            + result.drawdown.all()
            + result.risk_adjusted.all()
            + result.concentration.all()
        )
        for metric in families:
            assert metric.value is None or math.isfinite(metric.value), metric
            assert metric.value is not None or metric.note, metric
