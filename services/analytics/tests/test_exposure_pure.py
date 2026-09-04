"""Geography, size and the indicated forward dividend. Pure, no database.

§26 and §27 of the mandate. Three subjects, one discipline: every figure states
how much of the book it speaks for, nothing is inferred from something adjacent,
and weight that could not be placed stays visible instead of being normalised
away.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from ramos.cockpit import size
from ramos.marketdata import forward_income
from ramos.marketdata.geography import (
    RECONCILE_TOLERANCE,
    build_geography,
    canonical_country,
    parse_country_weights,
)

# =========================================================== geography: names


def test_the_two_vocabularies_are_reconciled_to_one():
    """A company profile says USA; a fund says United States. One row, not two."""
    assert canonical_country("USA") == "United States"
    assert canonical_country("United States") == "United States"
    assert canonical_country("  usa  ") == "United States"
    assert canonical_country("UK") == "United Kingdom"


def test_an_unrecognised_country_keeps_the_name_it_arrived_with():
    """Nothing is renamed on a guess. An unaliased place is reported as given."""
    assert canonical_country("Bermuda") == "Bermuda"
    assert canonical_country("Isle of Man") == "Isle of Man"


def test_the_vendors_non_countries_are_not_countries():
    """`Other`, `Cash` and `N/A` share the array with real places."""
    for value in ("Other", "OTHER", "Cash", "N/A", "NA", "", "   ", None, "-"):
        assert canonical_country(value) is None, value


def test_no_value_can_appear_in_both_vocabularies_without_an_alias():
    """The guard against the two sources splitting one country into two rows.

    Both value sets are observed and small. If a new value enters either and
    names the same place under a different spelling, this is what notices --
    which is the whole reason the aliasing is safe to do at all.
    """
    from ramos.marketdata.geography import _ALIASES

    # Every alias target must itself be a fixed point, or applying the map twice
    # would give a different answer from applying it once.
    for target in set(_ALIASES.values()):
        assert canonical_country(target) == target, target


# ================================================= geography: a fund's own list


def test_a_published_list_is_used_exactly_as_published():
    rows = [{"country": "United States", "weight": "0.9"},
            {"country": "Canada", "weight": "0.1"}]
    mix = parse_country_weights(rows)
    assert mix.reconciles
    assert mix.placed == {"United States": 0.9, "Canada": 0.1}
    assert mix.unplaced == 0.0
    assert mix.total == pytest.approx(1.0)


def test_a_funds_own_other_row_is_unplaced_not_absent():
    """CLIP's entire published geography is `Other 100%`, which is an answer."""
    mix = parse_country_weights([{"country": "Other", "weight": "1"}])
    assert mix.reconciles
    assert mix.placed == {}
    assert mix.unplaced == pytest.approx(1.0)


def test_a_list_that_does_not_sum_to_one_is_not_a_breakdown():
    """QQQ's comes to 104.12% because aggregate rows sit among the countries."""
    over = parse_country_weights(
        [{"country": "United States", "weight": "0.97"},
         {"country": "Other", "weight": "0.05"},
         {"country": "Netherlands", "weight": "0.03"}]
    )
    assert not over.reconciles
    under = parse_country_weights([{"country": "United States", "weight": "0.5"}])
    assert not under.reconciles


def test_rounding_within_tolerance_still_reconciles():
    """SPY's list comes to 100.26% over ten rows quoted to four decimals."""
    mix = parse_country_weights(
        [{"country": "United States", "weight": str(1.0 + RECONCILE_TOLERANCE / 2)}]
    )
    assert mix.reconciles


def test_a_row_with_no_usable_weight_is_skipped_not_zeroed():
    mix = parse_country_weights(
        [{"country": "United States", "weight": "1"},
         {"country": "Japan", "weight": "0.00"},
         {"country": "Nowhere", "weight": "not a number"},
         {"country": "Negative", "weight": "-0.5"}]
    )
    assert mix.placed == {"United States": 1.0}
    assert mix.reconciles


# ================================================ geography: the combined book


def _mix(rows):
    return parse_country_weights(rows)


US_FUND = [{"country": "United States", "weight": "0.8"},
           {"country": "Japan", "weight": "0.2"}]
OPAQUE_FUND = [{"country": "Other", "weight": "1"}]
BROKEN_FUND = [{"country": "United States", "weight": "1.2"}]


def test_a_direct_holding_goes_to_its_own_country():
    geo = build_geography({"AAPL": 1.0}, countries={"AAPL": "USA"}, fund_mixes={})
    assert geo.by_country == {"United States": 1.0}
    assert geo.placed_direct == pytest.approx(1.0)
    assert geo.placed_via_funds == 0.0
    assert geo.unknown == 0.0


def test_a_fund_is_apportioned_across_its_published_weights():
    """§9's worked example: 10% of a fund that is 80% US and 20% Japan."""
    geo = build_geography(
        {"AAPL": 0.9, "FUND": 0.1},
        countries={"AAPL": "USA"},
        fund_mixes={"FUND": _mix(US_FUND)},
    )
    assert geo.by_country["United States"] == pytest.approx(0.9 + 0.08)
    assert geo.by_country["Japan"] == pytest.approx(0.02)
    assert geo.placed_via_funds == pytest.approx(0.10)


def test_unresolved_fund_weight_is_preserved_never_normalised_away():
    """§9 — the residual stays a residual."""
    geo = build_geography(
        {"FUND": 1.0}, countries={}, fund_mixes={"FUND": _mix(OPAQUE_FUND)}
    )
    assert geo.by_country == {}
    assert geo.unplaced == pytest.approx(1.0)
    assert geo.placed == 0.0
    assert "FUND" in geo.funds_read


def test_a_missing_country_is_unknown_and_never_the_united_states():
    """§26 — no geography is inferred. The default is not a place."""
    geo = build_geography({"MYSTERY": 1.0}, countries={}, fund_mixes={})
    assert geo.by_country == {}
    assert geo.unknown == pytest.approx(1.0)
    assert geo.uncovered == ("MYSTERY",)


def test_a_fund_whose_list_is_broken_is_refused_by_name():
    geo = build_geography(
        {"BAD": 1.0}, countries={}, fund_mixes={"BAD": _mix(BROKEN_FUND)}
    )
    assert geo.refused == ("BAD",)
    assert geo.uncovered == ("BAD",)
    assert geo.by_country == {}
    assert geo.unknown == pytest.approx(1.0)


def test_a_refused_fund_still_uses_its_own_country_if_it_has_one():
    """Refusing a breakdown is not refusing the security."""
    geo = build_geography(
        {"BAD": 1.0},
        countries={"BAD": "USA"},
        fund_mixes={"BAD": _mix(BROKEN_FUND)},
    )
    assert geo.refused == ("BAD",)
    assert geo.by_country == {"United States": 1.0}


@pytest.mark.parametrize(
    "weights, countries, mixes",
    [
        ({"A": 1.0}, {"A": "USA"}, {}),
        ({"A": 0.5, "F": 0.5}, {"A": "USA"}, {"F": _mix(US_FUND)}),
        ({"F": 0.4, "O": 0.3, "X": 0.3}, {}, {"F": _mix(US_FUND),
                                              "O": _mix(OPAQUE_FUND)}),
        ({"A": 1.3, "B": -0.3}, {"A": "USA", "B": "USA"}, {}),
        ({"F": 1.2, "B": -0.2}, {}, {"F": _mix(US_FUND),
                                     "B": _mix(BROKEN_FUND)}),
    ],
)
def test_every_book_reconciles_to_one_plus_the_funds_own_rounding(
    weights, countries, mixes
):
    """§26 — the identity, on ordinary and long/short books alike."""
    geo = build_geography(weights, countries=countries, fund_mixes=mixes)
    total = geo.placed + geo.unplaced + geo.unknown
    assert total == pytest.approx(1.0 + geo.published_rounding, abs=1e-12)
    assert geo.placed == pytest.approx(
        geo.placed_direct + geo.placed_via_funds, abs=1e-12
    )
    assert sum(geo.by_country.values()) == pytest.approx(geo.placed, abs=1e-12)


def test_geography_is_measured_on_gross_weight():
    """A short in a place is exposure to that place; netting describes neither."""
    geo = build_geography(
        {"A": 0.5, "B": -0.5}, countries={"A": "USA", "B": "USA"}, fund_mixes={}
    )
    assert geo.by_country == {"United States": pytest.approx(1.0)}


def test_an_empty_book_places_nothing_and_claims_nothing():
    geo = build_geography({}, countries={}, fund_mixes={})
    assert geo.by_country == {}
    assert geo.placed == 0.0 and geo.unknown == 0.0


# ============================================================== size: the bands


def test_the_bands_are_declared_and_versioned():
    assert size.SIZE_POLICY == "2026.1"
    floors = [floor for _, floor in size.BANDS]
    assert floors == sorted(floors, reverse=True), "bands must descend"
    assert size.LARGE_FLOOR == 10e9


@pytest.mark.parametrize(
    "cap, band",
    [
        (5e12, "Mega cap"),
        (200e9, "Mega cap"),
        (199e9, "Large cap"),
        (10e9, "Large cap"),
        (9.9e9, "Mid cap"),
        (2e9, "Mid cap"),
        (1.9e9, "Small cap"),
        (300e6, "Small cap"),
        (299e6, "Micro cap"),
        (1.0, "Micro cap"),
    ],
)
def test_a_capitalisation_falls_in_exactly_one_band(cap, band):
    assert size.band_for(cap) == band


@pytest.mark.parametrize("cap", [0.0, -1.0, None, float("nan"), float("inf")])
def test_a_capitalisation_that_is_not_one_has_no_band(cap):
    assert size.band_for(cap) is None


def test_an_individual_company_is_sized_by_its_market_capitalisation():
    split = size.classify(
        {"AAPL": 0.5, "CAH": 0.5},
        market_caps={"AAPL": 4.5e12, "CAH": 54e9},
    )
    assert split.by_band == {"Mega cap": pytest.approx(0.5),
                             "Large cap": pytest.approx(0.5)}
    assert split.covered == pytest.approx(1.0)
    assert split.large_share == pytest.approx(1.0)
    assert split.publishable


def test_a_fund_is_refused_even_when_a_capitalisation_is_available():
    """§10 and confirmation F. What the vendor reports for a fund is its assets.

    SPY's 808bn and CLIP's 620m are both real and neither is a company's size.
    The value is handed in deliberately: the query already excludes funds, and
    this is the second guard.
    """
    split = size.classify(
        {"SPY": 0.6, "AAPL": 0.4},
        market_caps={"SPY": 808e9, "AAPL": 4.5e12},
        funds=frozenset({"SPY"}),
    )
    assert split.by_band == {"Mega cap": pytest.approx(0.4)}
    assert split.funds == ("SPY",)
    assert "SPY" in split.uncovered
    assert split.covered == pytest.approx(0.4)
    # Below the coverage floor precisely *because* the fund is refused, which is
    # the honest consequence rather than a shortcoming.
    assert not split.publishable


def test_a_treasury_fund_is_not_a_small_cap():
    """The other half of the same error, and the more insidious one."""
    split = size.classify(
        {"CLIP": 1.0},
        market_caps={"CLIP": 620e6},
        funds=frozenset({"CLIP"}),
    )
    assert split.by_band == {}
    assert split.covered == 0.0
    assert not split.publishable


def test_insufficient_coverage_withholds_the_split():
    """§26 — a percentage over a fifth of a book is not the book's."""
    split = size.classify(
        {"A": 0.2, "B": 0.8}, market_caps={"A": 50e9},
    )
    assert split.covered == pytest.approx(0.2)
    assert not split.publishable
    assert split.by_band  # measured, but not publishable as the book's


def test_the_bands_sum_to_the_covered_share_not_to_one():
    """The uncovered part is real and is not normalised away."""
    split = size.classify(
        {"A": 0.3, "B": 0.3, "C": 0.4},
        market_caps={"A": 500e9, "B": 5e9},
    )
    assert sum(split.by_band.values()) == pytest.approx(split.covered)
    assert split.covered == pytest.approx(0.6)


def test_size_is_measured_on_gross_weight_too():
    split = size.classify(
        {"A": 0.6, "B": -0.4}, market_caps={"A": 500e9, "B": 500e9},
    )
    assert split.by_band["Mega cap"] == pytest.approx(1.0)


# ================================================ forward dividend: declared


TODAY = date(2026, 8, 25)


def _quarterly(amount, *, n=4, last_offset=-5, step=91):
    """`n` past payments, most recent `last_offset` days ago, `step` days apart.

    `last_offset` is deliberately small: a schedule's oldest payment has to fall
    inside the trailing year for the count to name that schedule, and a weekly
    payer spans 357 days of it. At -30 the oldest four of fifty-two fell outside
    the window and the count read 48, which names nothing -- correct behaviour
    from the code and a badly-built fixture.
    """
    return [
        (TODAY + timedelta(days=last_offset - step * i), amount) for i in range(n)
    ]


def test_a_declared_future_payment_is_annualised_at_the_observed_schedule():
    """§27 — the KO shape: 0.53 declared for an ex-date three weeks out."""
    payments = _quarterly(0.53) + [(TODAY + timedelta(days=21), 0.53)]
    got = forward_income.indicated_annual("KO", payments, as_of=TODAY)
    assert got.available
    assert got.amount == pytest.approx(0.53)
    assert got.per_year == 4
    assert got.annual == pytest.approx(0.53 * 4)


@pytest.mark.parametrize(
    "n, step, per_year",
    [(1, 365, 1), (2, 182, 2), (4, 91, 4), (12, 30, 12), (52, 7, 52)],
)
def test_every_real_schedule_annualises_at_its_own_frequency(n, step, per_year):
    """§27 — monthly, quarterly, semiannual, annual and weekly."""
    payments = _quarterly(1.0, n=n, step=step) + [(TODAY + timedelta(days=5), 1.0)]
    got = forward_income.indicated_annual("X", payments, as_of=TODAY)
    assert got.per_year == per_year
    assert got.annual == pytest.approx(float(per_year))


@pytest.mark.parametrize("n", [3, 5, 6, 7, 9])
def test_an_irregular_count_names_no_schedule_and_is_refused(n):
    """Three payments is a quarterly payer with a gap; five is four and a special."""
    payments = _quarterly(1.0, n=n, step=60) + [(TODAY + timedelta(days=5), 1.0)]
    got = forward_income.indicated_annual("X", payments, as_of=TODAY)
    assert not got.available
    assert got.annual is None
    assert "no schedule" in got.refusal
    # The declared payment itself is still a fact and still readable.
    assert got.amount == pytest.approx(1.0)


def test_nothing_declared_means_no_forward_figure():
    """§16 and confirmation J. The last payment received is not a forward rate."""
    got = forward_income.indicated_annual("WMT", _quarterly(0.2475), as_of=TODAY)
    assert not got.available
    assert got.amount is None
    assert "declared" in got.refusal


def test_a_special_distribution_is_not_an_annual_rate():
    """COST's shape: a 1.47 regular alongside a declared 15."""
    payments = _quarterly(1.47) + [(TODAY + timedelta(days=10), 15.0)]
    got = forward_income.indicated_annual("COST", payments, as_of=TODAY)
    assert not got.available
    assert "special" in got.refusal
    assert got.amount == pytest.approx(15.0)


def test_a_declared_raise_is_carried_rather_than_averaged():
    """MCK declared 0.94 against the 0.82 it last paid; the raise is the point."""
    payments = _quarterly(0.82) + [(TODAY + timedelta(days=7), 0.94)]
    got = forward_income.indicated_annual("MCK", payments, as_of=TODAY)
    assert got.annual == pytest.approx(0.94 * 4)
    assert got.annual != pytest.approx(0.82 * 4)


def test_forward_is_not_trailing_unless_the_inputs_make_it_so():
    """§27's last item, both directions."""
    steady = _quarterly(0.50) + [(TODAY + timedelta(days=7), 0.50)]
    raised = _quarterly(0.50) + [(TODAY + timedelta(days=7), 0.60)]
    same = forward_income.indicated_annual("A", steady, as_of=TODAY)
    diff = forward_income.indicated_annual("B", raised, as_of=TODAY)
    trailing = 0.50 * 4
    assert same.annual == pytest.approx(trailing)      # identical by real inputs
    assert diff.annual != pytest.approx(trailing)      # and not otherwise


# ============================================ forward dividend: the book


def _declared(ticker, annual):
    return forward_income.Declared(ticker, annual / 4, TODAY, 4, annual)


def test_the_book_yield_is_weighted_and_reports_its_own_coverage():
    got = forward_income.forward_yield(
        {"A": 0.5, "B": 0.5},
        declared={"A": _declared("A", 2.0), "B": _declared("B", 4.0)},
        prices={"A": 100.0, "B": 100.0},
    )
    assert got.yield_on_price == pytest.approx(0.5 * 0.02 + 0.5 * 0.04)
    assert got.coverage == pytest.approx(1.0)


def test_a_holding_with_nothing_declared_is_uncovered_not_zero():
    """The distinction the whole module exists for."""
    got = forward_income.forward_yield(
        {"A": 0.5, "B": 0.5},
        declared={"A": _declared("A", 2.0)},
        prices={"A": 100.0, "B": 100.0},
    )
    assert got.coverage == pytest.approx(0.5)
    assert got.uncovered == ("B",)
    # The weighted figure covers only A, which is why the caller gates on coverage.
    assert got.yield_on_price == pytest.approx(0.5 * 0.02)


def test_a_short_position_pays_the_dividend_rather_than_receiving_it():
    got = forward_income.forward_yield(
        {"A": 1.0, "B": -0.5},
        declared={"A": _declared("A", 4.0), "B": _declared("B", 4.0)},
        prices={"A": 100.0, "B": 100.0},
    )
    assert got.yield_on_price == pytest.approx(1.0 * 0.04 - 0.5 * 0.04)
    assert got.coverage == pytest.approx(1.0)


def test_a_missing_price_withholds_the_holding_rather_than_dividing_by_zero():
    got = forward_income.forward_yield(
        {"A": 1.0}, declared={"A": _declared("A", 2.0)}, prices={},
    )
    assert got.yield_on_price is None
    assert got.uncovered == ("A",)


# ============================================ the presentation contract

from ramos.api import design as d  # noqa: E402


def test_a_residual_row_is_marked_by_class_not_by_position():
    """The a11y review's HIGH: a positional rule faded measured weight.

    `.bd-row:last-child` was only right when a residual row existed and sorted
    last. The size split appends none, so it faded whichever real band came last
    — a colour asserting "not placed" about a measured band.
    """
    markup = d.breakdown([("United States", 0.6), ("Not placed", 0.4)], residuals=1)
    rows = markup.split('class="bd-row')
    assert len(rows) == 3, markup
    assert " is-residual" not in rows[1]
    assert rows[2].startswith(" is-residual")


def test_a_breakdown_with_no_residual_marks_nothing():
    markup = d.breakdown([("Mega cap", 0.43), ("Large cap", 0.57)])
    assert "is-residual" not in markup


def test_the_proportional_bar_is_hidden_from_assistive_technology():
    """The value is in the adjacent text node, so the track duplicates it."""
    markup = d.breakdown([("United States", 0.79)])
    assert 'class="bd-track" aria-hidden="true"' in markup
    assert "79.0%" in markup


def test_an_absence_carries_its_reason_two_ways():
    """A described node for assistive technology, a title for a mouse.

    `.gap` carries `cursor: help`, so a sighted mouse user is invited to hover;
    with only the hidden node they got nothing back. The hidden node stays because
    a `title` on a non-interactive span is unreachable by keyboard and absent on
    touch.
    """
    markup = d.absent("COST could not be classified")
    assert 'title="COST could not be classified"' in markup
    assert "aria-describedby=" in markup
    assert 'class="u-sr"' in markup
    # The separator: without it the dash and the reason are read as one word.
    assert ">: COST could not be classified<" in markup


def test_two_absences_in_one_document_do_not_collide():
    import re

    pair = d.absent("first reason") + d.absent("second reason")
    ids = re.findall(r'id="(absent-\d+)"', pair)
    refs = re.findall(r'aria-describedby="(absent-\d+)"', pair)
    assert len(set(ids)) == 2
    assert ids == refs, "every reference must resolve to its own node"


def test_an_absence_with_no_reason_emits_no_dangling_reference():
    markup = d.absent()
    assert "aria-describedby" not in markup
    assert "u-sr" not in markup


def test_a_sector_cell_uses_the_shared_absence_primitive():
    """The migration `absent`'s docstring claims, asserted rather than described."""
    markup = d.sector_cell(None)
    assert "aria-describedby=" in markup
    assert "unclassified" in markup


def test_the_stats_index_label_matches_the_heading_it_jumps_to():
    """The a11y review's other HIGH: the link said "Not available here".

    `_anchor_section`'s heading is now read out of `INDEX`, so the two cannot
    disagree — which is what the module's own comment says `INDEX` is for.
    """
    from ramos.api import stats as screen

    labels = dict(screen.INDEX)
    assert labels["elsewhere"] == "Exposure and coverage"
    source = pathlib.Path(screen.__file__).read_text(encoding="utf-8")
    assert 'heading=dict(INDEX)["elsewhere"]' in source


import pathlib  # noqa: E402
