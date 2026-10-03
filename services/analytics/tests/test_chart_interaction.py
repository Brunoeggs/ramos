"""Interactive analytical charts on Analytics and Benchmarks.

Behavioural, not source-string assertions: these render the real screens and the
real payloads and read what a browser would receive. Where a source check does
appear it is because the property genuinely is one -- "no JavaScript computes a
return" is a fact about a file, and asserting it against rendered HTML would not
be asserting it at all.

The pure half needs no database and runs anywhere; the screen half is skipped
when there is nothing analysable to draw.
"""

from __future__ import annotations

import ast
import pathlib
import re
from datetime import date, datetime, timedelta

import pytest

from ramos import provenance
from ramos.api import charts
from ramos.api import design as d
from ramos.comparison import timeframes
from ramos.pipeline.analytics import CHART_POINTS, _points_at, chart_indexes


# ============================================================ the sampler


def _curve(n: int, trough_at: int, depth: float = -0.55) -> list[float]:
    values = [-0.02 - 0.001 * (i % 7) for i in range(n)]
    values[trough_at] = depth
    return values


def test_the_drawn_line_keeps_the_extreme_the_metrics_report():
    """THE DEFECT THIS SAMPLER WAS REBUILT FOR.

    Downsampling was a plain stride, so an observation between two strides was
    not drawn. On nineteen years the stride is about ten sessions -- wide enough
    to step over a one-day dislocation entirely -- and the consequence is not
    cosmetic: the panel reports `max_drawdown` from the FULL curve while the
    line beside it bottoms out somewhere shallower.

    It mattered less when the chart could not be interrogated. Now that a reader
    can scrub to the lowest drawn point and read its value, the two would
    visibly disagree.
    """
    n = 4900
    trough = 3117
    values = _curve(n, trough)
    days = tuple(date(2006, 1, 2) + timedelta(days=i) for i in range(n))

    drawn = chart_indexes([values], n)
    points = _points_at(days, values, drawn)

    assert len(points) <= CHART_POINTS * 1.2
    assert min(p["value"] for p in points) == pytest.approx(min(values))
    assert days[trough].isoformat() in {p["day"] for p in points}

    # And the plain stride it replaced genuinely missed it, which is what makes
    # this a regression test rather than a restatement.
    stride = {int(i * (n / CHART_POINTS)) for i in range(CHART_POINTS)}
    assert trough not in stride


def test_the_drawn_line_keeps_its_endpoints():
    n = 2000
    values = _curve(n, 900)
    days = tuple(date(2010, 1, 4) + timedelta(days=i) for i in range(n))
    points = _points_at(days, values, chart_indexes([values], n))
    assert points[0]["day"] == days[0].isoformat()
    assert points[-1]["day"] == days[-1].isoformat()


def test_a_short_series_is_not_sampled_at_all():
    n = 40
    values = _curve(n, 11)
    days = tuple(date(2026, 1, 5) + timedelta(days=i) for i in range(n))
    points = _points_at(days, values, chart_indexes([values], n))
    assert len(points) == n


def test_every_line_is_sampled_at_the_same_sessions():
    """The multi-series contract. A crosshair names ONE session and reads every
    subject at it, which is only meaningful if point k of each line is the same
    day. Sampling each line at its own extremes would end that quietly."""
    n = 3000
    a = _curve(n, 500, -0.61)
    b = _curve(n, 2400, -0.44)
    days = tuple(date(2012, 1, 3) + timedelta(days=i) for i in range(n))

    shared = chart_indexes([a, b], n)
    line_a = _points_at(days, a, shared)
    line_b = _points_at(days, b, shared)

    assert [p["day"] for p in line_a] == [p["day"] for p in line_b]
    # Each line still keeps its OWN extreme, on the shared calendar.
    assert min(p["value"] for p in line_a) == pytest.approx(min(a))
    assert min(p["value"] for p in line_b) == pytest.approx(min(b))


def test_the_sample_is_sorted_and_has_no_repeats():
    n = 5000
    values = _curve(n, 4000)
    drawn = chart_indexes([values], n)
    assert drawn == sorted(drawn)
    assert len(drawn) == len(set(drawn))
    assert drawn[0] == 0 and drawn[-1] == n - 1


def test_an_empty_series_samples_to_nothing():
    assert chart_indexes([], 0) == []
    assert _points_at((), [], []) == []


def test_a_day_is_a_date_only_string():
    """Phase 8: a value carrying a time could be shifted across a date boundary
    by a browser. Nothing downstream parses these back into a date -- the JS
    compares strings and renders a label the server already formatted."""
    days = (date(2026, 9, 30),)
    points = _points_at(days, [0.1], [0])
    assert points[0]["day"] == "2026-09-30"
    assert "T" not in points[0]["day"] and ":" not in points[0]["day"]


# ============================================================ the primitive


def _line(n: int = 300, start: date = date(2025, 10, 1), scale: float = 0.001):
    days = [start + timedelta(days=i) for i in range(n)]
    return [{"day": d.isoformat(), "value": scale * i} for i, d in enumerate(days)]


def _series(**over):
    base = {"key": "portfolio", "label": "Portfolio", "points": _line()}
    base.update(over)
    return base


def test_the_chart_has_both_axes_with_readable_ticks():
    html = charts.line_chart([_series()], id="c", label="Growth")
    y = re.findall(r'class="lc-ylab"[^>]*>([^<]+)<', html)
    x = re.findall(r'class="lc-xlab"[^>]*>([^<]+)<', html)
    assert len(y) >= 3, "no y axis"
    assert len(x) >= 2, "no x axis"
    assert all(v.endswith("%") for v in y), y


def test_the_x_ticks_come_from_the_real_date_domain():
    """Not a generated calendar: a tick only ever sits on a session the data
    contains, or it would fall on a weekend about a third of the time and have
    no x position."""
    points = _line(n=900)
    html = charts.line_chart([{"key": "p", "label": "P", "points": points}],
                             id="c", label="Growth")
    labels = re.findall(r'class="lc-xlab"[^>]*>([^<]+)<', html)
    # A 900-day span asks for a quarterly grain, so the labels carry a year.
    assert labels, "no x ticks"
    assert any(re.search(r"\d\d", lab) for lab in labels), labels


def test_the_tick_grain_follows_the_span():
    """3M reads as days, a year as months, five years as years -- generated from
    the domain rather than hardcoded."""
    short = re.findall(
        r'class="lc-xlab"[^>]*>([^<]+)<',
        charts.line_chart([{"key": "p", "label": "P", "points": _line(n=60)}],
                          id="c", label="x"),
    )
    long = re.findall(
        r'class="lc-xlab"[^>]*>([^<]+)<',
        charts.line_chart([{"key": "p", "label": "P", "points": _line(n=2200)}],
                          id="c", label="x"),
    )
    assert short != long
    assert any(re.fullmatch(r"\d{4}", lab) for lab in long), long


def test_the_y_domain_contains_every_plotted_observation():
    """No silent clipping: the axis grows to hold an extreme rather than the
    extreme being compressed to fit the axis."""
    points = _line(n=120)
    points[60]["value"] = 9.06  # +906%
    html = charts.line_chart([{"key": "p", "label": "P", "points": points}],
                             id="c", label="Growth")
    ticks = [
        float(v.rstrip("%").replace(",", "")) / 100.0
        for v in re.findall(r'class="lc-ylab"[^>]*>([^<]+)<', html)
    ]
    assert max(ticks) >= 9.06, ticks
    # and the point is inside the plot band
    ys = [
        float(y)
        for coords in re.findall(r'class="lc-line[^"]*" points="([^"]*)"', html)
        for _x, y in (pair.split(",") for pair in coords.split())
    ]
    assert min(ys) >= charts.PAD_T - 1
    assert max(ys) <= charts.HEIGHT - charts.PAD_B + 1


def test_every_point_carries_its_own_day_and_a_formatted_value():
    """The tooltip resolves to a REAL observation, and the string it shows was
    formatted by the server. Nothing in JavaScript formats a number here."""
    points = _line(n=50)
    html = charts.line_chart([{"key": "p", "label": "P", "points": points}],
                             id="c", label="Growth")
    days = re.search(r'class="lc-line[^"]*"[^>]*data-d="([^"]*)"', html).group(1)
    text = re.search(r'data-t="([^"]*)"', html).group(1)
    assert days.split(charts.SERIES_SEP) == [p["day"] for p in points]
    assert len(text.split(charts.SERIES_SEP)) == len(points)
    assert all(v.endswith("%") for v in text.split(charts.SERIES_SEP))


def test_the_spine_is_every_session_any_subject_holds():
    """Two subjects differing on one session must both be drawn against the
    shared position for that date, not at their own local array index."""
    a = _line(n=20)
    b = [p for p in _line(n=20) if p["day"] != a[7]["day"]]
    html = charts.line_chart(
        [{"key": "a", "label": "A", "points": a},
         {"key": "b", "label": "B", "points": b}],
        id="c", label="x",
    )
    spine = re.search(r'data-days="([^"]*)"', html).group(1).split(charts.SERIES_SEP)
    assert spine == sorted(spine)
    assert len(spine) == 20
    assert a[7]["day"] in spine


def test_a_subject_with_no_session_on_a_date_is_absent_not_interpolated():
    """Phase 8: no value is invented between observations."""
    a = _line(n=12)
    b = [p for p in a if p["day"] != a[5]["day"]]
    html = charts.line_chart(
        [{"key": "a", "label": "A", "points": a},
         {"key": "b", "label": "B", "points": b}],
        id="c", label="x",
    )
    assert "this subject has no session on this date" in html
    days_b = re.findall(r'data-d="([^"]*)"', html)[1].split(charts.SERIES_SEP)
    assert a[5]["day"] not in days_b


def test_the_chart_is_not_stretched():
    html = charts.line_chart([_series()], id="c", label="x")
    assert "preserveAspectRatio" not in html


def test_the_chart_carries_the_whole_interaction_contract():
    html = charts.line_chart([_series()], id="c", label="x")
    for hook in ("data-lc", "data-days", "data-daylabels", "lc-cross",
                 "lc-tip", "lc-scrub", "lc-svg"):
        assert hook in html, hook


def test_the_day_labels_are_formatted_by_the_server():
    """So the browser never parses a date and cannot shift one by a timezone."""
    html = charts.line_chart([_series()], id="c", label="x")
    labels = re.search(r'data-daylabels="([^"]*)"', html).group(1).split(charts.SERIES_SEP)
    days = re.search(r'data-days="([^"]*)"', html).group(1).split(charts.SERIES_SEP)
    assert len(labels) == len(days)
    assert labels[0] == days[0], "this project renders a day as ISO"


# ------------------------------------------------------------ units


def test_the_unit_governs_every_number_on_the_figure():
    points = [{"day": "2026-01-05", "value": 1.18},
              {"day": "2026-01-06", "value": 1.25}]
    s = [{"key": "p", "label": "P", "points": points}]
    percent = charts.line_chart(s, id="a", label="x")
    ratio = charts.line_chart(s, id="b", label="x", unit="ratio")
    assert "118.00%" in percent
    assert "1.18" in ratio and "118.00%" not in ratio


def test_a_unit_the_chart_cannot_spell_is_refused():
    """A silent fallback to percent would put "118.00%" under a heading that
    says the axis is an index -- a wrong number rather than a missing one."""
    with pytest.raises(ValueError):
        charts.line_chart([_series()], id="c", label="x", unit="furlongs")


def test_no_nan_or_none_reaches_a_rendered_value():
    html = charts.line_chart([_series()], id="c", label="x")
    for poison in ("nan", "NaN", "Infinity", "None", "undefined"):
        assert poison not in re.sub(r"<[^>]+>", " ", html)


# ------------------------------------------------------------ absences


def test_a_series_with_no_points_is_named_rather_than_dropped():
    html = charts.line_chart(
        [_series(), {"key": "b", "label": "Benchmark", "points": [],
                     "why": "no stored history over this window"}],
        id="c", label="x",
    )
    assert "Benchmark" in html
    assert "no stored history over this window" in html


def test_nothing_drawable_renders_nothing_rather_than_empty_axes():
    """Phase 12: an empty series must not render a misleading axis."""
    assert charts.line_chart([], id="c", label="x") == ""
    assert charts.line_chart(
        [{"key": "a", "label": "A", "points": []}], id="c", label="x"
    ) == ""


# ============================================================ no JS analytics


def _css(name: str) -> str:
    root = pathlib.Path(charts.__file__).parent / "static" / "css"
    return (root / name).read_text(encoding="utf-8")


def _js(name: str) -> str:
    root = pathlib.Path(charts.__file__).parent / "static" / "js"
    return (root / name).read_text(encoding="utf-8")


def _js_code(name: str) -> str:
    """The script with its comments removed.

    Written after the first version of the test below FAILED on the word
    `toFixed` appearing inside a comment explaining why a `toFixed` would be
    wrong. A rule about what the code DOES must not be decidable by what the
    comments SAY -- the same lesson `test_etf_contract.py` records for Python,
    and the reason it strips docstrings before grepping.
    """
    source = _js(name)
    source = re.sub(r"/\*.*?\*/", " ", source, flags=re.S)
    source = re.sub(r"(?m)//.*$", " ", source)
    return source


def test_no_chart_script_builds_a_date():
    """A browser parsing "2026-09-30" as a timestamp can shift it a day west of
    Greenwich. Days travel as preformatted strings and are only ever compared."""
    for name in ("chart.js", "scatter.js"):
        source = _js_code(name)
        for hazard in ("new Date", "Date.parse", "getTimezoneOffset"):
            assert hazard not in source, f"{name} uses {hazard}"


def test_no_chart_script_computes_a_financial_value():
    """The frontend locates an observation and displays what the server already
    formatted. A second implementation of a return is how a chart and the table
    beneath it come to disagree."""
    source = _js_code("chart.js")
    for hazard in ("Math.pow", "Math.log", "* 100", "/ 100", "toFixed"):
        assert hazard not in source, f"chart.js appears to compute: {hazard}"


def test_the_interaction_uses_pointer_events():
    """One code path for mouse, pen and touch, which is what makes tap-to-select
    work without a second set of handlers."""
    source = _js_code("chart.js")
    assert "pointermove" in source
    assert "pointerdown" in source
    assert "pointerleave" in source


def test_the_keyboard_path_exists_and_is_not_a_focus_trap_on_the_svg():
    """The accessible reading is the scrubber and the table, not a tab stop per
    observation on a graphic screen readers are told to ignore."""
    html = charts.line_chart([_series()], id="c", label="x")
    assert 'aria-hidden="true"' in html
    assert "lc-scrub" in html, "no keyboard path"
    assert "<table" in html, "no accessible reading"
    svg = html[html.index("<svg") : html.index("</svg>")]
    assert "tabindex" not in svg


# ============================================================ the screens


def _visible(markup: str) -> str:
    """The screen's text with its markup removed."""
    body = re.sub(r"<svg\b.*?</svg>", " ", markup, flags=re.S)
    return re.sub(r"<[^>]+>", " ", body)


def _strip(markup: str) -> str:
    return re.sub(r"<[^>]+>", " ", markup)


@pytest.fixture(scope="module")
def client():
    from tests.authenticated import signed_in

    with signed_in() as session:
        yield session


@pytest.fixture(scope="module")
def portfolio_id(client):
    """A model these charts can actually be read against.

    **Not `rows[0]`.** `/api/portfolios` orders by `updated_at`, so that is not
    a choice but whichever book anything touched most recently -- CLAUDE.md
    records forty-six failures traced to exactly that line repeated in six
    files. Here it also picked a synthetic comparison fixture whose stored
    series carries a bar every CALENDAR day, weekends included, which is the
    one shape that makes a session count and a calendar span coincide. Every
    session-semantics test below then skipped itself.

    The property under test is a MARKET CALENDAR: a book whose stored series
    has gaps where the exchange was shut. That is what makes "251 sessions" and
    "365 calendar days" different numbers, and therefore what makes every
    assertion below able to tell them apart.

    It is measured, not assumed, and not read off a name. This workspace holds
    three synthetic comparison fixtures carrying a bar every CALENDAR day --
    899 observations across a 899-day span, ratio 1.000 -- for which a
    365-session year is a TRUE count rather than a mislabelled span. The real
    models measure 388 over 626, ratio 0.620. A name prefix was the first
    attempt and was not good enough: `__cp_` is a convention only some of this
    suite's fixtures follow, and it still ended in `[0]` of an `updated_at`
    ordering, which is the anti-pattern CLAUDE.md traces forty-six failures to.

    A run with no such book SKIPS with a stated reason rather than proceeding
    against one that cannot answer the question.
    """
    rows = client.get("/api/portfolios").json()
    if not rows:
        pytest.skip("no portfolio to chart")
    for row in rows:
        book = str(row["id"])
        payload = client.get(f"/api/portfolios/{book}/analytics").json()
        if payload.get("status") != "ok":
            continue
        window = payload.get("window") or {}
        observations = int(window.get("observations", 0))
        if observations < 300:
            continue
        span = (
            date.fromisoformat(window["end"]) - date.fromisoformat(window["start"])
        ).days + 1
        # A market calendar, measured: a bar on most weekdays and none at
        # weekends lands near 0.69, a bar every day lands at 1.000.
        if observations / span > 0.8:
            continue
        return book
    pytest.skip(
        "no analysable book on a market calendar with enough history to chart"
    )


def _analytics(client, portfolio_id, window=""):
    url = f"/analytics?portfolio={portfolio_id}"
    if window:
        url += f"&window={window}"
    return client.get(url).text


def test_the_analytics_charts_are_inspectable(client, portfolio_id):
    html = _analytics(client, portfolio_id)
    if "data-lc" not in html:
        pytest.skip("this model has no drawable series")
    for hook in ("data-days", "data-daylabels", "lc-cross", "lc-tip",
                 "lc-ylab", "lc-xlab", "lc-scrub"):
        assert hook in html, hook


def test_the_analytics_screen_offers_the_timeframes_the_data_supports(
    client, portfolio_id
):
    html = _analytics(client, portfolio_id)
    assert "perf-frames" in html, "no timeframe control"
    assert 'aria-label="Timeframe"' in html


def test_changing_the_timeframe_changes_the_observations(client, portfolio_id):
    """PHASE 7. The chart must not merely relabel itself: the underlying
    observations have to change with the selection."""
    wide = _analytics(client, portfolio_id, "max")
    narrow = _analytics(client, portfolio_id, "3m")
    if "data-days" not in wide or "data-days" not in narrow:
        pytest.skip("this model has no drawable series")

    def spine(html):
        return re.search(r'data-days="([^"]*)"', html).group(1).split(charts.SERIES_SEP)

    wide_days, narrow_days = spine(wide), spine(narrow)

    # **Decided from the DATA, not guarded on the result.**
    #
    # The first version of this test asserted the narrowing only inside
    # `if len(narrow) < len(wide)`, so an implementation that ignored the
    # selection entirely satisfied it -- mutation testing caught exactly that
    # and the mutation was MISSED. Whether 3M can narrow this model is a fact
    # about its stored history, so it is computed here and then asserted
    # unconditionally.
    first = date.fromisoformat(wide_days[0])
    last = date.fromisoformat(wide_days[-1])
    if (last - first).days < 200:
        pytest.skip("this model holds less than 3M of history to narrow from")

    assert narrow_days[-1] == wide_days[-1], "both windows end at the last session"
    assert len(narrow_days) < len(wide_days), (
        "3M did not narrow a model with more than 3M of history"
    )
    assert date.fromisoformat(narrow_days[0]) > first, (
        "the window label changed but the observations did not"
    )
    # And the narrowed window really is about three months.
    span = (last - date.fromisoformat(narrow_days[0])).days
    assert span <= 130, f"3M covered {span} days"


def test_changing_the_timeframe_cannot_leave_a_stale_tooltip(client, portfolio_id):
    """PHASE 7, the other half. Every value the tooltip can show travels in the
    same attributes as the days, so a stale reading would need stale days."""
    narrow = _analytics(client, portfolio_id, "3m")
    if "data-days" not in narrow:
        pytest.skip("this model has no drawable series")
    spine = re.search(r'data-days="([^"]*)"', narrow).group(1).split(charts.SERIES_SEP)
    for line_days, line_text in zip(
        re.findall(r'data-d="([^"]*)"', narrow),
        re.findall(r'data-t="([^"]*)"', narrow),
    ):
        days = line_days.split(charts.SERIES_SEP)
        assert set(days) <= set(spine), "a line carries a day outside the window"
        assert len(days) == len(line_text.split(charts.SERIES_SEP))


def test_the_analytics_charts_state_their_window(client, portfolio_id):
    html = _analytics(client, portfolio_id)
    if "data-lc" not in html:
        pytest.skip("this model has no drawable series")
    assert "prov" in html, "no provenance caption"
    assert re.search(r"\d{1,2} \w{3} \d{4}", _strip(html)), "no human date anywhere"


def test_the_benchmark_chart_reads_every_subject_at_one_session(
    client, portfolio_id
):
    """PHASE 5. The tooltip names one date and reports the portfolio AND the
    benchmark at it, which is only honest if both lines carry that day."""
    html = client.get(
        f"/benchmarks?portfolio={portfolio_id}&benchmark=sp500"
    ).text
    if "data-lc" not in html:
        pytest.skip("not comparable")
    spine = re.search(r'data-days="([^"]*)"', html).group(1).split(charts.SERIES_SEP)
    lines = re.findall(r'data-d="([^"]*)"', html)
    assert len(lines) >= 2, "fewer than two subjects drawn"
    for days in lines:
        assert days.split(charts.SERIES_SEP) == spine, (
            "a subject is charted on a different calendar from the spine"
        )


def test_the_benchmark_chart_states_what_it_is_showing(client, portfolio_id):
    """Not an ambiguous 1.18. The growth overlay is a cumulative return and the
    figure says so."""
    html = client.get(
        f"/benchmarks?portfolio={portfolio_id}&benchmark=sp500"
    ).text
    if "data-lc" not in html:
        pytest.skip("not comparable")
    assert "Cumulative total return" in _strip(html)


def test_both_screens_work_with_scripting_off(client, portfolio_id):
    """The charts are server-drawn SVG and the tables carry every figure, so
    nothing analytical depends on the script arriving."""
    for url in (
        f"/analytics?portfolio={portfolio_id}",
        f"/benchmarks?portfolio={portfolio_id}&benchmark=sp500",
    ):
        html = client.get(url).text
        assert "<svg" in html or "not enough" in _strip(html).lower()


# ============================================================ the JS contract


def test_the_pads_are_published_rather_than_hardcoded():
    """THE THREE-FILE CONTRACT'S SHARPEST EDGE, closed structurally.

    `chart.js` used to hardcode the four plot pads, so `PAD_L` moving in Python
    and not in the script mapped a pointer to the wrong date -- silently, with
    the line still drawn correctly. RC16.1.2 moves `PAD_L` and `PAD_B` to make
    room for axis titles, which is exactly the change that would have done it.

    The figure publishes the pads now and the script reads them. Two
    assertions, because both halves have to hold: the server has to SEND them,
    and the script has to READ them rather than keeping its own copy.
    """
    html = charts.line_chart(
        [{"key": "p", "label": "P", "points": [
            {"day": "2026-01-02", "value": 0.01},
            {"day": "2026-01-05", "value": 0.02},
        ]}],
        id="c", label="x", y_title="Cumulative return (%)",
    )
    for side, value in (
        ("r", charts.PAD_R), ("t", charts.PAD_T), ("b", charts.PAD_B),
    ):
        assert f'data-pad-{side}="{value:.0f}"' in html, (
            f"the figure does not publish PAD_{side.upper()}; chart.js would "
            "fall back to a constant that can drift"
        )
    # The LEFT pad is no longer a constant -- `_pad_left` widens it to fit the
    # labels this chart draws -- so what is pinned is that the published value
    # is the one the drawing used, not a number written down twice.
    published = float(re.search(r'data-pad-l="([^"]*)"', html).group(1))
    assert published >= charts.PAD_L
    first_x = float(
        re.findall(r'class="lc-line[^"]*" points="([^"]*)"', html)[0]
        .split()[0].split(",")[0]
    )
    assert abs(first_x - published) < 0.01, (
        f"the first session is drawn at x={first_x} but the figure says the "
        f"plot starts at {published}; chart.js would place the crosshair at the "
        "second of those"
    )

    source = _js_code("chart.js")
    for side in "lrtb":
        assert f'getAttribute("data-pad-{side}")' in source, (
            f"chart.js does not read data-pad-{side} from the figure"
        )

    # **The fallbacks are the PRE-RELEASE values, and that is deliberate.**
    # A figure carrying no `data-pad-*` is markup rendered before this release,
    # and that markup was drawn with 62/14/14/34. Today's numbers would be
    # confidently wrong for the one case the fallback exists to serve. Pinned
    # here because it reads like a mistake and is not.
    fallbacks = dict(
        re.findall(r'getAttribute\("data-pad-([lrtb])"\), (\d+)\)', source)
    )
    assert fallbacks == {"l": "62", "r": "14", "t": "14", "b": "34"}, fallbacks


def test_the_crosshair_reads_the_x_positions_the_server_published():
    """And it must, because drawn position is not position in time.

    `chart_indexes` keeps each bucket's extremes, so two adjacent drawn points
    can be one session apart or twenty. The server already lays the axis out on
    each point's true session ordinal; `chart.js` assumed even spacing, so on a
    thinned chart the crosshair and its dots sat at a different x from the line
    they were meant to be on.

    Measured on a 1,440-session fixture before the fix: 1.875 user units out.
    """
    n = 1200
    days = tuple(date(2020, 1, 2) + timedelta(days=i) for i in range(n))
    values = [0.001 * i + (0.4 if 500 < i < 560 and i % 2 else 0.0) for i in range(n)]
    points = _points_at(days, values, chart_indexes([values], n, points=120))
    html = charts.line_chart(
        [{"key": "p", "label": "P", "points": points}],
        id="c", label="x", y_title="Cumulative return (%)",
    )

    pos = [
        float(v)
        for v in re.search(r'data-pos="([^"]*)"', html).group(1).split(
            charts.SERIES_SEP
        )
    ]
    spine = re.search(r'data-days="([^"]*)"', html).group(1).split(charts.SERIES_SEP)
    assert len(pos) == len(spine) == len(points)

    pad_l = float(re.search(r'data-pad-l="([^"]*)"', html).group(1))
    pad_r = float(re.search(r'data-pad-r="([^"]*)"', html).group(1))
    plot = charts.WIDTH - pad_l - pad_r

    coords = re.findall(r'class="lc-line[^"]*" points="([^"]*)"', html)[0].split()
    drawn = [float(pair.split(",")[0]) for pair in coords]

    # Two published precisions, so two rounding terms: the coordinates are
    # `:.2f` and the fractions `:.6f`.
    tol = 0.005 + 0.5e-6 * plot
    mine = [pad_l + f * plot for f in pos]
    assert max(abs(a - b) for a, b in zip(mine, drawn)) <= tol

    # And the rule it replaces really does disagree here, or this proves nothing.
    last = max(len(spine) - 1, 1)
    even = [pad_l + (i / last) * plot for i in range(len(spine))]
    assert max(abs(a - b) for a, b in zip(even, drawn)) > tol, (
        "the fixture is evenly spaced, so it cannot tell the two rules apart"
    )

    source = _js_code("chart.js")
    assert 'getAttribute("data-pos")' in source, (
        "chart.js does not read the published positions"
    )


def test_the_axis_title_never_sits_on_top_of_the_tick_labels():
    """WHAT REVIEW FOUND, measured rather than argued.

    The y labels are `text-anchor="end"` against the left pad, so they grow
    LEFTWARDS, and how far depends on the unit: a percent axis spells
    `-20.00%` and a money axis spells `100,000.00`. At the fixed pad this
    shipped with, the money labels began at x=0.0 -- straight through the
    rotated title's glyph band and off the edge of the drawing -- and even the
    percent labels began at x=23.4, inside it.

    Checked at `YLAB_DESIGN_SIZE`, which is the largest step at which a title
    is still drawn; `screens.css` hides `.lc-axis` below that, which the CSS
    test below pins.
    """
    band = charts.Y_TITLE_X + 4.0        # the title's own right-hand edge
    for unit, values in (
        ("percent", [-0.2, 0.0, 0.2, 0.56]),
        ("money", [9000.0, 100000.0, 135000.0]),
        ("ratio", [0.5, 1.0, 1.5]),
    ):
        html = charts.line_chart(
            [{"key": "a", "label": "P", "points": [
                {"day": f"2026-01-{i + 1:02d}", "value": v}
                for i, v in enumerate(values)]}],
            id="t", label="x", unit=unit,
            y_title="Drawdown from prior peak (%)",
        )
        pad = float(re.search(r'data-pad-l="([^"]*)"', html).group(1))
        labels = re.findall(r'class="lc-ylab"[^>]*>([^<]*)<', html)
        assert labels
        widest = max(len(text) for text in labels)
        starts = (pad - 8.0) - widest * charts.MONO_ADVANCE * charts.YLAB_DESIGN_SIZE
        assert starts > band, (
            f"{unit}: the widest y label is {widest} characters and begins at "
            f"x={starts:.1f}, inside the axis title's band (ends at {band:.1f})"
        )
        assert starts > 0.0, f"{unit}: the y labels run off the left edge"


def test_the_design_size_the_pad_is_built_for_matches_the_stylesheet():
    """TWO FILES, ONE NUMBER, NOTHING TYPE-CHECKS IT.

    `_pad_left` sizes the pad for a label at `YLAB_DESIGN_SIZE`. The labels are
    actually sized by `.lc-ylab` in `screens.css`, which Python cannot see. If
    the stylesheet's step for the band where titles are still drawn stops
    matching this constant, the pad is sized for the wrong width and the
    collision above comes back silently.
    """
    css = (
        pathlib.Path(charts.__file__).parent / "static" / "css" / "screens.css"
    ).read_text(encoding="utf-8")
    steps = [
        float(v) for v in re.findall(
            r"\.lc-ylab,\s*\n\s*\.lc-xlab \{ font-size: (\d+)px", css)
    ]
    assert steps, "the .lc-ylab steps are no longer where this test can read them"
    titled = [s for s in steps if s <= charts.YLAB_DESIGN_SIZE]
    assert charts.YLAB_DESIGN_SIZE in steps, (
        f"charts.YLAB_DESIGN_SIZE={charts.YLAB_DESIGN_SIZE} is not one of the "
        f"declared .lc-ylab sizes {steps}"
    )
    # And every step ABOVE the design size must be in a block that hides the
    # title, or the pad is undersized for it.
    bigger = [s for s in steps if s > charts.YLAB_DESIGN_SIZE]
    if bigger:
        assert ".lc-axis,\n  .sc-axis { display: none; }" in css, (
            f"the stylesheet raises .lc-ylab to {bigger} without hiding the "
            "axis title, so the labels grow into it"
        )
    assert titled, steps


def test_the_tooltip_box_is_capped_with_the_plot_it_labels():
    """THE REGRESSION THIS PASS'S OWN CAP INTRODUCED.

    `chart.js` places the tooltip in CSS pixels as `x * (plot.width / 1000)`,
    where `x` is a viewBox coordinate. Capping `.lc-svg` alone left `.lc-plot`
    full-width, so on any column wider than 1000px the tooltip was scaled by
    the wrong number and drifted away from the crosshair it labels.
    """
    css = (
        pathlib.Path(charts.__file__).parent / "static" / "css" / "screens.css"
    ).read_text(encoding="utf-8")
    cap = re.search(
        r"\.lc-svg,\s*\n\.sc-svg,\s*\n\.fr-svg,\s*\n\.br-svg \{\s*\n\s*"
        r"max-width: (\d+)px",
        css,
    )
    assert cap, "the plot cap is no longer where this test can read it"
    assert float(cap.group(1)) == charts.WIDTH, (
        "the SVG is capped at a width other than its own viewBox, so a declared "
        "font size no longer bounds the rendered one"
    )
    plot = re.search(r"\.lc-plot \{([^}]*)\}", css)
    assert plot, ".lc-plot is gone"
    assert f"max-width: {charts.WIDTH:.0f}px" in plot.group(1), (
        "`.lc-plot` is not capped with `.lc-svg`, so chart.js scales the "
        "tooltip by the wrong width and it detaches from the crosshair"
    )
    source = _js_code("chart.js")
    assert "plot.getBoundingClientRect()" in source, (
        "chart.js no longer reads the plot box; this test is pinning nothing"
    )


def test_a_formatted_value_cannot_be_split_into_two_points():
    """THE PRODUCTION DEFECT: a thousands separator in a comma-joined list.

    `data-t` carries values already spelled by the house formatter and
    `chart.js` splits it to pair them with days. `format.money` is
    `f"{n:,.2f}"`, so a balance of 12,345.67 contributed TWO tokens where its
    day contributed one -- every later value paired with the wrong date, and
    the tooltip read "12" for a session worth 12,345.67. The plotted line is a
    separate attribute and stayed correct, which is why this was reported as
    alternating hover values rather than as a broken chart.

    Values on both sides of 1,000, so a partial misalignment shows too.
    """
    days = ["2026-07-01", "2026-07-02", "2026-07-03", "2026-07-06"]
    values = [932.99, 10111.22, 12345.67, 1000000.01]
    html = charts.line_chart(
        [{"key": "a", "label": "Portfolio", "points": [
            {"day": d, "value": v} for d, v in zip(days, values)]}],
        id="g", label="Portfolio Growth", unit="money",
        measure="balance", y_title="Balance, from a 10,000.00 start",
    )
    sep = charts.SERIES_SEP
    own = re.search(r'data-d="([^"]*)"', html).group(1).split(sep)
    text = re.search(r'data-t="([^"]*)"', html).group(1).split(sep)
    assert len(own) == len(text) == len(days), (own, text)
    paired = dict(zip(own, text))          # the exact pairing chart.js performs
    for day, value in zip(days, values):
        assert paired[day] == f"{value:,.2f}", (day, paired[day], value)


def test_the_separator_is_one_no_formatter_can_emit():
    """And a formatter that could is refused at render, not tolerated.

    The comma version had no guard at all: it assumed no formatted value could
    contain its own delimiter, which was true of `pct` and `ratio` and false of
    `money` from the day that unit was added. A unit added later must fail
    loudly rather than start the same silent misalignment.
    """
    assert charts.SERIES_SEP != ","
    for unit, spell in charts.LINE_UNITS.items():
        for probe in (-1234567.891, -0.5, 0.0, 0.123456, 9999999.99):
            assert charts.SERIES_SEP not in spell(probe), (unit, probe)
    with pytest.raises(ValueError):
        charts._pack(["ok", f"bad{charts.SERIES_SEP}value"], "probe")


def test_the_script_splits_on_what_the_server_packs_with():
    """The two ends of one contract, in two files nothing type-checks."""
    source = _js_code("chart.js")
    found = re.findall(r'var SEP = "([^"]*)";', source)
    assert found == [charts.SERIES_SEP], (found, charts.SERIES_SEP)
    assert "value.split(SEP)" in source, (
        "chart.js no longer splits on the declared separator"
    )


def test_every_line_chart_names_its_own_y_axis():
    """A value axis that says nothing is how a wealth index reads as a return.

    `y_title` is required and keyword-only, so an omitted one is a `TypeError`
    rather than something this has to catch. What this catches is the weaker
    failure the signature cannot: a title passed as an EMPTY string, or a
    `measure` that contradicts it.

    Parsed, never grepped -- a comment mentioning `y_title` would satisfy a
    text search, which is the vacuous-guard trap this codebase keeps finding.
    Three things review found wrong with the first version are fixed here: it
    accepted `y_title=""`, it had no floor on the number of call sites (so a
    rename or an alias made it pass over nothing), and it did not recurse.
    """
    root = pathlib.Path(charts.__file__).parent
    seen, bad = [], []
    for path in sorted(root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            name = node.func.attr if isinstance(node.func, ast.Attribute) else (
                node.func.id if isinstance(node.func, ast.Name) else ""
            )
            if name != "line_chart":
                continue
            where = f"{path.name}:{node.lineno}"
            seen.append(where)
            given = {k.arg: k.value for k in node.keywords if k.arg}
            if "y_title" not in given and not any(
                k.arg is None for k in node.keywords
            ):
                bad.append(f"{where} (no y_title)")
                continue
            value = given.get("y_title")
            if isinstance(value, ast.Constant) and not str(value.value).strip():
                bad.append(f"{where} (y_title is empty)")
    assert not bad, "these line charts draw an unnamed value axis: " + ", ".join(bad)
    assert len(seen) >= 7, (
        f"only {len(seen)} line_chart call sites were found ({seen}); this "
        "test is no longer looking at the ones that exist"
    )


# ==================================================== what review found


def test_x_position_follows_the_real_session_not_the_sample_position():
    """THE REGRESSION THE EXTREMA SAMPLER INTRODUCED.

    A chart places x from a point's position. While the sample was a plain
    stride that was safe, because every gap between drawn points was the same
    width in sessions. Keeping each bucket's extremes broke it: two adjacent
    drawn points can be one session apart or twenty, and drawing both gaps the
    same width bunches a volatile stretch, stretches a calm one, and moves every
    date tick off the session it belongs to.

    Each point now carries `i`, its ordinal in the FULL calendar, and x is laid
    out on that. Asserted as an exact affine map, because "roughly right" is how
    this came back.
    """
    n = 1200
    days = tuple(date(2020, 1, 2) + timedelta(days=i) for i in range(n))
    # Volatile in the middle so the extrema sampler picks unevenly.
    values = [0.001 * i + (0.4 if 500 < i < 560 and i % 2 else 0.0) for i in range(n)]
    drawn = chart_indexes([values], n, points=120)
    points = _points_at(days, values, drawn)

    gaps = [b["i"] - a["i"] for a, b in zip(points, points[1:])]
    assert min(gaps) != max(gaps), "the fixture must actually be unevenly sampled"

    html = charts.line_chart(
        [{"key": "p", "label": "P", "points": points}], id="c", label="x"
    )
    coords = re.findall(r'class="lc-line[^"]*" points="([^"]*)"', html)[0].split()
    xs = [float(pair.split(",")[0]) for pair in coords]

    lo, hi = points[0]["i"], points[-1]["i"]
    # **The pad is read off the figure, not taken from `charts.PAD_L`.** That
    # constant is the FLOOR now: `_pad_left` widens it to fit the labels this
    # chart actually draws, so a percent axis reaching 120% reserves 88 units
    # where the floor is 86. Pinning the constant made this test fail by
    # exactly that difference while the drawing was correct.
    pad_l = float(re.search(r'data-pad-l="([^"]*)"', html).group(1))
    plot = charts.WIDTH - pad_l - charts.PAD_R
    expected = [pad_l + (p["i"] - lo) / (hi - lo) * plot for p in points]
    assert max(abs(a - b) for a, b in zip(xs, expected)) < 0.02

    # And the sample-position rule it replaced genuinely differs, which is what
    # makes this a regression test rather than a restatement.
    last = len(points) - 1
    by_sample = [charts.PAD_L + i / last * plot for i in range(len(points))]
    assert max(abs(a - b) for a, b in zip(by_sample, expected)) > 1.0


def test_a_line_that_does_not_cover_the_calendar_is_refused():
    """Silently skipping it dropped that line's extremes with nothing said, and
    a line LONGER than the calendar was then sampled at indexes chosen for other
    lines -- so its values were attributed to the wrong days while still looking
    plausible."""
    n = 50
    days = tuple(date(2026, 1, 5) + timedelta(days=i) for i in range(n))
    with pytest.raises(ValueError):
        chart_indexes([[0.0] * (n - 1)], n)
    with pytest.raises(ValueError):
        _points_at(days, [0.0] * (n - 1), [0, 1])


def test_an_absent_curve_is_an_absence_rather_than_a_crash(payload_for):
    """`drawdown_metrics` returns an EMPTY curve on its non-finite-wealth branch,
    a state it models deliberately. Sampling it raised an IndexError out of a
    render -- a bare 500 where the engine already had a sentence."""
    from ramos.pipeline.analytics import _drawn_line

    days = tuple(date(2026, 1, 5) + timedelta(days=i) for i in range(10))
    assert _drawn_line(days, (), [0, 1]) == []
    assert len(_drawn_line(days, [0.1] * 10, [0, 9])) == 2


def test_the_timeframe_links_stay_in_the_model_workspace():
    """A link to the legacy path walks the reader out of the model shell on the
    first click -- and on Benchmarks it dropped the model entirely, so the
    legacy screen fell back to whichever portfolio came first and showed a
    DIFFERENT book's figures under the tab just clicked."""
    from ramos.api import analytics as a_screen
    from ramos.api import comparison as c_screen
    from ramos.api import workspace

    offers = timeframes.offers(
        anchor=date(2026, 9, 30), earliest=date(2020, 1, 2)
    )
    ws = workspace.Workspace(model_id="M1", name="Model 1", section="analytics")
    token = workspace.enter(ws)
    try:
        analytics_html = a_screen._frames("M1", None, offers, "1y")
        benchmarks_html = c_screen._frames("M1", "sp500", offers, "1y")
    finally:
        workspace.leave(token)

    for html in (analytics_html, benchmarks_html):
        hrefs = re.findall(r'href="([^"]*)"', html)
        assert hrefs, "no timeframe links at all"
        for href in hrefs:
            assert href.startswith("/models/M1/"), href

    # Benchmarks must keep the benchmark selection across a timeframe change.
    assert "benchmark=sp500" in benchmarks_html


def test_outside_a_workspace_the_links_carry_the_portfolio():
    from ramos.api import analytics as a_screen
    from ramos.api import comparison as c_screen

    offers = timeframes.offers(
        anchor=date(2026, 9, 30), earliest=date(2020, 1, 2)
    )
    assert "portfolio=P1" in a_screen._frames("P1", None, offers, "1y")
    assert "portfolio=P1" in c_screen._frames("P1", "sp500", offers, "1y")


def test_the_current_tab_is_the_window_that_was_measured():
    """A second pass that fails, or a frame the history cannot fill, falls back
    to the whole history. Marking the requested tab current over those figures
    is the mislabel-on-fallback defect this codebase has already fixed once in
    `pipeline.performance`."""
    from ramos.api import analytics as a_screen

    offers = timeframes.offers(
        anchor=date(2026, 9, 30), earliest=date(2020, 1, 2)
    )
    # What `_render` passes when `_narrow` returned no frame.
    fell_back = a_screen._frames("P1", None, offers, timeframes.DEFAULT)
    current = re.findall(r'>([^<]+)</a>', fell_back)
    marked = re.findall(r'aria-current="true"[^>]*>([^<]+)<', fell_back)
    assert marked == ["MAX"], marked
    assert "1Y" in current, "the other frames are still offered"


def test_an_unavailable_timeframe_is_offered_disabled_with_its_reason():
    from ramos.api import analytics as a_screen

    # Eighteen months of history cannot support 5Y.
    offers = timeframes.offers(
        anchor=date(2026, 9, 30), earliest=date(2025, 3, 18)
    )
    html = a_screen._frames("P1", None, offers, "max")
    assert 'aria-disabled="true"' in html
    assert "Shared history begins" in html
    disabled = re.findall(r'aria-disabled="true"[^>]*>([^<]+)<', html)
    assert "5Y" in disabled, disabled


def test_the_gridlines_have_a_colour():
    """They were `stroke: var(--hair)`, and `--hair` is a WIDTH token -- so the
    declaration was invalid and every gridline on every line chart rendered with
    no stroke at all."""
    css = _css("screens.css")
    block = css[css.index(".lc-grid {") :][:220]
    assert "var(--hair)" not in block
    assert "stroke: var(--rule)" in block


def test_the_chart_surfaces_do_not_rely_on_an_unset_token():
    """`--focus` outranked the base focus ring on specificity, so an invalid
    value left the timeframe control with NO visible focus indicator, and
    `--shadow-2` silently dropped the reason popup's shadow.

    Scoped to the rules THIS pass owns -- the line chart and the timeframe
    control. A first version scanned every stylesheet and flagged fourteen more
    tokens, all pre-existing and none of them on these surfaces; a guard that
    fails for reasons outside its own subject gets an exclusion list bolted on
    until it guards nothing. The wider finding is recorded rather than
    enforced here.
    """
    css = _css("screens.css")
    root = pathlib.Path(charts.__file__).parent / "static" / "css"
    declared = set()
    for sheet in root.glob("*.css"):
        declared.update(
            re.findall(r"^\s*(--[\w-]+)\s*:", sheet.read_text(encoding="utf-8"), re.M)
        )

    offenders = []
    for selector, block in re.findall(r"(\.(?:lc-|perf-frames|seg-off)[^{}]*)\{([^}]*)\}", css):
        for token in re.findall(r"var\((--[\w-]+)\s*\)", block):
            if token not in declared:
                offenders.append(f"{selector.strip()} uses {token}")
    assert not offenders, offenders

def test_the_scrubber_announces_what_it_moved_to():
    """`paint` writes the live region only when asked, and the scrubber -- the
    one caller its comment said would ask -- did not pass the flag. A keyboard
    reader moved the slider and heard nothing; the tooltip updated, which is why
    it looked as though it worked."""
    source = _js_code("chart.js")
    handler = source[source.index('scrub.addEventListener("input"') :][:400]
    # The CONTRACT, not the expression: `paint`'s second argument is what
    # writes the live region, and this handler is the caller that must pass it.
    # Pinned to the literal one-liner at first, which broke the moment the
    # handler grew a second statement while still being correct.
    call = re.search(r"paint\(([^;]*)\)", handler)
    assert call is not None, "the scrubber no longer paints"
    assert call.group(1).rstrip().endswith("true"), (
        "the scrubber paints without asking for an announcement"
    )
    assert "aria-valuetext" in source, "the slider announces its raw index"


def test_a_chart_names_the_measure_it_draws():
    """The caption was hardcoded to "cumulative return", which announced the
    drawdown chart as a cumulative return to anyone who could not see it."""
    points = _line(n=30)
    drawdown = charts.line_chart(
        [{"key": "p", "label": "Portfolio", "points": points}],
        id="c",
        label="Below the previous peak",
        measure="drawdown from the prior peak",
    )
    assert "as drawdown from the prior peak" in drawdown
    assert "as cumulative return" not in drawdown
    default = charts.line_chart(
        [{"key": "p", "label": "Portfolio", "points": points}], id="c", label="Growth"
    )
    assert "as cumulative return" in default


@pytest.fixture
def payload_for():
    """Placeholder so the absence test reads like its neighbours."""
    return None


# ================================================ what a "session" counts


def test_a_session_count_is_observations_and_not_a_calendar_span():
    """THE INVARIANT, at the layer that decides it.

    `observations` is `len(days)` where `days` is the INTERSECTION of the
    sessions each series actually holds -- there is no calendar arithmetic
    anywhere on the path. This proves it with a weekday-only calendar carrying
    a holiday gap, where the two quantities differ by a wide margin and a
    substitution could not hide.
    """
    from ramos.marketdata.calendar import align_series
    from ramos.marketdata.types import AdjustmentBasis, ReturnSeries

    # One calendar year of weekdays, less one week of holiday.
    days = []
    cursor = date(2025, 1, 1)
    while cursor < date(2026, 1, 1):
        if cursor.weekday() < 5 and not (
            date(2025, 7, 7) <= cursor <= date(2025, 7, 11)
        ):
            days.append(cursor)
        cursor += timedelta(days=1)

    basis = AdjustmentBasis.TOTAL_RETURN
    series = [
        ReturnSeries(
            ticker=t,
            days=tuple(days),
            returns=tuple(0.001 for _ in days),
            basis=basis,
            source_basis=basis,
            dividends_applied=False,
        )
        for t in ("AAA", "BBB")
    ]
    aligned = align_series(series)

    span_days = (aligned.end - aligned.start).days + 1
    assert aligned.observations == len(days)
    assert aligned.observations == len(aligned.days)
    # A year of weekdays less a holiday week: about 255, against 365 calendar
    # days. Asserted as a relationship rather than a constant, because holidays
    # and endpoints move.
    assert aligned.observations < span_days * 0.8, (
        f"{aligned.observations} sessions over {span_days} calendar days looks "
        "like a calendar count"
    )
    assert 240 <= aligned.observations <= 270, aligned.observations


def test_the_rendered_caption_quotes_the_session_count():
    """And the wording says sessions, over the count the engine measured."""
    basis = provenance.TimeBasis.window(
        start="2025-09-30",
        end="2026-09-30",
        observations=251,
        requested_key="1y",
        requested_label="1Y",
        requested_start="2025-09-30",
    )
    caption = d.provenance(basis)
    assert "251 sessions" in caption
    # And the span of that window -- 366 days inclusive -- appears nowhere, in
    # either of the two spellings a substitution would produce. (The earlier
    # version of this line checked for "365", which is neither, and so was
    # satisfied by every implementation including a broken one.)
    assert "366 sessions" not in caption and "365 sessions" not in caption


def test_a_window_phrase_never_derives_its_count_from_its_dates():
    """Two windows with the same dates and different observation counts must
    render differently -- which they cannot if the count is computed from the
    dates."""
    from ramos.deliverables import format as fmt

    dense = fmt.window_phrase(
        label="1Y", start="2025-09-30", end="2026-09-30", observations=365
    )
    sparse = fmt.window_phrase(
        label="1Y", start="2025-09-30", end="2026-09-30", observations=251
    )
    assert dense != sparse
    assert "365 sessions" in dense
    assert "251 sessions" in sparse


def test_every_timeframe_reports_the_sessions_the_engine_measured(
    client, portfolio_id
):
    """End to end, on a book that runs on a real market calendar.

    **The first version of this test could not catch the defect it names**, and
    that is worth recording because it read as thorough. It compared window W's
    caption against `/api/portfolios/{id}/analytics` called with NO window --
    the full-history payload -- so a 1Y caption reading "365 sessions" off a
    calendar substitution was checked as `365 <= 899` and passed. Its other
    assertion, `said <= calendar_days`, is satisfied by EXACTLY that mutation,
    with equality. Three reviewers found it independently.

    Two checks now, per window, and the first is the decisive one:

    1. The count is far below the window's own calendar span. On a market
       calendar a session count lands near 0.69 of the days it spans, so a
       substitution is off by half again and cannot hide inside a margin. This
       is what the fixture's calendar requirement buys.
    2. The engine, re-asked for the same window, measures the same number --
       give or take exactly one, for a reason worth stating rather than
       tolerating. A return needs the bar BEFORE it. The screen slices an
       already-built return series, so the return dated on the window's first
       day exists, computed from the session before the window. Re-requesting
       with that day as `start` puts that earlier bar out of range, so the
       engine returns one fewer. The two are genuinely different quantities and
       the difference is always one -- not a tolerance, a known offset.

    One test rather than seven parametrized cases, deliberately: seven
    independently skippable cases can all skip while the module reports green.
    This one counts what it checked and fails if that is nothing.
    """
    checked = 0
    for window in ("3m", "6m", "ytd", "1y", "3y", "5y", "max"):
        screen = client.get(
            f"/analytics?portfolio={portfolio_id}&window={window}"
        ).text
        caption = re.search(r'<span class="prov">([^<]*)</span>', screen)
        if caption is None:
            continue
        phrase = caption.group(1)
        span = re.search(
            r"(\d{1,2} \w{3} \d{4}) to (\d{1,2} \w{3} \d{4})", phrase
        )
        count = re.search(r"(\d[\d,]*)\s+sessions", phrase)
        assert span is not None and count is not None, phrase
        sessions = int(count.group(1).replace(",", ""))
        first = datetime.strptime(span.group(1), "%d %b %Y").date()
        last = datetime.strptime(span.group(2), "%d %b %Y").date()
        calendar_days = (last - first).days + 1

        assert sessions < calendar_days * 0.8, (
            f"{window}: {sessions} sessions across {calendar_days} calendar "
            f"days on a market calendar is a calendar count wearing the word "
            f"sessions"
        )

        measured = client.get(
            f"/api/portfolios/{portfolio_id}/analytics"
            f"?start={first.isoformat()}&end={last.isoformat()}"
        ).json()
        assert measured.get("status") == "ok", window
        engine = measured["window"]["observations"]
        assert sessions - engine in (0, 1), (
            f"{window}: the caption says {sessions} sessions over "
            f"{first}..{last}; the engine measures {engine} there, which is "
            f"neither the same count nor the one-return offset"
        )
        checked += 1

    assert checked >= 3, f"only {checked} timeframes were actually checked"


def test_an_equity_window_holds_fewer_sessions_than_calendar_days(
    client, portfolio_id
):
    """A market is shut at weekends, so an equity book's 1Y window holds about
    252 sessions inside 365 calendar days.

    Skipped rather than asserted for a book whose stored series genuinely has a
    bar every calendar day -- the synthetic comparison fixtures do, and for
    them a 365-session year is a TRUE count rather than a mislabelled span.
    That distinction is the whole point of this test, so it is decided from the
    data rather than assumed.
    """
    import re as _re

    screen = client.get(f"/analytics?portfolio={portfolio_id}&window=1y").text
    days = _re.search(r'data-days="([^"]*)"', screen)
    if days is None:
        pytest.skip("this model draws nothing")
    drawn = [date.fromisoformat(x) for x in days.group(1).split(charts.SERIES_SEP)]
    if any(x.weekday() >= 5 for x in drawn):
        pytest.skip("this book's stored series carries weekend bars")

    said = _re.search(r"(\d[\d,]*)\s+sessions", _visible(screen))
    assert said is not None
    sessions = int(said.group(1).replace(",", ""))
    calendar_days = (drawn[-1] - drawn[0]).days + 1
    assert sessions < calendar_days * 0.8, (
        f"{sessions} sessions over {calendar_days} calendar days on a "
        "weekday-only series looks like a calendar count"
    )


# ================================ every screen that draws a line reads one back


def test_every_screen_that_draws_a_line_chart_ships_the_reader():
    """**The defect this codebase has now shipped three times.**

    `design.page` merges nothing in: a screen names every script it needs.
    `charts.line_chart` emits the `data-lc` contract -- the pointer crosshair,
    the tooltip, the keyboard scrubber and its live readout, the legend
    emphasis -- and every one of those is inert without `js/chart.js`. The
    figure itself is server-drawn SVG carrying both axes, a legend and the full
    data table, so a screen that forgets the script renders a chart that looks
    completely correct and answers nothing. Stats shipped that way; Benchmarks
    shipped that way a release later; Analytics shipped that way a release after
    THAT, and was reported from production as "the charts are not interactive".

    Each was fixed by hand and none of the fixes could see the next one. This is
    the rule rather than three instances of it: a module that both BUILDS a page
    and DRAWS a line must name the reader.

    A module that draws a line and builds no page -- `strategies_ui`,
    `history_ui` -- is a fragment, and its script is its renderer's to declare.
    That is why the predicate is the conjunction and not just the chart call.

    **It reads the CALLS, not the file.** The first version swept the source
    text for the two substrings, and it passed on a module whose `scripts=`
    had been deleted -- because the comment left behind explaining why the
    script matters contains its name. A guard satisfied by prose about the
    defect is the vacuous kind this codebase keeps finding in its own tests, so
    this walks the syntax tree: a `line_chart` call is a call, and a declared
    script is a string inside a `scripts=` keyword on a `page` call.
    """
    api = pathlib.Path(d.__file__).parent
    offenders = []
    for module in sorted(api.glob("*.py")):
        tree = ast.parse(module.read_text(encoding="utf-8"))
        draws = False
        declared: set[str] = set()
        builds = False
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            # Attribute OR bare name: `charts.line_chart(...)` is how every
            # caller writes it today, and `from ramos.api.charts import
            # line_chart` would otherwise be invisible to this guard -- which
            # is the shape of blind spot that let the defect through in the
            # first place.
            name = getattr(node.func, "attr", None) or getattr(
                node.func, "id", None
            )
            if name == "line_chart":
                draws = True
            if name != "page":
                continue
            builds = True
            for keyword in node.keywords:
                if keyword.arg != "scripts":
                    continue
                for item in ast.walk(keyword.value):
                    if isinstance(item, ast.Constant) and isinstance(
                        item.value, str
                    ):
                        declared.add(item.value)
        if draws and builds and "js/chart.js" not in declared:
            offenders.append(module.name)
    assert not offenders, (
        f"{offenders} draw a line chart and build a page without declaring "
        "js/chart.js, so the crosshair, the tooltip and the keyboard scrubber "
        "are all inert on them"
    )
