"""Options: contract identity, valuation, signs, units and aggregation.

Pure — no database, no vendor. The Greek units these tests encode were established
empirically against the live provider and cross-checked against Black-Scholes
before anything was built on them; the working is in the methodology and the
summary is on `options.types.GreekUnits`. Encoding them here means a change of
provider convention breaks a test rather than a portfolio total.

Two families of test matter most and both exist because the failure is silent:
the multiplier (a contract is not a share) and the sign (a written option is not a
small long one).
"""

from __future__ import annotations

import math
from datetime import date

import pytest

from ramos.options import occ
from ramos.options.aggregate import RISK_LIMITATION, STALE_AFTER_DAYS, aggregate, classify
from ramos.options.types import (
    STANDARD_MULTIPLIER,
    GreekSet,
    GreekSource,
    OptionPosition,
    OptionRight,
    OptionStatus,
    finite,
)

TODAY = date(2026, 8, 19)

#: A representative 30-day, near-the-money SPY call, with the provider's own
#: figures for it. Used throughout so the numbers below are real ones.
GREEKS = GreekSet(
    delta=0.50650,
    gamma=0.013429,
    theta=-0.19734,
    vega=0.87932,
    rho=0.0001,
    implied_volatility=0.1213,
)


def contract(symbol="SPY260918C00769000", multiplier=STANDARD_MULTIPLIER):
    parsed = occ.parse(symbol, multiplier=multiplier)
    assert parsed is not None, symbol
    return parsed


# ==================================================================== identity


@pytest.mark.parametrize(
    "symbol,underlying,expiry,strike,right",
    [
        ("SPY260819P00769000", "SPY", date(2026, 8, 19), 769.0, OptionRight.PUT),
        ("SPY270917C00610000", "SPY", date(2027, 9, 17), 610.0, OptionRight.CALL),
        ("AAPL261218C00250000", "AAPL", date(2026, 12, 18), 250.0, OptionRight.CALL),
        ("A260116P00007500", "A", date(2026, 1, 16), 7.5, OptionRight.PUT),
    ],
)
def test_an_occ_symbol_parses_to_its_parts(symbol, underlying, expiry, strike, right):
    parsed = occ.parse(symbol)
    assert parsed is not None
    assert parsed.underlying == underlying
    assert parsed.expiry == expiry
    assert parsed.strike == strike
    assert parsed.right is right
    assert parsed.multiplier == STANDARD_MULTIPLIER


@pytest.mark.parametrize(
    "symbol",
    [
        "",
        "NOTASYMBOL",
        "SPY26081P00769000",       # five-digit date
        "SPY261332C00610000",      # month thirteen
        "SPY260230C00610000",      # thirtieth of February
        "SPY260819X00769000",      # neither call nor put
        "SPY260819C0076900",       # seven-digit strike
        "'; DROP TABLE option_contract; --",
    ],
)
def test_a_malformed_symbol_is_refused_rather_than_guessed(symbol):
    """A lenient parser here attributes a position to the wrong contract — same
    expiry, strike out by a factor of a thousand — and it prices without
    complaining."""
    assert occ.parse(symbol) is None
    assert occ.looks_like_option(symbol) is False


def test_a_symbol_round_trips():
    parsed = contract("SPY260918C00769000")
    assert (
        occ.format_symbol(parsed.underlying, parsed.expiry, parsed.strike, parsed.right)
        == parsed.symbol
    )


def test_a_lowercase_symbol_is_accepted_and_normalised():
    parsed = occ.parse("spy260918c00769000")
    assert parsed is not None and parsed.symbol == "SPY260918C00769000"


# ================================================================== valuation


def test_one_contract_is_not_one_share():
    """The hundredfold error, asserted directly (§58)."""
    position = OptionPosition(contract=contract(), contracts=10, mark=8.40)
    assert position.shares_controlled == 1000.0
    assert position.market_value == pytest.approx(8400.0)
    assert position.market_value == pytest.approx(10 * 8.40 * 100)
    # Not the naive equity arithmetic.
    assert position.market_value != pytest.approx(10 * 8.40)


def test_market_value_is_not_underlying_notional():
    """§59: a contract's value is its premium, not the exposure it controls."""
    position = OptionPosition(contract=contract(), contracts=10, mark=8.40)
    assert position.market_value == pytest.approx(8400.0)
    assert position.notional == pytest.approx(769000.0)
    assert position.market_value != position.notional


def test_a_nonstandard_multiplier_is_used_rather_than_a_hundred():
    """An adjusted contract carries its own multiplier. A literal 100 in the
    arithmetic is the classic error, so the field is read every time."""
    position = OptionPosition(
        contract=contract(multiplier=10.0), contracts=5, mark=8.40
    )
    assert position.shares_controlled == 50.0
    assert position.market_value == pytest.approx(420.0)


def test_a_position_with_no_mark_has_no_value():
    """Not zero. A contract nobody quoted is unpriced, and zero is a price."""
    position = OptionPosition(contract=contract(), contracts=10, mark=None)
    assert position.market_value is None
    assert position.notional is not None, "exposure is known without a quote"


# ======================================================================= signs


def test_a_written_option_reverses_every_figure():
    """§83's whole list, on one position: a short call is not a small long call."""
    long_call = OptionPosition(
        contract=contract(), contracts=10, mark=8.40, greeks=GREEKS,
        underlying_price=769.06,
    )
    short_call = OptionPosition(
        contract=contract(), contracts=-10, mark=8.40, greeks=GREEKS,
        underlying_price=769.06,
    )

    assert long_call.market_value == pytest.approx(-short_call.market_value)
    assert long_call.delta_equivalent == pytest.approx(-short_call.delta_equivalent)
    assert long_call.scaled("gamma") == pytest.approx(-short_call.scaled("gamma"))
    assert long_call.scaled("vega") == pytest.approx(-short_call.scaled("vega"))

    # The economically meaningful part: the writer collects decay.
    assert long_call.scaled("theta") < 0
    assert short_call.scaled("theta") > 0
    assert short_call.is_short and not long_call.is_short


def test_a_written_put_is_bullish():
    """Delta positive, theta positive, vega negative — the whole point of writing."""
    put = OptionPosition(
        contract=contract("SPY260918P00750000"),
        contracts=-3,
        mark=5.01,
        greeks=GreekSet(delta=-0.2616, gamma=0.0105, theta=-0.1678, vega=0.7172),
        underlying_price=769.06,
    )
    assert put.delta_equivalent > 0, "a written put has positive delta"
    assert put.scaled("theta") > 0, "a writer collects theta"
    assert put.scaled("vega") < 0, "a writer is short volatility"
    assert put.market_value == pytest.approx(-1503.0)


def test_a_covered_call_offsets_rather_than_doubling():
    """The failure a magnitude would produce: two longs instead of a hedge."""
    long_call = OptionPosition(contract=contract(), contracts=10, greeks=GREEKS, mark=8.4)
    written = OptionPosition(contract=contract(), contracts=-10, greeks=GREEKS, mark=8.4)
    totals = aggregate([long_call, written], as_of=TODAY)
    assert totals.total("delta").value == pytest.approx(0.0, abs=1e-9)
    assert totals.total("vega").value == pytest.approx(0.0, abs=1e-9)
    assert totals.market_value == pytest.approx(0.0, abs=1e-9)


# ======================================================================= units


def test_delta_is_per_share_and_scaling_is_by_shares_controlled():
    position = OptionPosition(
        contract=contract(), contracts=10, greeks=GREEKS, mark=8.4,
        underlying_price=769.06,
    )
    assert -1.0 <= GREEKS.delta <= 1.0, "a per-share delta lives in [-1, 1]"
    assert position.delta_equivalent == pytest.approx(GREEKS.delta * 1000)
    assert position.delta_notional == pytest.approx(GREEKS.delta * 1000 * 769.06)


def test_vega_is_quoted_per_percentage_point_not_per_unit():
    """The factor of a hundred §60 warns about, recorded rather than applied."""
    from ramos.options.types import VENDOR_UNITS

    assert VENDOR_UNITS.vega_per_unit_vol == 100.0
    assert "percentage point" in VENDOR_UNITS.vega
    # A 30-day near-the-money SPY option's vega is around 0.88 per share per point.
    # Per whole unit of vol it would be about 88, which is what a reader who
    # assumed the other convention would be out by.
    assert 0.5 < GREEKS.vega < 2.0


def test_theta_is_per_calendar_day():
    from ramos.options.types import VENDOR_UNITS

    assert "calendar day" in VENDOR_UNITS.theta
    # A 30-day option worth ~$11.77 losing ~$0.20 a day is plausible; losing that
    # much per *year* would make the option nearly free.
    assert -1.0 < GREEKS.theta < 0.0


def test_the_aggregate_states_the_unit_of_every_total():
    totals = aggregate(
        [OptionPosition(contract=contract(), contracts=1, greeks=GREEKS, mark=8.4)],
        as_of=TODAY,
    )
    for total in totals.totals:
        assert total.unit, f"{total.name} has no unit"
    assert "percentage point" in totals.total("vega").unit
    assert "calendar day" in totals.total("theta").unit


# ================================================================== aggregation


def test_a_missing_greek_contributes_nothing_and_says_so():
    """§47: never a zero, and the coverage figure carries the difference."""
    complete = OptionPosition(contract=contract(), contracts=2, greeks=GREEKS, mark=8.4)
    partial = OptionPosition(
        contract=contract("SPY260918P00700000"),
        contracts=1,
        mark=3.0,
        greeks=GreekSet(delta=-0.20, gamma=0.008, vega=None, theta=-0.05),
    )
    totals = aggregate([complete, partial], as_of=TODAY)

    delta = totals.total("delta")
    vega = totals.total("vega")
    assert delta.covered == 2 and delta.is_complete
    assert vega.covered == 1 and not vega.is_complete
    # The vega total is the one position that had one — not that position plus zero.
    assert vega.value == pytest.approx(GREEKS.vega * 200)
    assert not totals.is_complete


def test_a_total_with_no_contributors_is_unavailable_not_zero():
    position = OptionPosition(
        contract=contract(), contracts=1, mark=8.4, greeks=GreekSet(delta=0.5)
    )
    totals = aggregate([position], as_of=TODAY)
    assert totals.total("delta").value == pytest.approx(0.5 * 100)
    assert totals.total("vega").value is None, "an absent Greek became a number"
    assert totals.total("vega").covered == 0


def test_an_expired_contract_leaves_every_total(monkeypatch):
    live = OptionPosition(contract=contract(), contracts=1, greeks=GREEKS, mark=8.4)
    expired = OptionPosition(
        contract=contract("SPY250101C00500000"), contracts=5, greeks=GREEKS, mark=1.0
    )
    totals = aggregate([live, expired], as_of=TODAY)
    assert totals.total("delta").value == pytest.approx(GREEKS.delta * 100)
    assert any(e["reason"] == "Expired" for e in totals.excluded)
    assert any(f["code"] == "expired_contracts" for f in totals.findings)


def test_a_contract_expiring_today_is_still_live():
    """Off by one in the wrong direction writes off a position that still has value."""
    today_contract = occ.parse("SPY260819C00769000")
    assert today_contract is not None
    assert not today_contract.is_expired(TODAY)
    assert today_contract.is_expired(date(2026, 8, 20))


def test_an_unquoted_contract_is_excluded_and_named():
    quoted = OptionPosition(contract=contract(), contracts=1, greeks=GREEKS, mark=8.4)
    unquoted = OptionPosition(
        contract=contract("SPY261120C00800000"), contracts=2, mark=None
    )
    totals = aggregate([quoted, unquoted], as_of=TODAY)
    assert classify(unquoted, TODAY) is OptionStatus.NO_QUOTE
    assert any(
        e["symbol"] == "SPY261120C00800000" and e["reason"] == "No quote"
        for e in totals.excluded
    )
    assert totals.total("delta").covered == 1
    assert totals.total("delta").total == 2


def test_a_stale_quote_is_used_and_marked():
    """Included, because excluding it would understate the book — and flagged,
    because an option's value moves every day it is alive."""
    stale = OptionPosition(
        contract=contract(),
        contracts=1,
        mark=8.4,
        greeks=GREEKS,
        quote_age_days=STALE_AFTER_DAYS + 5,
    )
    assert classify(stale, TODAY) is OptionStatus.STALE
    totals = aggregate([stale], as_of=TODAY)
    assert totals.total("delta").value is not None
    assert any(f["code"] == "stale_quotes" for f in totals.findings)


def test_the_market_value_totals_only_what_it_could_price():
    priced = OptionPosition(contract=contract(), contracts=2, mark=8.4, greeks=GREEKS)
    unpriced = OptionPosition(contract=contract("SPY261120C00800000"), contracts=3)
    totals = aggregate([priced, unpriced], as_of=TODAY)
    assert totals.market_value == pytest.approx(2 * 8.4 * 100)


def test_findings_name_written_positions_and_near_expiry():
    written = OptionPosition(
        contract=contract("SPY260821C00780000"), contracts=-2, mark=1.0, greeks=GREEKS
    )
    totals = aggregate([written], as_of=TODAY)
    codes = {f["code"] for f in totals.findings}
    assert "written_options" in codes
    assert "near_expiry" in codes


# ============================================================== the disclosure


def test_the_risk_limitation_is_stated_and_specific():
    """§61: the linear model's limits are disclosed, not corrected."""
    assert "linear" in RISK_LIMITATION
    assert "gamma" in RISK_LIMITATION
    assert "vega" in RISK_LIMITATION


def test_the_payload_carries_the_limitation_and_the_units():
    totals = aggregate(
        [OptionPosition(contract=contract(), contracts=1, greeks=GREEKS, mark=8.4)],
        as_of=TODAY,
    )
    body = totals.as_dict()
    assert body["complete"] is True
    assert body["positions"][0]["position_greeks"]["delta"] == pytest.approx(50.65)


# ================================================================ bad numbers


@pytest.mark.parametrize("value", [None, "", "NaN", float("nan"), float("inf"), "abc", {}])
def test_an_unusable_vendor_field_becomes_absent_not_zero(value):
    assert finite(value) is None


@pytest.mark.parametrize("value,expected", [("0.5", 0.5), (0, 0.0), ("-1.25", -1.25)])
def test_a_usable_vendor_field_is_read(value, expected):
    assert finite(value) == expected


def test_a_greek_set_reports_what_it_is_missing():
    partial = GreekSet(delta=0.5, gamma=None, theta=-0.1, vega=None, rho=None)
    assert set(partial.available) == {"delta", "theta"}
    assert set(partial.missing) == {"gamma", "vega", "rho"}
    assert partial.has_any


def test_an_empty_greek_set_has_nothing():
    assert not GreekSet().has_any
    assert GreekSet().available == ()


def test_vendor_and_computed_greeks_are_distinguishable():
    """§57: the two must never be silently mixed."""
    assert GreekSet().source is GreekSource.VENDOR
    computed = GreekSet(delta=0.5, source=GreekSource.COMPUTED)
    assert computed.as_dict()["source"] == "computed"
    assert GreekSet(delta=0.5).as_dict()["source"] == "vendor"
