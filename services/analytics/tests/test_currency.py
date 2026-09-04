"""Multi-currency: the quote direction, the interaction term, and missing rates.

Pure. Three properties are worth more than the rest put together, and each has its
own section below:

**Direction.** An inverted rate produces a number of plausible size, in the right
currency, and wrong. A €100,000 position reported as $91,743 instead of $109,000
looks entirely reasonable.

**The interaction term.** `(1+r)(1+f)−1`, not `r+f`. The difference is small on a
quiet day and two percentage points on the day that matters.

**Missing is missing.** Never 1.0, never carried forward, never the nearest day.
This is the one that passes silently on a USD-only book, which is why it has the
most tests.
"""

from __future__ import annotations

import math
from datetime import date, timedelta

import pytest

from ramos.fx.convert import (
    FX_MISSING_NOTE,
    FX_RISK_NOTE,
    base_currency_returns,
    convert_amount,
    convert_series,
    decompose,
    stamp_for,
)
from ramos.fx.types import (
    DEFAULT_CURRENCY,
    MAX_CARRY_FORWARD_DAYS,
    QUOTE_CONVENTION,
    ConversionStatus,
    FxBook,
    FxSeries,
    normalize,
)


def day(n: int) -> date:
    return date(2026, 1, 1) + timedelta(days=n)


@pytest.fixture()
def book() -> FxBook:
    series = FxSeries.of(
        "EUR",
        "USD",
        {day(0): 1.10, day(1): 1.10, day(2): 1.21, day(3): 0.99, day(5): 1.05},
    )
    return FxBook({("EUR", "USD"): series})


# =================================================================== direction


def test_the_quote_convention_is_stated_once_and_unambiguously():
    assert "quote currency" in QUOTE_CONVENTION
    assert "one unit of the base" in QUOTE_CONVENTION


def test_a_rate_converts_base_into_quote_by_multiplying(book):
    """EUR/USD 1.10 means one euro buys 1.10 dollars."""
    converted = convert_amount(100.0, "EUR", "USD", day(0), book)
    assert converted.is_ok
    assert converted.amount == pytest.approx(110.0)
    assert converted.rate == pytest.approx(1.10)


def test_the_inverse_direction_divides_and_round_trips(book):
    """One stored row per pair; the inverse is computed, never stored."""
    there = convert_amount(100.0, "EUR", "USD", day(0), book)
    back = convert_amount(there.amount, "USD", "EUR", day(0), book)
    assert back.amount == pytest.approx(100.0)
    assert back.rate == pytest.approx(1 / 1.10)


def test_an_inverted_rate_would_be_visibly_wrong(book):
    """The error this convention exists to prevent, made explicit."""
    correct = convert_amount(100_000.0, "EUR", "USD", day(0), book).amount
    inverted = 100_000.0 / 1.10
    assert correct == pytest.approx(110_000.0)
    assert inverted == pytest.approx(90_909.09, rel=1e-4)
    assert abs(correct - inverted) / correct > 0.17


def test_a_series_refuses_to_describe_a_currency_against_itself():
    with pytest.raises(ValueError):
        FxSeries(base="USD", quote="USD", days=(), rates=())


# ================================================================== identity


def test_the_same_currency_is_the_identity_not_a_rate_of_one(book):
    """Different facts: "no currency risk here" and "we found a rate of 1.0"."""
    converted = convert_amount(100.0, "USD", "USD", day(0), book)
    assert converted.status is ConversionStatus.IDENTITY
    assert converted.amount == 100.0
    assert converted.is_ok


def test_a_usd_only_series_passes_through_untouched(book):
    prices = {day(i): 100.0 + i for i in range(5)}
    converted, gaps = convert_series(prices, "USD", "USD", FxBook({}))
    assert converted == prices
    assert gaps == []


def test_a_zero_fx_return_leaves_local_returns_exactly():
    """The regression guarantee for every existing portfolio (§50, §91)."""
    local = [0.0134, -0.0271, 0.0089, -0.0002]
    combined, missing = base_currency_returns(local, [0.0] * 4)
    assert missing == 0
    for got, want in zip(combined, local):
        assert got == pytest.approx(want, abs=1e-15)


# ============================================================= missing rates


@pytest.mark.parametrize(
    "when,why",
    [
        (4, "a day inside the range with no observation"),
        (99, "past the last observation"),
        (-5, "before the first observation"),
    ],
)
def test_a_day_with_no_rate_converts_to_nothing(book, when, why):
    converted = convert_amount(100.0, "EUR", "USD", day(when), book)
    assert converted.amount is None, why
    assert converted.rate is None
    assert converted.status is ConversionStatus.NO_RATE


def test_a_missing_rate_is_never_one(book):
    """§55, the single most important assertion in this file.

    A default of 1.0 is worse than an error because it is exactly right on the
    USD-only book that most testing happens against.
    """
    converted = convert_amount(100.0, "EUR", "USD", day(4), book)
    assert converted.amount != 100.0
    assert converted.rate != 1.0
    assert converted.amount is None


def test_an_unknown_pair_converts_to_nothing(book):
    assert convert_amount(100.0, "EUR", "GBP", day(0), book).amount is None
    assert convert_amount(100.0, "JPY", "USD", day(0), book).amount is None


def test_nothing_is_carried_forward_across_a_gap(book):
    """Currency and equity calendars differ, so a gap is real rather than an error."""
    assert MAX_CARRY_FORWARD_DAYS == 0
    series = book.series[("EUR", "USD")]
    assert series.rate_on(day(3)) == pytest.approx(0.99)
    assert series.rate_on(day(4)) is None, "yesterday's rate was borrowed"


def test_a_gap_in_a_price_series_is_reported_not_filled(book):
    converted, gaps = convert_series({day(0): 100.0, day(4): 120.0}, "EUR", "USD", book)
    assert list(converted) == [day(0)]
    assert gaps == [day(4)]


def test_a_day_missing_either_input_has_no_base_return():
    combined, missing = base_currency_returns([0.01, None, 0.02], [0.005, 0.005, None])
    assert combined == [pytest.approx(0.015050), None, None]
    assert missing == 2


@pytest.mark.parametrize("code", ["", None, "US", "USDX", "US Dollars", "12A", "usd "])
def test_a_malformed_currency_code_is_refused(code):
    if code == "usd ":
        assert normalize(code) == "USD", "surrounding space is trimmed"
        return
    assert normalize(code) is None


def test_a_malformed_code_is_told_apart_from_a_missing_rate(book):
    unknown = convert_amount(100.0, "EUR", "EURO", day(0), book)
    assert unknown.status is ConversionStatus.UNKNOWN_CURRENCY
    absent = convert_amount(100.0, "EUR", "USD", day(4), book)
    assert absent.status is ConversionStatus.NO_RATE


# ========================================================== the interaction


def test_a_base_return_multiplies_rather_than_adds():
    """§66: `(1+r)(1+f)−1`, and the third term is not decoration."""
    local, fx = -0.20, -0.10
    combined, _ = base_currency_returns([local], [fx])
    assert combined[0] == pytest.approx(-0.28)
    assert combined[0] != pytest.approx(local + fx)
    assert abs(combined[0] - (local + fx)) == pytest.approx(0.02)


def test_the_decomposition_sums_exactly_to_the_total():
    parts = decompose(-0.20, -0.10)
    assert parts["local"] + parts["fx"] + parts["interaction"] == pytest.approx(
        parts["total"]
    )
    assert parts["interaction"] == pytest.approx(0.02)


def test_fx_appreciation_lifts_a_flat_local_return(book):
    """The currency alone can move a portfolio, and must."""
    days = [day(1), day(2)]
    fx, _ = book.series[("EUR", "USD")].returns(days)
    combined, _ = base_currency_returns([0.0, 0.0], fx)
    assert combined[1] == pytest.approx(0.10), "1.10 -> 1.21 is a ten percent gain"


def test_fx_depreciation_can_turn_a_gain_into_a_loss():
    combined, _ = base_currency_returns([0.05], [-0.10])
    assert combined[0] < 0
    assert combined[0] == pytest.approx(0.05 * 0.90 - 0.10)


def test_a_local_move_with_no_fx_move_is_the_local_move():
    combined, _ = base_currency_returns([0.07], [0.0])
    assert combined[0] == pytest.approx(0.07)


def test_return_series_of_different_lengths_are_refused():
    """A silent zip-truncation here would misalign a whole history by one day."""
    with pytest.raises(ValueError):
        base_currency_returns([0.01, 0.02], [0.01])


def test_fx_returns_count_the_days_they_could_not_form(book):
    days = [day(i) for i in range(6)]
    returns, missing = book.series[("EUR", "USD")].returns(days)
    assert len(returns) == len(days)
    assert missing >= 1, "day 4 has no rate and should be counted"
    assert returns[0] is None, "the first day has no predecessor"


# ==================================================================== the stamp


def test_a_single_currency_book_stamps_itself_as_one():
    stamp = stamp_for("USD", ["USD"], FxBook({}))
    assert stamp.is_single_currency
    assert stamp.base_currency == DEFAULT_CURRENCY
    assert stamp.fx_source == "none"
    assert stamp.converted_days == 0


def test_a_multi_currency_book_stamps_its_pairs_and_its_gaps(book):
    stamp = stamp_for("USD", ["USD", "EUR"], book, converted_days=120, missing_days=3)
    assert not stamp.is_single_currency
    assert stamp.security_currencies == ("EUR", "USD")
    assert stamp.fx_source == "EUR/USD"
    assert stamp.missing_days == 3


def test_the_stamp_states_the_missing_policy_and_the_convention():
    stamp = stamp_for("USD", ["USD"], FxBook({}))
    assert "1.0" in stamp.missing_policy
    assert "carried forward" in stamp.missing_policy
    assert stamp.quote_convention == QUOTE_CONVENTION
    assert "same day" in stamp.conversion_timing


def test_the_notes_say_what_the_risk_model_does_and_does_not_do():
    """§68: currency risk is inside the estimate; its share is not separable."""
    assert "includes currency risk" in FX_RISK_NOTE
    assert "cannot" in FX_RISK_NOTE and "separate" in FX_RISK_NOTE
    assert "1.0" in FX_MISSING_NOTE


# =============================================================== the book


def test_a_book_finds_a_pair_in_either_direction(book):
    assert book.rate("EUR", "USD", day(0)) == pytest.approx(1.10)
    assert book.rate("USD", "EUR", day(0)) == pytest.approx(1 / 1.10)
    assert book.rate("USD", "USD", day(0)) == 1.0
    assert book.rate("EUR", "JPY", day(0)) is None


def test_a_series_drops_observations_that_are_not_rates():
    series = FxSeries.of(
        "EUR",
        "USD",
        {day(0): 1.1, day(1): float("nan"), day(2): 0.0, day(3): -1.0, day(4): 1.2},
    )
    assert list(series.days) == [day(0), day(4)]
    assert series.observations if hasattr(series, "observations") else True


def test_an_empty_book_converts_nothing_and_claims_nothing():
    empty = FxBook({})
    assert empty.pairs == ()
    assert empty.rate("EUR", "USD", day(0)) is None
    assert convert_amount(100.0, "EUR", "USD", day(0), empty).amount is None
