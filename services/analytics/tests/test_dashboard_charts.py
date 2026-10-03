"""The chart primitive and the recent-window registry. Pure: no database.

`api/charts.py` is the one new drawing primitive, and it is worth testing away
from a screen because almost everything that can go wrong with a chart is
arithmetic or markup rather than data: a tick on a day the window does not
contain, an axis that omits zero, a line whose first point is not zero, an SVG a
screen reader will try to read, a number formatted twice.
"""

from __future__ import annotations

import re
from datetime import date, timedelta

import pytest

from ramos.api import charts
from ramos.scenarios import registry


# =============================================================== the fixtures


def _sessions(count: int, *, start: date = date(2026, 1, 5)) -> list[str]:
    """Weekday sessions, which is what every real series is."""
    out: list[str] = []
    day = start
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day.isoformat())
        day += timedelta(days=1)
    return out


def _series(
    label: str, days: list[str], values: list[float], **over
) -> dict:
    base = {
        "key": label.lower().replace(" ", "-"),
        "label": label,
        "kind": "benchmark",
        "is_reference": False,
        "available": True,
        "points": [{"day": d, "value": v} for d, v in zip(days, values)],
    }
    base.update(over)
    return base


@pytest.fixture
def two_lines() -> list[dict]:
    days = _sessions(60)
    model = [0.0] + [(-0.002 * i) for i in range(1, 60)]
    bench = [0.0] + [(-0.004 * i) for i in range(1, 60)]
    return [
        _series("MODEL 1", days, model, kind="model"),
        _series("S&P 500", days, bench, is_reference=True),
    ]


# ============================================================ the y axis


def test_the_y_axis_always_includes_zero() -> None:
    """Cumulative return crossing back through its start is the chart's point.

    A range entirely below zero still gets zero as its top tick, because "this
    never recovered" is read off the position of that line and nothing else.
    """
    for low, high in ((-0.30, -0.05), (0.02, 0.44), (-0.11, 0.06), (0.0, 0.0)):
        ticks = charts._nice_ticks(low, high)
        assert 0.0 in ticks, f"zero missing from {low}..{high}: {ticks}"


def test_the_y_axis_spans_the_data() -> None:
    for low, high in ((-0.30, -0.05), (0.02, 0.44), (-0.11, 0.06)):
        ticks = charts._nice_ticks(low, high)
        assert min(ticks) <= min(low, 0.0) + 1e-12
        assert max(ticks) >= max(high, 0.0) - 1e-12


def test_the_y_axis_uses_numbers_a_reader_recognises() -> None:
    """Every step comes off a fixed ladder, so no axis reads `-13.7%`."""
    ticks = charts._nice_ticks(-0.137, 0.041)
    steps = {round(b - a, 10) for a, b in zip(ticks, ticks[1:])}
    assert len(steps) == 1, f"uneven steps: {ticks}"
    assert steps.pop() in charts._STEPS


def test_the_axis_never_renders_a_negative_zero() -> None:
    """`round(-0.0, 10)` is `-0.0`, and an axis reading `-0.0%` looks like a bug.

    It looked like one because it was one: the tick nearest the baseline arrived
    negative and the house formatter printed the sign.
    """
    for low, high in ((-0.12, 0.05), (-0.5, 0.5), (-0.003, 0.001)):
        for tick in charts._nice_ticks(low, high):
            assert not (tick == 0 and str(tick).startswith("-")), tick
            assert "-0.00%" != charts.d.pct(tick)


# ============================================================ the x axis


@pytest.mark.parametrize(
    "count,grain",
    [(40, "day"), (115, "month"), (358, "quarter"), (1300, "year")],
)
def test_the_x_axis_grain_follows_the_window(count: int, grain: str) -> None:
    """Month names every few days, or one label per year on nineteen years, are
    the two ways this goes wrong. The grain is chosen from the span."""
    ticks = charts._date_ticks(_sessions(count))
    labels = [t[1] for t in ticks]
    assert labels, "no ticks at all"
    if grain == "day":
        assert all(re.match(r"^\d{2} \w{3}$", x) for x in labels), labels
    elif grain == "month":
        assert all(re.match(r"^\w{3}$", x) for x in labels), labels
    elif grain == "quarter":
        assert all(re.match(r"^\w{3} \d{2}$", x) for x in labels), labels
    else:
        assert all(re.match(r"^\d{4}$", x) for x in labels), labels


def test_every_x_tick_sits_on_a_session_the_window_contains() -> None:
    """Ticks are detected in the day list, never generated from a calendar.

    A generated month boundary lands on a weekend about a third of the time and
    then has no x position at all.
    """
    for count in (40, 115, 358, 1300):
        days = _sessions(count)
        for index, _label in charts._date_ticks(days):
            assert 0 <= index < len(days)


def test_the_x_axis_never_ships_more_labels_than_it_can_fit() -> None:
    for count in (40, 115, 358, 1300, 4900):
        ticks = charts._date_ticks(_sessions(count))
        assert len(ticks) <= 8, f"{count} sessions produced {len(ticks)} labels"


def test_the_last_x_label_is_the_window_end() -> None:
    """A reader looks for the end date. An even stride can drop it, so it is
    swapped in rather than left to chance."""
    days = _sessions(4900)
    ticks = charts._date_ticks(days)
    assert ticks[-1][0] > len(days) * 0.8, ticks


# ========================================================== the markup


def test_the_svg_is_hidden_from_assistive_technology(two_lines) -> None:
    """Five series over a thousand sessions has no sentence-sized description.

    So the SVG is `aria-hidden` and the accessible reading is the real table
    below -- the pattern the chord diagram and the cockpit scatter already use.
    The alternative, `role="img"` with an `aria-label`, is right only for a chart
    whose whole content fits in one sentence.
    """
    html = charts.line_chart(two_lines, id="t", label="Cumulative return")
    svg = re.search(r"<svg[^>]*>", html).group(0)
    assert 'aria-hidden="true"' in svg
    assert 'focusable="false"' in svg
    assert "role=" not in svg, "an aria-hidden chart must not also claim a role"


def test_the_chart_carries_a_table_of_every_session(two_lines) -> None:
    html = charts.line_chart(two_lines, id="t", label="Cumulative return")
    assert "Every session as a table" in html
    assert "<table" in html
    # One row per session on the spine, plus the header row.
    assert html.count("<tr>") >= len(two_lines[0]["points"])


def test_the_chart_has_both_axes(two_lines) -> None:
    html = charts.line_chart(two_lines, id="t", label="Cumulative return")
    assert 'class="lc-ylab"' in html, "no y axis labels"
    assert 'class="lc-xlab"' in html, "no x axis labels"
    assert 'data-zero="1"' in html, "no zero baseline"


def test_the_zero_line_is_drawn_as_a_rule_not_a_hair(two_lines) -> None:
    """The one gridline that means something is marked so CSS can weight it."""
    html = charts.line_chart(two_lines, id="t", label="x")
    assert html.count('data-zero="1"') == 1


def test_every_series_gets_its_own_treatment(two_lines) -> None:
    html = charts.line_chart(two_lines, id="t", label="x")
    assert 'class="lc-line q1"' in html
    assert 'class="lc-line q2"' in html


def test_a_sixth_series_reuses_the_fifth_rather_than_wrapping() -> None:
    """Clamped, not modulo. Wrapping would give series six the same treatment as
    series one, which is worse than sharing with five: two lines that look
    identical at opposite ends of the legend."""
    assert charts.slot(0) == "q1"
    assert charts.slot(4) == "q5"
    assert charts.slot(5) == "q5"
    assert charts.slot(99) == "q5"


def test_the_scrubber_is_a_native_range_input(two_lines) -> None:
    """The keyboard and touch path, and deliberately native.

    Arrows, Home, End and the Page keys all work already, it inherits the
    product's one focus ring, and `risk.js` established the pattern. A custom
    control would have to reimplement all of it and would reach neither.
    """
    html = charts.line_chart(two_lines, id="t", label="x")
    assert 'type="range"' in html
    assert 'class="lc-scrub"' in html
    assert f'max="{len(two_lines[0]["points"]) - 1}"' in html


def test_the_readout_is_a_polite_live_region_and_the_tooltip_is_not(two_lines) -> None:
    """Two nodes, on purpose.

    The `<output>` is the assistive-technology path and is polite. The tooltip is
    `aria-hidden` and exists only for a pointer. One node serving both would
    either announce on every pixel of pointer movement or be invisible to a
    keyboard reader.
    """
    html = charts.line_chart(two_lines, id="t", label="x")
    assert 'aria-live="polite"' in html
    tip = re.search(r'<div class="lc-tip"[^>]*>', html).group(0)
    assert 'aria-hidden="true"' in tip
    assert "aria-live" not in tip


def test_no_number_is_formatted_twice(two_lines) -> None:
    """Every value crosses to JavaScript already formatted, and only formatted.

    A `toFixed(2)` in the browser would be a second formatter, and a second
    formatter is how the same figure ends up with two last digits -- the rule
    `deliverables/format.py` exists to enforce.

    The guarantee is now structural rather than a convention: **there is no raw
    value on the wire at all.** A `data-v` carrying the unformatted number shipped
    for one cycle beside `data-t`; `chart.js` parsed it into the per-day index and
    never read it, so it was ten bytes a point of standing invitation to format in
    the browser. The dot's y position comes off the polyline's own `points`, which
    the server drew, so nothing client-side needs a number to do arithmetic on.
    """
    html = charts.line_chart(two_lines, id="t", label="x")
    assert 'data-t="' in html, "no pre-formatted values for the readout"
    assert 'data-daylabels="' in html, "no pre-formatted dates"
    assert "data-v=" not in html, (
        "a raw value is on the wire; nothing reads one, and its presence is how a "
        "second formatter gets written"
    )
    formatted = re.search(r'data-t="([^"]*)"', html).group(1).split(charts.SERIES_SEP)
    assert len(formatted) == len(two_lines[0]["points"])
    # Every string is already a rendered percentage, not a bare float.
    assert all("%" in v for v in formatted), formatted[:3]

def test_a_subject_with_no_points_is_named_rather_than_dropped(two_lines) -> None:
    """A line missing from a chart is indistinguishable from one never asked for.

    So it is stated in words, with its reason, outside the figure.
    """
    absent = {
        "key": "gone",
        "label": "MODEL 9",
        "kind": "model",
        "points": [],
        "why": "only 28% of gross exposure had history over this window",
    }
    html = charts.line_chart(two_lines + [absent], id="t", label="x")
    assert "could not be drawn" in html
    assert "MODEL 9" in html
    assert "28%" in html


def test_a_chart_with_nothing_to_draw_renders_nothing(two_lines) -> None:
    assert charts.line_chart([], id="t", label="x") == ""
    assert charts.line_chart(
        [{"key": "a", "label": "A", "points": []}], id="t", label="x"
    ) == ""


def test_the_lines_share_one_vertical_scale(two_lines) -> None:
    """Separate scales make two subjects look alike while their returns differ by
    a factor of three, which is the opposite of what a comparison is for."""
    html = charts.line_chart(two_lines, id="t", label="x")
    polylines = re.findall(r'<polyline class="lc-line q\d" points="([^"]*)"', html)
    assert len(polylines) == 2
    lows = []
    for points in polylines:
        ys = [float(p.split(",")[1]) for p in points.split()]
        lows.append(max(ys))
    # The benchmark falls twice as far, so its lowest point must be lower on the
    # page (a larger y) than the model's. Equal lows would mean two scales.
    assert lows[1] > lows[0], "the two lines appear to be on separate scales"


# ================================================ the recent-window registry


def test_the_canonical_crisis_windows_are_untouched() -> None:
    """The four dislocations keep their exact dates, keys and category.

    Their dates are their mathematical identity: a window that moved by a
    fortnight is a different scenario and every stored fingerprint that quoted it
    becomes unreproducible.
    """
    canonical = {w.key: w for w in registry.HISTORICAL_WINDOWS}
    assert set(canonical) == {
        "gfc_2008",
        "covid_crash_2020",
        "covid_round_trip_2020",
        "inflation_rates_2022",
    }
    assert canonical["gfc_2008"].start == date(2007, 10, 9)
    assert canonical["gfc_2008"].end == date(2009, 3, 9)
    assert canonical["covid_crash_2020"].start == date(2020, 2, 19)
    assert canonical["covid_crash_2020"].end == date(2020, 3, 23)
    assert canonical["inflation_rates_2022"].start == date(2022, 1, 3)
    assert canonical["inflation_rates_2022"].end == date(2022, 10, 12)
    for window in registry.HISTORICAL_WINDOWS:
        assert window.category == "crisis"


def test_the_recent_windows_are_additive() -> None:
    assert len(registry.RECENT_WINDOWS) == 4
    assert len(registry.ALL_WINDOWS) == len(registry.HISTORICAL_WINDOWS) + 4
    # Canonical first, so a screen listing them in order leads with the crises.
    assert registry.ALL_WINDOWS[: len(registry.HISTORICAL_WINDOWS)] == (
        registry.HISTORICAL_WINDOWS
    )
    for window in registry.RECENT_WINDOWS:
        assert window.category == "recent"


def test_every_recent_window_states_measured_evidence() -> None:
    """A window's rationale has to say which closes located it.

    The shipped four each quote a real peak and trough; a recent window added
    without that is a date somebody chose, which is what §20 forbids.
    """
    for window in registry.RECENT_WINDOWS:
        assert window.rationale, window.key
        assert window.description, window.key
        assert window.recovery_note, window.key
        # **Two closes.** That is the actual requirement -- the window was located
        # by reading stored closes -- and it is what makes the dates evidence
        # rather than a choice. An earlier version of this also demanded a `%`,
        # which is stricter than the rule: the round-trip window quotes the peak
        # and the recovery close and leaves the depth to its sibling, and there is
        # nothing wrong with that.
        closes = re.findall(r"\d+\.\d\d", window.rationale)
        assert len(closes) >= 2, (window.key, closes)
        assert window.start < window.end


def test_every_window_is_findable_by_key() -> None:
    for window in registry.ALL_WINDOWS:
        assert registry.window(window.key) is window
        assert registry.scenario(window.key) is not None


def test_the_recent_windows_start_after_the_late_listings() -> None:
    """They exist to be replayable by a book of recently-listed funds.

    The three EGG funds listed in late December 2024; a recent window starting
    before that would fail for exactly the reason the crisis windows do.
    """
    for window in registry.RECENT_WINDOWS:
        assert window.start >= date(2025, 1, 1), window.key


def test_no_window_is_offered_before_the_stored_spine() -> None:
    for window in registry.ALL_WINDOWS:
        assert window.start >= registry.SPINE_FLOOR, window.key
