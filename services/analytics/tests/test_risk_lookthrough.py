"""ETF look-through, the residual bucket, and the what-if engine.

The residual is the point of this file. Finding 04 established that the vendor
truncates holdings at 250 rows with no pagination, and measurement against the live
API while building Phase 4 confirmed it: SPY discloses 250 of 503 holdings covering
91.24%, and IWM discloses 250 of 1,941 covering **43.87%**. A look-through that
renormalized those to 100% would be claiming knowledge of more than half of IWM that
it does not have. Several tests here exist purely to make that impossible.
"""

from __future__ import annotations

import math
from datetime import date, timedelta

import pytest

from ramos.pipeline.riskdata import parse_fund_holdings, parse_volatility
from ramos.risk.forward import VolatilityPoint, forward_risk
from ramos.risk.lookthrough import (
    Constituent,
    FundHoldings,
    concentration_shift,
    expand,
)
from ramos.risk.whatif import (
    Funding,
    WeightChange,
    apply_changes,
    sensitivity,
    what_if,
)
from tests.risk_fixtures import factor_returns, loaded_on, state_from

TODAY = date(2026, 8, 18)


def fund(ticker, holdings, *, residual=0.0, as_of=TODAY, reported=None):
    constituents = tuple(
        Constituent(ticker=t, weight=w, kind=k)
        for t, w, k in (
            (h[0], h[1], h[2] if len(h) > 2 else "stock") for h in holdings
        )
    )
    disclosed = math.fsum(c.weight for c in constituents)
    return FundHoldings(
        ticker=ticker,
        as_of=as_of,
        constituents=constituents,
        disclosed_weight=disclosed,
        residual_weight=residual if residual else max(0.0, 1.0 - disclosed),
        reported_count=reported,
        disclosed_count=len(constituents),
        available=True,
    )


# ============================================================ look-through


def test_a_fully_disclosed_fund_leaves_no_residual():
    funds = {"XYZ": fund("XYZ", [("AAA", 0.6), ("BBB", 0.4)])}
    look = expand({"XYZ": 1.0}, funds, today=TODAY)

    assert look.residual_weight == pytest.approx(0.0, abs=1e-12)
    assert {e.ticker for e in look.exposures} == {"AAA", "BBB"}
    assert look.reconciled


def test_a_partially_disclosed_fund_keeps_its_residual_as_a_position():
    """The IWM case at the scale it actually occurs: 43.87% disclosed. Scaling
    the known holdings up to 100% would assert that the missing 56% resembles the
    part that is known, and it does not — the undisclosed tail is by construction
    the fund's smallest positions."""
    funds = {"IWM": fund("IWM", [("AAA", 0.30), ("BBB", 0.1387)], reported=1941)}
    look = expand({"IWM": 1.0}, funds, today=TODAY)

    assert look.residual_weight == pytest.approx(0.5613, abs=1e-4)
    total = math.fsum(e.effective for e in look.exposures) + look.residual_weight
    assert total == pytest.approx(1.0, abs=1e-12)
    assert look.reconciled


def test_known_exposure_plus_residual_equals_the_original_position():
    """The reconciliation identity, on a mixed book. Nothing may be lost between
    what went in and what came out."""
    funds = {"SPY": fund("SPY", [("AAPL", 0.07), ("MSFT", 0.06)], reported=503)}
    weights = {"AAPL": 0.20, "SPY": 0.50, "KO": 0.30}
    look = expand(weights, funds, today=TODAY)

    incoming = math.fsum(weights.values())
    outgoing = math.fsum(e.effective for e in look.exposures) + look.residual_weight
    assert outgoing == pytest.approx(incoming, abs=1e-12)
    assert look.reconciliation == pytest.approx(0.0, abs=1e-12)


def test_a_directly_held_name_is_amplified_by_a_fund_that_also_holds_it():
    """The architecture's own example: holding AAPL and SPY together means owning
    more AAPL than the holdings table says."""
    funds = {"SPY": fund("SPY", [("AAPL", 0.07)], reported=503)}
    look = expand({"AAPL": 0.20, "SPY": 0.20}, funds, today=TODAY)
    aapl = next(e for e in look.exposures if e.ticker == "AAPL")

    assert aapl.direct == pytest.approx(0.20, abs=1e-12)
    assert aapl.indirect == pytest.approx(0.014, abs=1e-12)
    assert aapl.effective == pytest.approx(0.214, abs=1e-12)
    assert aapl in look.amplified


def test_a_fund_with_no_stored_holdings_stays_opaque_rather_than_vanishing():
    """Unavailable is not zero. A fund nothing is known about keeps its own
    weight and is named, rather than quietly contributing nothing."""
    funds = {"MYST": FundHoldings(ticker="MYST", available=False)}
    look = expand({"MYST": 0.4, "AAA": 0.6}, funds, today=TODAY)

    assert "MYST" in look.opaque
    assert next(e for e in look.exposures if e.ticker == "MYST").effective == 0.4
    assert look.reconciled


def test_a_short_in_a_fund_is_a_short_in_everything_it_holds():
    """Signs propagate. Taking absolute values would report a short index
    position as ownership of five hundred companies."""
    funds = {"SPY": fund("SPY", [("AAPL", 0.5), ("MSFT", 0.5)])}
    look = expand({"SPY": -0.30}, funds, today=TODAY)

    for exposure in look.exposures:
        assert exposure.effective < 0
    assert math.fsum(e.effective for e in look.exposures) == pytest.approx(
        -0.30, abs=1e-12
    )


def test_stale_holdings_are_flagged_rather_than_treated_as_current():
    funds = {"OLD": fund("OLD", [("AAA", 1.0)], as_of=TODAY - timedelta(days=200))}
    look = expand({"OLD": 1.0}, funds, today=TODAY)

    assert "OLD" in look.stale
    assert any("older than" in w for w in look.warnings)


def test_holdings_with_no_as_of_date_are_treated_as_stale():
    funds = {"NODATE": fund("NODATE", [("AAA", 1.0)], as_of=None)}
    look = expand({"NODATE": 1.0}, funds, today=TODAY)

    assert "NODATE" in look.stale


def test_a_fund_that_contains_itself_is_not_followed_round():
    """A cycle. Without the guard this is an infinite loop rather than a wrong
    number, which is the one failure mode worse than a wrong number."""
    funds = {
        "A": fund("A", [("B", 1.0, "etf")]),
        "B": fund("B", [("A", 1.0, "etf")]),
    }
    look = expand({"A": 1.0}, funds, today=TODAY, max_depth=3)

    assert look.reconciled
    assert look.residual_weight > 0


def test_a_fund_reached_twice_is_expanded_once():
    """Two paths to the same fund must not double-count its constituents."""
    funds = {
        "OUTER": fund("OUTER", [("INNER", 0.5, "etf"), ("AAA", 0.5)]),
        "INNER": fund("INNER", [("BBB", 1.0)]),
    }
    look = expand({"OUTER": 0.5, "INNER": 0.5}, funds, today=TODAY, max_depth=2)

    incoming = 1.0
    outgoing = math.fsum(e.effective for e in look.exposures) + look.residual_weight
    assert outgoing == pytest.approx(incoming, abs=1e-12)


def test_nested_funds_beyond_the_depth_limit_become_residual():
    """v1 looks through one level. A constituent that is itself a fund is carried
    as residual rather than half-expanded, and the total still adds up."""
    funds = {
        "OUTER": fund("OUTER", [("INNER", 0.6, "etf"), ("AAA", 0.4)]),
        "INNER": fund("INNER", [("BBB", 1.0)]),
    }
    look = expand({"OUTER": 1.0}, funds, today=TODAY, max_depth=1)

    tickers = {e.ticker for e in look.exposures}
    assert "BBB" not in tickers
    assert look.reconciled


def test_look_through_reports_its_provenance():
    funds = {"SPY": fund("SPY", [("AAA", 0.9)], reported=503)}
    look = expand({"SPY": 1.0}, funds, today=TODAY)

    assert ("SPY", TODAY.isoformat()) in look.sources
    assert "current rather than historical" in look.note


def test_a_fund_is_replaced_by_what_it_holds_which_can_reduce_the_name_count():
    """Look-through does not always add names. A fund whose constituents are
    already held directly disappears into them, so five holdings become four —
    and the four are each larger than they looked. Both effects are real and the
    concentration figures carry them."""
    funds = {"SPY": fund("SPY", [("AAPL", 0.07), ("MSFT", 0.06)], reported=503)}
    weights = {"AAPL": 0.2, "MSFT": 0.2, "KO": 0.2, "JNJ": 0.2, "SPY": 0.2}
    look = expand(weights, funds, today=TODAY)
    shift = concentration_shift(look, weights)

    assert "SPY" not in {e.ticker for e in look.exposures}
    assert shift["names_direct"] == 5
    assert shift["names_effective"] == 4
    assert shift["direct"] is not None and shift["effective"] is not None
    # And the residual from the fund's undisclosed 87% is still carried.
    assert look.residual_weight > 0
    assert look.reconciled


def test_a_fund_of_unheld_names_widens_the_book():
    """The other direction, on the same mechanism."""
    funds = {"XYZ": fund("XYZ", [("PPP", 0.5), ("QQQ", 0.5)])}
    weights = {"AAA": 0.5, "XYZ": 0.5}
    shift = concentration_shift(expand(weights, funds, today=TODAY), weights)

    assert shift["names_direct"] == 2
    assert shift["names_effective"] == 3


# ============================================================ vendor parsing


def test_vendor_weights_arrive_as_percentages_and_are_converted_once():
    """SPY's NVDA row reads "8.136691", meaning 8.14% of the fund. Everything in
    this codebase is fractions; the conversion happens here and nowhere else."""
    rows = [
        {"ticker": "NVDA", "weight": "8.136691", "updated": "2026-08-14"},
        {"ticker": "AAPL", "weight": "6.5", "updated": "2026-08-14"},
    ]
    holdings = parse_fund_holdings("SPY", rows, {"holdings_count": 503})

    assert holdings.constituents[0].weight == pytest.approx(0.08136691, abs=1e-12)
    assert holdings.disclosed_weight == pytest.approx(0.14636691, abs=1e-12)


def test_the_residual_is_computed_from_the_weights_not_from_the_row_count():
    """A fund truncated at 250 of 503 rows and one that simply does not publish
    its last two percent are different situations, and only the returned weights
    can tell them apart."""
    rows = [{"ticker": f"S{i}", "weight": "0.36", "updated": "2026-08-14"} for i in range(250)]
    holdings = parse_fund_holdings("SPY", rows, {"holdings_count": 503})

    assert holdings.disclosed_weight == pytest.approx(0.90, abs=1e-9)
    assert holdings.residual_weight == pytest.approx(0.10, abs=1e-9)
    assert holdings.truncated


def test_a_fund_whose_weights_overshoot_has_no_negative_residual():
    rows = [{"ticker": "A", "weight": "60"}, {"ticker": "B", "weight": "41"}]
    holdings = parse_fund_holdings("X", rows, {})

    assert holdings.residual_weight == 0.0


def test_the_as_of_date_comes_from_the_rows_not_from_the_fetch_time():
    """A vendor republishing yesterday's composition should not have it recorded
    as today's."""
    rows = [
        {"ticker": "A", "weight": "50", "updated": "2026-08-10"},
        {"ticker": "B", "weight": "50", "updated": "2026-08-12"},
    ]
    assert parse_fund_holdings("X", rows, {}).as_of == date(2026, 8, 12)


def test_a_missing_realized_leg_stays_missing():
    """The newest ~30 rows have no realized volatility because the window that
    reading was pricing has not closed. A zero there would read as "the market was
    perfectly calm", which is the most dangerous possible wrong answer."""
    rows = [
        {"date": "2026-08-01", "implied_volatility": "0.22", "realized_volatility": "0.19"},
        {"date": "2026-08-18", "implied_volatility": "0.24", "realized_volatility": None},
    ]
    points = parse_volatility(rows)

    assert points[1].realized is None
    assert points[1].implied == pytest.approx(0.24, abs=1e-12)
    assert not points[1].paired
    assert points[0].variance_risk_premium == pytest.approx(0.03, abs=1e-12)


# ============================================================ forward risk


def series(n, *, implied=0.25, realized=0.20, end=TODAY, tail_unpaired=30):
    """A volatility series shaped like the vendor's: the newest rows unpaired."""
    out = []
    for i in range(n):
        day = end - timedelta(days=n - i - 1)
        unpaired = i >= n - tail_unpaired
        out.append(
            VolatilityPoint(
                day=day,
                implied=implied,
                realized=None if unpaired else realized,
            )
        )
    return out


def test_forward_risk_reports_coverage_rather_than_implying_completeness():
    """A reading covering 40% of a book is a different claim from one covering
    all of it, and the denominator is stated."""
    result = forward_risk(
        {"A": 0.6, "B": 0.4}, {"A": series(200)}, today=TODAY
    )

    assert result.covered_weight == pytest.approx(0.6, abs=1e-12)
    assert "B" in result.uncovered
    assert any("no stored implied volatility" in w for w in result.warnings)


def test_a_security_with_no_data_is_unavailable_rather_than_zero():
    result = forward_risk({"A": 1.0}, {}, today=TODAY)
    row = result.securities[0]

    assert row.implied is None
    assert row.status.value == "unavailable"
    assert not result.available


def test_the_average_premium_needs_enough_completed_pairs():
    result = forward_risk(
        {"A": 1.0}, {"A": series(50, tail_unpaired=30)}, today=TODAY, minimum_pairs=60
    )
    row = result.securities[0]

    assert row.average_premium is None
    assert row.implied is not None
    assert "completed implied-versus-realized pairs" in row.note


def test_the_premium_is_implied_minus_subsequently_realized():
    result = forward_risk(
        {"A": 1.0},
        {"A": series(200, implied=0.25, realized=0.20, tail_unpaired=30)},
        today=TODAY,
    )

    assert result.securities[0].average_premium == pytest.approx(0.05, abs=1e-12)


def test_a_stale_reading_is_not_counted_as_covered():
    old = series(200, end=TODAY - timedelta(days=60))
    result = forward_risk({"A": 1.0}, {"A": old}, today=TODAY)

    assert "A" in result.stale
    assert result.covered_weight == 0.0
    assert not result.available


def test_no_portfolio_implied_volatility_is_offered():
    """A weighted average of constituent implieds ignores correlation entirely and
    overstates any diversified book by exactly the amount diversification is
    worth. The refusal is in the payload, not only in prose."""
    payload = forward_risk({"A": 1.0}, {"A": series(200)}, today=TODAY).as_dict()

    assert payload["portfolio_implied"] is None
    assert "implied correlations" in payload["portfolio_implied_reason"]


def test_coverage_is_measured_on_gross_so_a_hedge_does_not_cancel_it():
    result = forward_risk(
        {"A": 1.0, "B": -1.0}, {"A": series(200), "B": series(200)}, today=TODAY
    )

    assert result.covered_weight == pytest.approx(1.0, abs=1e-12)


# ============================================================ what-if


def whatif_state(**weights):
    factor = factor_returns(750, seed=11)
    columns = {
        "A": loaded_on(factor, 1.1, noise=0.006, seed=1),
        "B": loaded_on(factor, 0.9, noise=0.005, seed=2),
        "H": loaded_on(factor, 1.0, noise=0.002, seed=3),
    }
    return state_from(columns, weights)


def test_the_base_state_is_never_mutated():
    """A slider that edited the base state would leave every other figure on the
    screen describing a portfolio the user never saved."""
    base = whatif_state(A=0.5, B=0.5)
    before = (base.weights, base.cash_weight, base.covariance.cells)

    what_if(base, [WeightChange("A", 0.25)], funding=Funding.CASH)

    assert (base.weights, base.cash_weight, base.covariance.cells) == before


def test_a_weight_only_change_reuses_the_covariance_matrix():
    """Not merely an equal matrix — the same object. Recomputing would burn 160 ms
    per slider movement to arrive at exactly the same numbers."""
    base = whatif_state(A=0.5, B=0.5)
    child = base.with_weights((0.6, 0.4, 0.0))

    assert child.covariance is base.covariance
    assert child.correlation is base.correlation


def test_funding_from_cash_changes_total_exposure():
    base = whatif_state(A=0.5, B=0.5)
    result = what_if(base, [WeightChange("A", 0.10)], funding=Funding.CASH)

    assert result.gross_after == pytest.approx(1.10, abs=1e-12)
    assert result.cash_after == pytest.approx(-0.10, abs=1e-12)
    assert any("borrowing" in w for w in result.warnings)


def test_funding_pro_rata_holds_total_exposure():
    base = whatif_state(A=0.5, B=0.5)
    result = what_if(base, [WeightChange("A", 0.10)], funding=Funding.PRO_RATA)

    assert result.gross_after == pytest.approx(1.0, abs=1e-12)
    assert result.cash_after == pytest.approx(0.0, abs=1e-12)


def test_the_two_funding_policies_give_different_answers():
    """Which is the whole reason the policy is an input rather than a default.
    Adding from cash raises exposure and adds risk almost unopposed; taking it
    from the other holdings is a reallocation."""
    base = whatif_state(A=0.5, B=0.5)
    from_cash = what_if(base, [WeightChange("A", 0.10)], funding=Funding.CASH)
    pro_rata = what_if(base, [WeightChange("A", 0.10)], funding=Funding.PRO_RATA)

    assert from_cash.volatility_after != pro_rata.volatility_after
    assert from_cash.volatility_delta > pro_rata.volatility_delta


def test_the_funding_policy_is_stamped_on_the_derived_state():
    base = whatif_state(A=0.5, B=0.5)
    child = base.with_weights((0.6, 0.4, 0.0), funding="pro_rata")

    assert child.conventions.what_if_funding == "pro_rata"
    assert base.conventions.what_if_funding is None


def test_funding_from_a_named_source_moves_only_that_holding():
    base = whatif_state(A=0.4, B=0.4, H=0.2)
    weights, cash = apply_changes(
        base, [WeightChange("A", 0.10)], funding=Funding.SOURCE, source="H"
    )
    by_ticker = dict(zip(base.tickers, weights))

    assert by_ticker["A"] == pytest.approx(0.5, abs=1e-12)
    assert by_ticker["H"] == pytest.approx(0.1, abs=1e-12)
    assert by_ticker["B"] == pytest.approx(0.4, abs=1e-12)


def test_adding_a_hedge_lowers_modeled_risk_while_raising_exposure():
    """The case a naive model gets backwards, driven through the slider path."""
    base = whatif_state(A=0.5, B=0.5)
    result = what_if(base, [WeightChange("H", -0.40)], funding=Funding.CASH)

    assert result.volatility_delta < 0
    assert result.gross_after > result.gross_before


def test_a_change_naming_an_unknown_holding_is_refused_with_a_reason():
    base = whatif_state(A=0.5, B=0.5)
    result = what_if(base, [WeightChange("ZZZZ", 0.1)])

    assert not result.valid
    assert "does not have" in result.message
    assert result.volatility_after is None


def test_an_absurd_weight_is_refused_rather_than_reported_on():
    base = whatif_state(A=0.5, B=0.5)
    result = what_if(base, [WeightChange("A", 50.0)])

    assert not result.valid
    assert result.volatility_after is None


def test_an_empty_change_set_is_refused():
    assert not what_if(whatif_state(A=0.5, B=0.5), []).valid


def test_the_sensitivity_curve_spans_the_requested_range():
    base = whatif_state(A=0.5, B=0.5)
    curve = sensitivity(base, "A", steps=5, step=0.02)

    assert len(curve) == 11
    assert curve[0]["delta"] == pytest.approx(-0.10, abs=1e-12)
    assert curve[-1]["delta"] == pytest.approx(0.10, abs=1e-12)
    assert all(point["volatility"] is not None for point in curve)


def test_the_sensitivity_curve_passes_through_the_current_volatility():
    from ramos.risk.decomposition import volatility_of

    base = whatif_state(A=0.5, B=0.5)
    curve = sensitivity(base, "A", steps=3)
    middle = next(p for p in curve if p["delta"] == 0)

    assert middle["volatility"] == pytest.approx(volatility_of(base), abs=1e-15)


# ================================ found by review


def test_an_unfetched_fund_is_marked_opaque_not_treated_as_a_share():
    """The gap review found: `funds.get(ticker)` is None both when a ticker is not
    a fund and when it is a fund nobody has ingested. Those are opposite facts.

    Without the security master's own list of funds, an ETF that was never fetched
    rendered as a fully transparent equity — no `via`, no warning, nothing to say
    that five hundred companies were sitting behind it unseen. The earlier test
    stubbed `FundHoldings(available=False)`, which is the *fetched-and-empty*
    shape; the loader never produces that for a fund it has no rows for.
    """
    look = expand(
        {"IWM": 0.4, "AAA": 0.6}, {}, today=TODAY, fund_tickers=["IWM"]
    )

    assert "IWM" in look.opaque
    assert any("could not be looked through" in w for w in look.warnings)
    assert next(e for e in look.exposures if e.ticker == "IWM").effective == 0.4
    assert look.reconciled


def test_a_genuine_non_fund_passes_through_without_an_opaque_warning():
    """The other side of the same guard: an ordinary equity is not a fund whose
    inside is hidden, and marking it opaque would cry wolf on every holding."""
    look = expand({"AAA": 1.0}, {}, today=TODAY, fund_tickers=["IWM"])

    assert look.opaque == ()
    assert look.warnings == ()


def test_a_look_through_that_does_not_add_up_is_not_available():
    """`reconciled` was computed and then never gated anything, so an exposure
    table that did not sum to the book it came from would still render as
    authoritative. It is now the same gate `decompose` and `factor_split` use."""
    broken = FundHoldings(
        ticker="BAD",
        as_of=TODAY,
        # Constituents totalling more than the fund, with a residual claiming
        # otherwise — the shape a rounding overshoot used to produce.
        constituents=(Constituent("AAA", 0.8), Constituent("BBB", 0.8)),
        disclosed_weight=1.6,
        residual_weight=0.0,
        disclosed_count=2,
        available=True,
    )
    look = expand({"BAD": 1.0}, {"BAD": broken}, today=TODAY)

    assert not look.reconciled
    assert not look.available
    assert any("do not add up" in w for w in look.warnings)


def test_a_fund_whose_published_weights_overshoot_is_scaled_back_and_says_so():
    """Rounding across 250 published percentages can total slightly over 100%.
    Clamping the residual to zero and leaving the weights alone made the book own
    more than it held; scaling back is the only renormalization anywhere here, it
    only ever shrinks, and it is stated."""
    rows = [{"ticker": "A", "weight": "60.05"}, {"ticker": "B", "weight": "40.05"}]
    holdings = parse_fund_holdings("X", rows, {})

    assert holdings.disclosed_weight == pytest.approx(1.0, abs=1e-12)
    assert holdings.residual_weight == pytest.approx(0.0, abs=1e-12)
    assert math.fsum(c.weight for c in holdings.constituents) == pytest.approx(
        1.0, abs=1e-12
    )
    assert "scaled back" in holdings.note


def test_an_ordinary_truncated_fund_is_never_renormalized():
    """The case that must not change: 250 of 503 rows totalling 91.24% keeps every
    weight exactly as published and carries the 8.76% as residual."""
    rows = [{"ticker": f"S{i}", "weight": "0.36496"} for i in range(250)]
    holdings = parse_fund_holdings("SPY", rows, {"holdings_count": 503})

    assert holdings.constituents[0].weight == pytest.approx(0.0036496, abs=1e-12)
    assert holdings.disclosed_weight == pytest.approx(0.9124, abs=1e-6)
    assert holdings.residual_weight == pytest.approx(0.0876, abs=1e-6)
    assert "scaled back" not in holdings.note
