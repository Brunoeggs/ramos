"""Alignment, sector normalization and the risk-free curve."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from ramos.marketdata.calendar import align_series, window_floor
from ramos.marketdata.sectors import Sector, normalize_sector, unmapped_labels
from ramos.marketdata.types import AdjustmentBasis, ReturnSeries
from ramos.rates.riskfree import RiskFreeCurve, annual_to_daily, parse_rate_series


def _series(ticker: str, start: date, n: int, value: float = 0.001) -> ReturnSeries:
    days = []
    day = start
    while len(days) < n:
        if day.weekday() < 5:
            days.append(day)
        day += timedelta(days=1)
    return ReturnSeries(
        ticker=ticker,
        days=tuple(days),
        returns=tuple([value] * n),
        basis=AdjustmentBasis.TOTAL_RETURN,
        source_basis=AdjustmentBasis.PRICE_RETURN,
        dividends_applied=True,
    )


# ------------------------------------------------------------------- alignment


def test_alignment_uses_intersection_and_names_the_constraint():
    """A late-listing holding must bound the window, and be reportable."""
    old = _series("OLD", date(2010, 1, 4), 3300)  # ~2010 -> 2022
    new = _series("NEW", date(2021, 1, 4), 300)  # ~2021 -> 2022
    result = align_series([old, new])

    assert result.start >= date(2021, 1, 4)
    assert result.constraining_ticker == "NEW"
    assert set(result.columns) == {"OLD", "NEW"}
    assert all(len(col) == result.observations for col in result.columns.values())


def test_alignment_with_no_overlap_returns_empty():
    a = _series("A", date(2008, 1, 2), 100)
    b = _series("B", date(2024, 1, 2), 100)
    result = align_series([a, b])
    assert result.observations == 0


def test_alignment_respects_explicit_bounds():
    a = _series("A", date(2020, 1, 2), 400)
    b = _series("B", date(2020, 1, 2), 400)
    result = align_series([a, b], start=date(2021, 1, 1))
    assert result.start >= date(2021, 1, 1)


def test_single_series_has_no_constraining_ticker():
    result = align_series([_series("ONLY", date(2020, 1, 2), 50)])
    assert result.constraining_ticker is None
    assert result.observations == 50


def test_window_floor_is_the_latest_start():
    coverage = {
        "A": (date(2007, 1, 3), date(2026, 1, 2)),
        "B": (date(2021, 6, 1), date(2026, 1, 2)),
    }
    assert window_floor(coverage) == date(2021, 6, 1)


def test_years_helper():
    result = align_series([_series("A", date(2020, 1, 2), 252)])
    assert result.years(252) == pytest.approx(1.0)


# --------------------------------------------------------------------- sectors


@pytest.mark.parametrize(
    "raw,expected",
    [
        # scheme A: /stock/{t}/info
        ("Technology", Sector.INFORMATION_TECHNOLOGY),
        ("Financial Services", Sector.FINANCIALS),
        ("Consumer Cyclical", Sector.CONSUMER_DISCRETIONARY),
        ("Consumer Defensive", Sector.CONSUMER_STAPLES),
        ("Basic Materials", Sector.MATERIALS),
        ("Healthcare", Sector.HEALTH_CARE),
        # scheme B: /companies/{t}/profile (upper case)
        ("TECHNOLOGY", Sector.INFORMATION_TECHNOLOGY),
        ("HEALTHCARE", Sector.HEALTH_CARE),
        # scheme C: /etfs/{t}/weights (FactSet style)
        ("Health Technology", Sector.HEALTH_CARE),
        ("Electronic Technology", Sector.INFORMATION_TECHNOLOGY),
        ("Technology Services", Sector.INFORMATION_TECHNOLOGY),
        ("Process Industries", Sector.MATERIALS),
        ("Non-Energy Minerals", Sector.MATERIALS),
        ("Distribution Services", Sector.INDUSTRIALS),
        ("Industrial Services", Sector.INDUSTRIALS),
        ("Retail Trade", Sector.CONSUMER_DISCRETIONARY),
        ("Consumer Non-Durables", Sector.CONSUMER_STAPLES),
        ("Finance", Sector.FINANCIALS),
        ("Energy Minerals", Sector.ENERGY),
    ],
)
def test_all_three_taxonomies_map_to_one_canonical_set(raw, expected):
    assert normalize_sector(raw) is expected


def test_taxonomies_converge_on_the_same_answer():
    """The point of the mapping: three vendor spellings, one sector."""
    assert (
        normalize_sector("Technology")
        is normalize_sector("TECHNOLOGY")
        is normalize_sector("Electronic Technology")
    )


def test_whitespace_and_case_insensitive():
    assert normalize_sector("  technology  ") is Sector.INFORMATION_TECHNOLOGY
    assert normalize_sector("HEALTH   TECHNOLOGY") is Sector.HEALTH_CARE


def test_unknown_sector_degrades_rather_than_raising():
    assert normalize_sector("Warp Drive Manufacturing") is Sector.UNCLASSIFIED
    assert normalize_sector(None) is Sector.UNCLASSIFIED
    assert normalize_sector("") is Sector.UNCLASSIFIED


def test_unmapped_labels_surfaces_gaps():
    labels = unmapped_labels(["Technology", "Warp Drive", "Finance", "Warp Drive"])
    assert labels == ["Warp Drive"]


# ----------------------------------------------------------------- risk-free


RATE_PAYLOAD = {
    "name": "3-Month Treasury",
    "unit": "percent",
    "interval": "monthly",
    "data": [
        {"value": 3.87, "date": "2026-07-01"},
        {"value": 3.81, "date": "2026-06-01"},
        {"value": 3.69, "date": "2026-05-01"},
    ],
}


def test_rate_series_parsed_ascending_as_fractions():
    obs = parse_rate_series(RATE_PAYLOAD)
    assert [d.month for d, _ in obs] == [5, 6, 7]
    assert obs[-1][1] == pytest.approx(0.0387)


def test_curve_steps_and_does_not_interpolate():
    curve = RiskFreeCurve(parse_rate_series(RATE_PAYLOAD))
    # Mid-June holds June's value, not something between June and July.
    assert curve.annual_rate(date(2026, 6, 15)) == pytest.approx(0.0381)
    assert curve.annual_rate(date(2026, 7, 1)) == pytest.approx(0.0387)
    # Past the last observation the final value persists.
    assert curve.annual_rate(date(2026, 8, 17)) == pytest.approx(0.0387)


def test_curve_flags_extrapolation():
    curve = RiskFreeCurve(parse_rate_series(RATE_PAYLOAD))
    assert curve.covers(date(2026, 6, 15))
    assert not curve.covers(date(2026, 8, 17))
    assert not curve.covers(date(2020, 1, 1))


def test_geometric_deannualization_compounds_back():
    daily = annual_to_daily(0.0387, 252)
    assert (1.0 + daily) ** 252 == pytest.approx(1.0387)
    # The naive r/252 does not compound back correctly.
    assert daily < 0.0387 / 252


def test_daily_series_aligns_to_days():
    curve = RiskFreeCurve(parse_rate_series(RATE_PAYLOAD))
    days = [date(2026, 6, 15), date(2026, 7, 15)]
    assert len(curve.daily_series(days)) == 2


def test_empty_curve_is_safe():
    curve = RiskFreeCurve([])
    assert curve.annual_rate(date(2026, 1, 1)) == 0.0
    assert not curve.covers(date(2026, 1, 1))
