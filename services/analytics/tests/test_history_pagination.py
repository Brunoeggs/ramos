"""Deep-history pagination: can Ramos retrieve more than one vendor page?

No database, no network. The vendor is a fake whose pages are declared by each
test, because the property under test is "what happens when a page is missing,
repeated or broken" and a live response cannot be asked to misbehave on demand.

The defect these exist for: the vendor caps a response at ~2,500 raw rows and
returns up to three rows per calendar day, so one request yields ~830-2,000
regular sessions REGARDLESS of `timeframe`. Asking for 20Y and receiving three
years was invisible to every caller.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from ramos.pipeline.securities import (
    MAX_HISTORY_PAGES,
    fetch_history,
    merge_pages,
    timeframe_start,
)

START = date(2010, 1, 4)


def _rows(first: date, n: int, *, level: float = 100.0):
    """Vendor-shaped rows: one regular session per weekday, plus extended rows."""
    out, day = [], first
    for i in range(n):
        while day.weekday() >= 5:
            day += timedelta(days=1)
        stamp = day.isoformat()
        px = level + i * 0.01
        for market_time in ("pr", "r", "po"):
            out.append({
                "date": stamp, "market_time": market_time,
                "open": px, "high": px * 1.001, "low": px * 0.999,
                "close": px, "volume": 1000,
            })
        day += timedelta(days=1)
    return out


def _days(rows):
    return sorted({r["date"] for r in rows})


class FakeClient:
    """Serves a fixed universe of sessions, at most `page_size` per request."""

    def __init__(self, first: date, total: int, page_size: int = 300):
        self.all_rows = _rows(first, total)
        self.page_size = page_size
        self.calls: list[str | None] = []
        self.fail_on: set[int] = set()
        self.empty_after: int | None = None

    def daily_ohlc(self, ticker, timeframe="20Y", end_date=None):
        self.calls.append(end_date)
        n = len(self.calls)
        if n in self.fail_on:
            raise RuntimeError(f"vendor error on call {n}")
        if self.empty_after is not None and n > self.empty_after:
            return []
        rows = self.all_rows
        if end_date is not None:
            rows = [r for r in rows if r["date"] <= end_date]
        days = _days(rows)[-self.page_size:]
        keep = set(days)
        return [r for r in rows if r["date"] in keep]


# ------------------------------------------------------------------ 1, 2, 5, 8

def test_a_single_page_history_needs_one_request():
    c = FakeClient(START, 200, page_size=300)
    got = fetch_history(c, "X", max_pages=5)
    assert got.pages == 1
    assert len(got.bars) == 200
    assert got.complete


def test_a_multi_page_history_is_walked_backward_to_exhaustion():
    c = FakeClient(START, 1000, page_size=300)
    got = fetch_history(c, "X", max_pages=10)
    assert got.pages >= 4
    assert len(got.bars) == 1000
    assert got.complete
    assert got.stopped == "vendor exhausted"
    # Each request after the first asks for strictly older data.
    assert c.calls[0] is None
    assert all(c.calls[i] > c.calls[i + 1] for i in range(1, len(c.calls) - 1))


def test_no_additional_history_stops_after_one_page():
    c = FakeClient(START, 120, page_size=300)
    got = fetch_history(c, "X", max_pages=5)
    assert got.pages == 1 and got.complete
    assert len(c.calls) == 2  # one real page, one that proves exhaustion


def test_bars_come_back_in_strict_chronological_order():
    c = FakeClient(START, 700, page_size=250)
    got = fetch_history(c, "X", max_pages=10)
    days = [b.day for b in got.bars]
    assert days == sorted(days)
    assert len(set(days)) == len(days)


# --------------------------------------------------------------- 3, 4: overlap

def test_overlapping_pages_produce_one_bar_per_day():
    a = date(2020, 1, 6)
    page_new = [b for b in _bars_from(_rows(a, 10))]
    page_old = [b for b in _bars_from(_rows(a, 6))]   # fully contained in the new
    merged = merge_pages([page_new, page_old])
    assert len(merged) == 10
    assert [m.day for m in merged] == sorted({m.day for m in merged})


def test_the_newer_page_wins_a_duplicated_day():
    """Page 0 is the most recent request, so a backfill must not overwrite a
    corrected recent bar with a staler copy of the same day."""
    a = date(2020, 1, 6)
    fresh = _bars_from(_rows(a, 3, level=100.0))
    stale = _bars_from(_rows(a, 3, level=500.0))
    merged = merge_pages([fresh, stale])
    assert [m.close for m in merged] == [b.close for b in fresh]


def _bars_from(rows):
    from ramos.marketdata import regular_session_bars
    return sorted(regular_session_bars(rows), key=lambda b: b.day)


# --------------------------------------------------- 6, 7: empty and failure

def test_an_empty_first_response_is_reported_not_crashed():
    c = FakeClient(START, 0, page_size=300)
    got = fetch_history(c, "X", max_pages=3)
    assert got.bars == []
    assert got.pages == 0
    assert got.stopped == "no history"


def test_a_failed_intermediate_page_never_reports_a_complete_history():
    """THE ONE THAT MATTERS. A truncated history that presents itself as whole is
    how a confident wrong volatility reaches a screen."""
    c = FakeClient(START, 1000, page_size=300)
    c.fail_on = {3}
    got = fetch_history(c, "X", max_pages=10)
    assert got.complete is False
    assert got.stopped == "error"
    assert got.error and "page 3 failed" in got.error
    assert got.bars, "the pages that did succeed are still returned"
    assert len(got.bars) < 1000


def test_a_failed_first_page_yields_nothing_and_says_so():
    c = FakeClient(START, 500, page_size=300)
    c.fail_on = {1}
    got = fetch_history(c, "X", max_pages=5)
    assert got.bars == [] and got.pages == 0 and got.complete is False


def test_a_vendor_that_goes_empty_mid_walk_is_treated_as_exhausted():
    c = FakeClient(START, 1000, page_size=300)
    c.empty_after = 2
    got = fetch_history(c, "X", max_pages=10)
    assert got.complete
    assert got.stopped == "vendor exhausted"


# ------------------------------------------------------- 9, 12: idempotent, cutoff

def test_repeating_the_walk_returns_an_identical_series():
    c1, c2 = FakeClient(START, 900, page_size=300), FakeClient(START, 900, page_size=300)
    a = fetch_history(c1, "X", max_pages=10)
    b = fetch_history(c2, "X", max_pages=10)
    assert [(x.day, x.close) for x in a.bars] == [(y.day, y.close) for y in b.bars]


def test_an_explicit_historical_cutoff_stops_the_walk_early():
    c = FakeClient(START, 2000, page_size=300)
    cutoff = date(2015, 1, 2)
    got = fetch_history(c, "X", since=cutoff, max_pages=12)
    assert got.complete
    assert got.stopped == "reached requested history"
    assert got.earliest <= cutoff
    # It stopped rather than draining the vendor.
    assert len(got.bars) < 2000


def test_the_page_cap_bounds_the_walk_and_is_reported():
    c = FakeClient(START, 100000, page_size=300)
    got = fetch_history(c, "X", max_pages=3)
    assert got.pages == 3
    assert got.complete is False
    assert got.stopped == "max_pages"


def test_a_repeated_page_cannot_loop_forever():
    """A vendor that ignores `end_date` and serves the same window would otherwise
    spin until the cap. Adding no new day is treated as exhaustion."""

    class Stuck(FakeClient):
        def daily_ohlc(self, ticker, timeframe="20Y", end_date=None):
            self.calls.append(end_date)
            days = _days(self.all_rows)[-self.page_size:]
            keep = set(days)
            return [r for r in self.all_rows if r["date"] in keep]

    c = Stuck(START, 900, page_size=300)
    got = fetch_history(c, "X", max_pages=12)
    assert got.stopped == "vendor exhausted"
    assert len(c.calls) == 2


def test_the_default_page_cap_is_bounded():
    assert 1 <= MAX_HISTORY_PAGES <= 50


# ------------------------------------------- 10, 11: reconciliation across pages

def test_a_split_spanning_a_page_boundary_is_still_reconciled():
    """Reconciliation runs on the MERGED series, so a split whose boundary falls
    between two pages is seen exactly as if one request had returned everything.
    """
    from ramos.marketdata.anomalies import SplitVerdict, reconcile_splits
    from ramos.marketdata.types import Split

    old = _bars_from(_rows(date(2020, 1, 6), 40, level=25.0))
    new = _bars_from(_rows(old[-1].day + timedelta(days=3), 40, level=100.0))
    # Deliberately supplied newest-page-first, as the walk produces them.
    merged = merge_pages([new, old])
    split = Split(effective_date=new[0].day, factor=0.25)
    repaired, checks = reconcile_splits(merged, [split])
    assert [c.verdict for c in checks] == [SplitVerdict.UNADJUSTED]
    assert repaired[0].close == pytest.approx(old[0].close * 4.0)
    assert repaired[-1].close == pytest.approx(new[-1].close)


def test_existing_recent_bars_are_preserved_by_a_backfill():
    """A backfill adds older sessions and must leave the newest ones untouched."""
    c = FakeClient(START, 900, page_size=300)
    shallow = fetch_history(c, "X", max_pages=1)
    c2 = FakeClient(START, 900, page_size=300)
    deep = fetch_history(c2, "X", max_pages=10)
    recent = {b.day: b.close for b in shallow.bars}
    for bar in deep.bars:
        if bar.day in recent:
            assert bar.close == pytest.approx(recent[bar.day])
    assert len(deep.bars) > len(shallow.bars)


# ------------------------------------------ 13: the timeframe bounds the WALK
#
# The defect these exist for. The vendor caps a response by ROW COUNT and
# ignores `timeframe` for that purpose, so the walk cannot read "enough" off any
# single page. With no floor of its own it kept asking for older data until the
# vendor ran out or `max_pages` bit -- which on the on-demand refresh
# (`TIMEFRAME = "1Y"`) meant twelve requests and twelve years for a caller that
# wanted one. Measured before the fix: 12 calls and 3,024 sessions for a request
# whose window is ~252.


def test_a_one_year_request_does_not_walk_twenty_years_back():
    """THE ONE THAT MATTERS for vendor spend. `TIMEFRAME` is the refresh's own
    bound and must bound the walk, not merely the first request."""
    c = FakeClient(START, 5000, page_size=252)
    got = fetch_history(c, "X", timeframe="1Y")
    assert got.stopped == "reached requested history"
    assert got.complete
    assert len(c.calls) <= 2, f"a 1Y refresh issued {len(c.calls)} vendor requests"
    # It still covers the year it asked for.
    assert (got.latest - got.earliest).days >= 365


def test_a_twenty_year_request_still_reaches_deep_history():
    """The floor must not truncate the walk pagination was built for."""
    c = FakeClient(START, 5000, page_size=2000)
    got = fetch_history(c, "X", timeframe="20Y")
    assert got.complete
    assert len(got.bars) == 5000, "the deep-history walk was truncated"
    assert got.stopped == "vendor exhausted"


def test_an_explicit_since_overrides_the_timeframe_floor():
    """`since` is the caller stating the window directly and still wins."""
    c = FakeClient(START, 3000, page_size=300)
    cutoff = date(2014, 1, 2)
    got = fetch_history(c, "X", timeframe="1Y", since=cutoff, max_pages=12)
    assert got.earliest <= cutoff
    assert got.stopped == "reached requested history"
    # Far more than the single page a bare 1Y would have stopped at.
    assert len(c.calls) > 2


def test_an_unreadable_timeframe_implies_no_floor():
    """An unparseable timeframe leaves the walk exactly as it was rather than
    inventing a bound and silently truncating a history."""
    c = FakeClient(START, 900, page_size=300)
    got = fetch_history(c, "X", timeframe="whenever", max_pages=10)
    assert got.complete and got.stopped == "vendor exhausted"
    assert len(got.bars) == 900


def test_the_floor_is_anchored_on_the_data_not_the_clock():
    """A stale feed or a machine an hour off must not change how much history is
    fetched. The anchor is the newest bar the vendor actually returned."""
    old = FakeClient(date(1990, 1, 2), 3000, page_size=252)
    recent = FakeClient(date(2015, 1, 2), 3000, page_size=252)
    a = fetch_history(old, "X", timeframe="1Y")
    b = fetch_history(recent, "X", timeframe="1Y")
    assert len(old.calls) == len(recent.calls)
    assert len(a.bars) == len(b.bars)


def test_the_floor_cannot_be_moved_by_a_later_page():
    """Computed once, from page 0, so a later page cannot extend the walk."""
    c = FakeClient(START, 5000, page_size=252)
    fetch_history(c, "X", timeframe="2Y")
    assert len(c.calls) <= 4


@pytest.mark.parametrize(
    "text, expected_days",
    [("1Y", 366), ("20Y", 20 * 366), ("1M", 31), ("6M", 6 * 31), ("5D", 5), ("2W", 14)],
)
def test_timeframe_start_counts_back_from_the_anchor(text, expected_days):
    anchor = date(2026, 9, 18)
    assert timeframe_start(text, anchor) == anchor - timedelta(days=expected_days)


@pytest.mark.parametrize("text", ["", "Y", "0Y", "-1Y", "1X", "twenty", "1.5Y", None])
def test_timeframe_start_refuses_what_it_cannot_read(text):
    assert timeframe_start(text, date(2026, 9, 18)) is None


def test_the_year_and_month_floors_round_outward():
    """Never tighter than the window requested: a 365-day year or a 30-day month
    would drop the oldest sessions of the window the caller asked for."""
    anchor = date(2026, 9, 18)
    assert (anchor - timeframe_start("1Y", anchor)).days >= 365
    assert (anchor - timeframe_start("1M", anchor)).days >= 31
