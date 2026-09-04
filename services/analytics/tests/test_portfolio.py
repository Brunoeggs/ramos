"""Portfolio domain tests.

Pure functions, so no database or network. These cover the arithmetic that every later
phase builds on: if weights resolve wrongly here, every risk number downstream is wrong
in a way that looks entirely plausible.
"""

from __future__ import annotations

from datetime import date

import pytest

from ramos.portfolio import (
    ConstructionMode,
    Holding,
    PortfolioDraft,
    SecurityFacts,
    Severity,
    Side,
    Unit,
    common_window,
    drift,
    equal_weights,
    gross_weight,
    is_balanced,
    normalize_weights,
    parse_holdings,
    portfolio_value,
    resolve_weights,
    to_holdings,
    validate,
    weight_total,
    weights_from_positions,
)

TODAY = date(2026, 8, 17)


def facts(
    ticker: str,
    *,
    price: float | None = 100.0,
    first: date | None = date(2007, 1, 3),
    last: date | None = TODAY,
    basis: str = "price_return",
    ipo: date | None = None,
) -> SecurityFacts:
    return SecurityFacts(
        ticker=ticker,
        known=True,
        name=ticker,
        price=price,
        first_day=first,
        last_day=last,
        ipo_date=ipo,
        adjustment_basis=basis,
    )


def model(*pairs: tuple[str, float], name: str = "Test") -> PortfolioDraft:
    return PortfolioDraft(
        name=name,
        holdings=tuple(Holding(ticker=t, target_weight=w) for t, w in pairs),
    )


# ------------------------------------------------------------------- weights


def test_weight_total_and_gross_handle_shorts():
    holdings = (
        Holding("AAPL", target_weight=0.7),
        Holding("MSFT", target_weight=0.6),
        Holding("TSLA", target_weight=0.3, side=Side.SHORT),
    )
    # 130/30: nets to 1.0, grosses to 1.6.
    assert weight_total(holdings) == pytest.approx(1.0)
    assert gross_weight(holdings) == pytest.approx(1.6)
    assert is_balanced(holdings)


def test_ticker_is_normalized_on_construction():
    assert Holding(" aapl ", target_weight=0.5).ticker == "AAPL"


def test_normalize_scales_proportionally_and_lands_exactly_on_one():
    holdings = (
        Holding("AAPL", target_weight=0.10),
        Holding("MSFT", target_weight=0.20),
        Holding("SPY", target_weight=0.30),
    )
    out = normalize_weights(holdings)
    # Relative sizing preserved: still 1:2:3.
    assert out[1].target_weight == pytest.approx(2 * out[0].target_weight)
    assert out[2].target_weight == pytest.approx(3 * out[0].target_weight)
    # Exactly 1.0, not 0.9999999: a builder that still reads 99.99% after the user
    # pressed "normalize" is the whole reason rounding is absorbed.
    assert weight_total(out) == 1.0


def test_normalize_of_thirds_is_exact():
    out = normalize_weights(tuple(Holding(t, target_weight=1 / 3) for t in "ABC"))
    assert weight_total(out) == 1.0


def test_equal_weights_are_exact_for_awkward_counts():
    for n in (3, 7, 9, 11):
        out = equal_weights(tuple(Holding(f"T{i}", target_weight=0.5) for i in range(n)))
        assert weight_total(out) == 1.0, n


def test_normalize_leaves_a_zero_total_alone():
    holdings = (Holding("AAPL", target_weight=0.0),)
    assert normalize_weights(holdings) == holdings


def test_weights_from_positions_use_prices():
    holdings = (Holding("AAPL", quantity=10), Holding("MSFT", quantity=30))
    market = {"AAPL": facts("AAPL", price=300.0), "MSFT": facts("MSFT", price=100.0)}
    weights = weights_from_positions(holdings, market)
    assert weights["AAPL"] == pytest.approx(0.5)
    assert weights["MSFT"] == pytest.approx(0.5)


def test_position_weights_divide_by_gross_so_shorts_cannot_explode():
    """A near-zero net book must not produce weights of several hundred percent."""
    holdings = (
        Holding("AAPL", quantity=100),
        Holding("TSLA", quantity=99, side=Side.SHORT),
    )
    market = {"AAPL": facts("AAPL", price=100.0), "TSLA": facts("TSLA", price=100.0)}
    weights = weights_from_positions(holdings, market)
    assert weights["AAPL"] == pytest.approx(100 / 199)
    assert weights["TSLA"] == pytest.approx(-99 / 199)
    assert all(abs(w) <= 1.0 for w in weights.values())


def test_portfolio_value_refuses_to_guess_from_a_subset():
    """One unpriced holding must not yield a confident total that is simply wrong."""
    holdings = (Holding("AAPL", quantity=10), Holding("XXXX", quantity=5))
    market = {"AAPL": facts("AAPL", price=100.0), "XXXX": facts("XXXX", price=None)}
    assert portfolio_value(holdings, market) is None
    assert weights_from_positions(holdings, market) == {}


def test_resolve_weights_hides_the_construction_mode():
    weighted = (Holding("AAPL", target_weight=0.6), Holding("MSFT", target_weight=0.4))
    market = {"AAPL": facts("AAPL", price=100.0), "MSFT": facts("MSFT", price=100.0)}
    assert resolve_weights(weighted, market, ConstructionMode.WEIGHT_MODEL)["AAPL"] == 0.6

    actual = (Holding("AAPL", quantity=60), Holding("MSFT", quantity=40))
    resolved = resolve_weights(actual, market, ConstructionMode.POSITION_ACTUAL)
    assert resolved["AAPL"] == pytest.approx(0.6)


def test_drift_covers_tickers_on_either_side():
    d = drift({"AAPL": 0.6, "MSFT": 0.4}, {"AAPL": 0.5, "SPY": 0.5})
    assert d["AAPL"] == pytest.approx(0.1)
    assert d["MSFT"] == pytest.approx(0.4)
    assert d["SPY"] == pytest.approx(-0.5)


# ---------------------------------------------------------------- validation


def test_balanced_model_is_valid():
    draft = model(("AAPL", 0.5), ("MSFT", 0.5))
    result = validate(draft, {"AAPL": facts("AAPL"), "MSFT": facts("MSFT")})
    assert result.is_valid
    assert result.weight_total == pytest.approx(1.0)


def test_unbalanced_weights_block_saving():
    draft = model(("AAPL", 0.5), ("MSFT", 0.4))
    result = validate(draft, {"AAPL": facts("AAPL"), "MSFT": facts("MSFT")})
    assert not result.is_valid
    codes = {i.code for i in result.errors}
    assert "weights_unbalanced" in codes


def test_thirds_typed_as_percentages_are_accepted():
    """33.33 x 3 = 99.99, which is a rounding artefact and not a real error."""
    draft = model(("A", 0.3333), ("B", 0.3333), ("C", 0.3334))
    result = validate(draft, {t: facts(t) for t in ("A", "B", "C")})
    assert result.is_valid


def test_duplicate_ticker_is_an_error_not_a_sum():
    draft = model(("AAPL", 0.5), ("AAPL", 0.5))
    result = validate(draft, {"AAPL": facts("AAPL")})
    assert "duplicate_ticker" in {i.code for i in result.errors}


def test_same_ticker_on_both_sides_is_allowed():
    draft = PortfolioDraft(
        name="Pair",
        holdings=(
            Holding("AAPL", target_weight=0.6),
            Holding("AAPL", target_weight=0.4, side=Side.SHORT),
        ),
    )
    result = validate(draft, {"AAPL": facts("AAPL")})
    assert "duplicate_ticker" not in {i.code for i in result.issues}


def test_unknown_ticker_blocks_saving():
    draft = model(("AAPL", 0.5), ("NOPE", 0.5))
    result = validate(draft, {"AAPL": facts("AAPL")})
    issue = next(i for i in result.errors if i.code == "unknown_ticker")
    assert issue.ticker == "NOPE"


def test_negative_weight_is_rejected_in_favour_of_the_short_side():
    draft = model(("AAPL", 1.2), ("MSFT", -0.2))
    result = validate(draft, {"AAPL": facts("AAPL"), "MSFT": facts("MSFT")})
    assert "weight_not_positive" in {i.code for i in result.errors}


def test_quarantined_basis_warns_but_does_not_block():
    draft = model(("AAPL", 0.5), ("ODD", 0.5))
    result = validate(
        draft, {"AAPL": facts("AAPL"), "ODD": facts("ODD", basis="unknown")}
    )
    assert result.is_valid
    warning = next(i for i in result.warnings if i.code == "basis_unknown")
    assert warning.ticker == "ODD"


def test_concentration_and_tiny_positions_warn_only():
    draft = model(("AAPL", 0.999), ("MSFT", 0.001))
    result = validate(draft, {"AAPL": facts("AAPL"), "MSFT": facts("MSFT")})
    codes = {i.code for i in result.warnings}
    assert {"weight_concentrated", "weight_tiny"} <= codes
    assert result.is_valid


def test_position_mode_requires_a_price():
    draft = PortfolioDraft(
        name="Actual",
        construction_mode=ConstructionMode.POSITION_ACTUAL,
        holdings=(Holding("AAPL", quantity=10),),
    )
    result = validate(draft, {"AAPL": facts("AAPL", price=None)})
    assert "no_price" in {i.code for i in result.errors}


def test_position_mode_does_not_demand_weights_sum_to_one():
    draft = PortfolioDraft(
        name="Actual",
        construction_mode=ConstructionMode.POSITION_ACTUAL,
        holdings=(Holding("AAPL", quantity=10), Holding("MSFT", quantity=5)),
    )
    result = validate(draft, {"AAPL": facts("AAPL"), "MSFT": facts("MSFT")})
    assert result.is_valid


def test_threshold_policy_needs_a_band():
    from ramos.portfolio import RebalancePolicy

    draft = PortfolioDraft(
        name="T",
        rebalance_policy=RebalancePolicy.THRESHOLD,
        holdings=(Holding("AAPL", target_weight=1.0),),
    )
    result = validate(draft, {"AAPL": facts("AAPL")})
    assert "threshold_missing" in {i.code for i in result.errors}


# -------------------------------------------------------------- the window


def test_common_window_is_bounded_by_the_latest_start():
    draft = model(("OLD", 0.5), ("NEW", 0.5))
    market = {
        "OLD": facts("OLD", first=date(2007, 1, 3)),
        "NEW": facts("NEW", first=date(2021, 6, 1)),
    }
    start, end = common_window(draft, market)
    assert start == date(2021, 6, 1)
    assert end == TODAY


def test_history_floor_prefers_the_later_of_ipo_and_first_bar():
    """A vendor bar predating the IPO is not history we should claim."""
    f = facts("X", first=date(2010, 1, 4), ipo=date(2012, 5, 18))
    assert f.history_floor == date(2012, 5, 18)


def test_short_window_warns_and_names_the_security_responsible():
    draft = model(("OLD", 0.5), ("NEW", 0.5))
    market = {
        "OLD": facts("OLD", first=date(2007, 1, 3)),
        "NEW": facts("NEW", first=date(2025, 6, 1)),
    }
    result = validate(draft, market)
    warning = next(i for i in result.warnings if i.code == "short_common_window")
    assert warning.ticker == "NEW"
    assert "2025-06-01" in warning.message
    assert result.is_valid


def test_non_overlapping_history_is_reported():
    draft = model(("DEAD", 0.5), ("NEW", 0.5))
    market = {
        "DEAD": facts("DEAD", first=date(2007, 1, 3), last=date(2010, 1, 1)),
        "NEW": facts("NEW", first=date(2021, 1, 1)),
    }
    result = validate(draft, market)
    assert "no_common_window" in {i.code for i in result.warnings}


# ------------------------------------------------------------------- import


def test_parse_percent_column():
    result = parse_holdings("AAPL 25%\nMSFT 25%\nSPY 50%")
    assert result.tickers == ("AAPL", "MSFT", "SPY")
    holdings = to_holdings(result)
    assert weight_total(holdings) == pytest.approx(1.0)


def test_parse_csv_with_header():
    result = parse_holdings("Ticker,Weight\nAAPL,60\nMSFT,40")
    assert result.header_skipped
    assert weight_total(to_holdings(result)) == pytest.approx(1.0)


def test_bare_numbers_summing_to_one_are_read_as_fractions():
    """0.25 must not silently become a quarter of one percent."""
    result = parse_holdings("AAPL 0.25\nMSFT 0.25\nSPY 0.50")
    assert result.read_as_fractions
    assert all(r.unit is Unit.FRACTION for r in result.rows)
    assert weight_total(to_holdings(result)) == pytest.approx(1.0)


def test_bare_numbers_summing_to_a_hundred_stay_percentages():
    result = parse_holdings("AAPL 25\nMSFT 25\nSPY 50")
    assert not result.read_as_fractions
    assert weight_total(to_holdings(result)) == pytest.approx(1.0)


def test_dollar_amounts_become_proportional_weights():
    result = parse_holdings("AAPL $30,000\nMSFT $10,000")
    holdings = to_holdings(result)
    assert holdings[0].target_weight == pytest.approx(0.75)
    assert holdings[1].target_weight == pytest.approx(0.25)


def test_tabs_and_dotted_tickers_survive():
    result = parse_holdings("BRK.B\t50%\nBF-B\t50%")
    assert result.tickers == ("BRK.B", "BF-B")


def test_short_rows_are_recognised_in_several_shapes():
    result = parse_holdings("SHORT TSLA 5%\nAAPL (10%)\nMSFT -5%")
    assert all(r.side is Side.SHORT for r in result.rows)
    assert all((r.value or 0) > 0 for r in result.rows)


def test_unreadable_lines_are_reported_not_dropped():
    result = parse_holdings("AAPL 50%\nthis is not a holding at all 12 34\nMSFT 50%")
    assert result.tickers == ("AAPL", "MSFT")
    assert len(result.rejected) == 1


def test_share_quantities_parse_in_position_mode():
    result = parse_holdings(
        "AAPL 100\nMSFT 250", mode=ConstructionMode.POSITION_ACTUAL
    )
    holdings = to_holdings(result, mode=ConstructionMode.POSITION_ACTUAL)
    assert [h.quantity for h in holdings] == [100, 250]
    assert all(h.target_weight is None for h in holdings)


def test_empty_paste_is_not_an_error():
    assert parse_holdings("   \n\n").rows == ()


def test_parsed_shorts_round_trip_into_a_valid_draft():
    result = parse_holdings("AAPL 70%\nMSFT 60%\nSHORT TSLA 30%")
    draft = PortfolioDraft(name="130/30", holdings=to_holdings(result))
    market = {t: facts(t) for t in ("AAPL", "MSFT", "TSLA")}
    outcome = validate(draft, market)
    assert outcome.is_valid, [i.message for i in outcome.errors]
    assert gross_weight(draft.holdings) == pytest.approx(1.6)


def test_validation_issue_severity_is_typed():
    draft = model(("AAPL", 0.5))
    result = validate(draft, {"AAPL": facts("AAPL")})
    for issue in result.issues:
        assert isinstance(issue.severity, Severity)


# ------------------------------------------------- vendor symbol-form aliases


def test_listing_lookup_tolerates_share_class_punctuation():
    """The vendor is not self-consistent: candles answer to `BRK.B`, the listing
    directory keys the same security as `BRK-B`. A direct lookup silently loses the IPO
    date for every share class, and that date is the floor of the common window."""
    from ramos.pipeline.securities import listing_for

    index = {"BRK-B": {"ipo_date": date(1996, 5, 9), "name": "Berkshire Hathaway B"}}
    assert listing_for(index, "BRK.B")["ipo_date"] == date(1996, 5, 9)
    assert listing_for(index, "BRK-B")["ipo_date"] == date(1996, 5, 9)
    assert listing_for(index, "brk.b")["ipo_date"] == date(1996, 5, 9)
    # The reverse direction too, in case the vendor ever flips which form it uses.
    assert listing_for({"BF.B": {"ipo_date": None}}, "BF-B") == {"ipo_date": None}
    # No match is an empty dict, not None, so callers need no extra branch.
    assert listing_for(index, "NOPE") == {}


def test_vendor_errors_are_translated_not_pasted():
    """A raw vendor error is a URL, a query string and a JSON blob. That is a debug
    string, and it has no business appearing in a builder."""
    from ramos.pipeline.onboard import _explain
    from ramos.uw.errors import UWAuthError, UWError, UWNotFound, UWUnprocessable

    raw = UWUnprocessable(
        '422 for /api/stock/NOPE/ohlc/1d: {"path":"/api/stock/NOPE/ohlc/1d",'
        '"msg":"Invalid path input"}'
    )
    message = _explain("NOPE", raw)
    assert "NOPE is not a symbol" in message
    for leak in ("{", "http", "/api/", "422"):
        assert leak not in message, f"{leak!r} leaked into the message"

    assert "not a symbol" in _explain("X", UWNotFound("404"))
    assert "UW_API_KEY" in _explain("X", UWAuthError("401"))
    # An unrecognised error still gets a sentence rather than a traceback fragment.
    assert _explain("X", UWError("something odd")).endswith("provider.")
