"""The interactive multi-series line chart, server-rendered.

**One new primitive, beside the four that exist rather than instead of them.**
`api/app.py`, `api/analytics.py`, `api/comparison.py` and `api/scenarios.py` each
hand-roll a small `viewBox="0 0 100 40"` polyline, and `design.py` records the
decision not to consolidate them: they render shipped screens, the markup is
identical only by eye, and a refactor that moved one of them by a pixel would be a
visual regression on a screen nobody asked to change. That reasoning still holds,
so none of them is touched here.

What this module adds is the thing none of them can be talked into being: a large
chart with **real axes**, several series on one scale, a crosshair, and a readout
of every visible series at one date. The differences are structural rather than
cosmetic --

- Those four use `preserveAspectRatio="none"`, which stretches the drawing to the
  container. That is fine for a bare polyline and impossible here: it would
  distort every axis label. This one keeps its aspect ratio and lets the height
  follow the width.
- Those four label only the two endpoints. This one computes tick values, so the
  y axis reads `-10% 0% 10%` and the x axis reads calendar dates at month,
  quarter or year boundaries depending on how long the window is.
- Those four are `role="img"` with a one-sentence `aria-label`, which is right for
  a chart whose whole content fits in a sentence. Five series over 1,200 sessions
  does not, so this one is `aria-hidden` and the accessible reading is a real
  table -- the pattern `api/stats.py`'s chord diagram and `api/cockpit.py`'s
  scatter already established.

**Nothing here computes a return.** `series` arrives as dated points somebody else
measured, and this module scales them to pixels. It has no access to a price, a
weight or a risk-free curve, which is what makes it safe to call from two screens
that must not disagree about a number.

**The data crosses to JavaScript in attributes, not in a script block.** The
Content-Security-Policy is `script-src 'self'` plus one hash for the theme
bootstrap, so an inline `<script type="application/json">` would be refused. Each
polyline therefore carries its own `data-d` (comma-joined ISO days) and `data-v`
(comma-joined values), which is also how every other JS-coupled value in this
application travels.

**And it works with scripting off.** The lines, both axes, the legend with its end
labels, and the full data table are all in the server's response. What JavaScript
adds is the crosshair following a pointer and the scrubber's live readout; what it
cannot do is make the chart appear.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import date
from typing import Any

from ramos.api import design as d
from ramos.api.design import esc

#: The drawing surface, in user units. The aspect ratio is fixed and the rendered
#: height follows the width, so the chart is responsive without
#: `preserveAspectRatio="none"` -- which would stretch every tick label.
WIDTH = 1000.0
HEIGHT = 380.0

#: Room for the axis labels. Left for the y values, bottom for the dates.
PAD_L = 62.0
PAD_R = 14.0
PAD_T = 14.0
PAD_B = 34.0

#: How many series get a distinct treatment. Beyond this a reader cannot follow
#: any single line, so the caller is expected to cap before it gets here; a fifth
#: series would silently reuse the fourth's colour and dash, which is why
#: `slot()` clamps rather than wrapping.
MAX_SERIES = 5

#: Roughly how many horizontal gridlines to aim for. Not a promise: the tick step
#: is chosen from a fixed ladder so the labels are readable numbers, and that can
#: land on four or six.
Y_TICKS = 5


def slot(index: int) -> str:
    """Which line treatment a series gets. Stable by position, clamped."""
    return f"q{min(index + 1, MAX_SERIES)}"


# ------------------------------------------------------------------ axis ticks

#: The ladder a y-axis step is chosen from, as fractions. Every entry is a number
#: a reader recognises at a glance -- 1%, 2%, 5% -- because the point of a tick is
#: to be read, not to divide the range evenly. `2.5%` earns its place on short
#: windows where 2% is too dense and 5% collapses to two lines.
_STEPS = (
    0.0005, 0.001, 0.002, 0.0025, 0.005, 0.01, 0.02, 0.025, 0.05,
    0.10, 0.20, 0.25, 0.50, 1.0, 2.0, 5.0,
)


def _nice_ticks(low: float, high: float, *, target: int = Y_TICKS) -> list[float]:
    """Tick values spanning `[low, high]`, on readable numbers, always including 0.

    Zero is forced in because the values are cumulative returns and the line
    crossing back through its start is the single most important thing on the
    chart. A range that does not straddle zero still gets it as an endpoint,
    which is why the span is widened to include it before the step is chosen.
    """
    low = min(low, 0.0)
    high = max(high, 0.0)
    if high - low < 1e-12:
        return [0.0]
    span = high - low
    step = _STEPS[-1]
    for candidate in _STEPS:
        if span / candidate <= target:
            step = candidate
            break
    # **The axis must span the data, and this was a real defect.** The first
    # version walked up while `value <= high + step/2`, which stops one step
    # short whenever the maximum is not near a step boundary: data reaching
    # +44% got an axis topping out at +40%, and the line was drawn above the
    # highest gridline and outside the plot area. Now both ends are snapped
    # outward to a multiple of the step before the walk, so the range always
    # contains the data by construction rather than by tolerance.
    first = math.floor(low / step) * step
    last = math.ceil(high / step) * step
    out: list[float] = []
    value = first
    steps = int(round((last - first) / step)) + 1
    for _ in range(steps):
        rounded = round(value, 10)
        # `+ 0.0` normalises negative zero. Without it the tick nearest the
        # baseline arrives as `-0.0` and the axis reads "-0.0%", which looks like
        # a rounding artefact of a real number rather than the origin.
        out.append(rounded + 0.0 if rounded else 0.0)
        value += step
    if 0.0 not in out:
        out.append(0.0)
    return sorted(out)


def _date_ticks(days: Sequence[str]) -> list[tuple[int, str]]:
    """`(index, label)` for the x axis, at boundaries the window actually has.

    The grain follows the length, because the alternative is a choice that is
    wrong at both ends: month names every few days on a six-week window, or one
    label per year on nineteen years of history.

    Boundaries are *detected* in the day list rather than generated from a
    calendar, so a tick only ever sits on a session the data contains. A generated
    tick would fall on a weekend about a third of the time and have no x position.
    """
    if not days:
        return []
    parsed = [date.fromisoformat(x) for x in days]
    n = len(parsed) - 1
    if n <= 0:
        return [(0, parsed[0].strftime("%d %b"))]

    def boundaries(of: str) -> list[int]:
        out: list[int] = []
        for i in range(1, len(parsed)):
            prev, cur = parsed[i - 1], parsed[i]
            if of == "month" and (cur.month, cur.year) != (prev.month, prev.year):
                out.append(i)
            elif of == "quarter" and (
                (cur.month - 1) // 3,
                cur.year,
            ) != ((prev.month - 1) // 3, prev.year):
                out.append(i)
            elif of == "year" and cur.year != prev.year:
                out.append(i)
        return out

    span_days = (parsed[-1] - parsed[0]).days
    if span_days <= 75:
        # Weekly-ish. Every Monday, or the first session of each week.
        marks = [
            i
            for i in range(1, len(parsed))
            if parsed[i].isocalendar()[1] != parsed[i - 1].isocalendar()[1]
        ]
        fmt = "%d %b"
    elif span_days <= 400:
        marks, fmt = boundaries("month"), "%b"
    elif span_days <= 1500:
        marks, fmt = boundaries("quarter"), "%b %y"
    else:
        marks, fmt = boundaries("year"), "%Y"

    ticks = [(0, parsed[0].strftime(fmt))] + [
        (i, parsed[i].strftime(fmt)) for i in marks
    ]
    # Drop a boundary tick that would overprint the opening one.
    ticks = [t for i, t in enumerate(ticks) if i == 0 or t[0] > n * 0.06]
    # Thinned to at most eight labels, keeping an even stride, because past that
    # they collide at narrow widths whatever the grain. Applied to the finished
    # list rather than to `marks`, which was the first version and let the
    # prepended opening tick push the count to nine.
    if len(ticks) > 8:
        stride = math.ceil(len(ticks) / 8)
        kept = ticks[::stride]
        # The last label is worth more than an even stride: it is the window's end
        # and a reader looks for it. Swapped in rather than appended, so the cap
        # holds.
        if kept[-1] != ticks[-1]:
            kept[-1] = ticks[-1]
        ticks = kept
    return ticks


# ----------------------------------------------------------------- the drawing


def _usable(series: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [s for s in series if s.get("points")]


def line_chart(
    series: Sequence[Mapping[str, Any]],
    *,
    id: str,
    label: str,
    note: str = "",
    caption: str = "",
) -> str:
    """A large multi-series chart of cumulative return, with axes and a readout.

    `series` items need `key`, `label` and `points` (`[{"day", "value"}]`); they
    may carry `kind`, `is_reference`, `available`, `why` and `proxy_note`. A series
    with no points is not drawn and is not silently dropped either -- it is named
    under the legend with its reason, because a line missing from a chart is
    indistinguishable from one that was never asked for.

    Every series shares one vertical scale. Separate scales would make two
    subjects look alike while their returns differed by a factor of three, which
    is the opposite of what a comparison chart is for -- the same reasoning
    `api/comparison._overlay` records.
    """
    drawn = _usable(series)
    if not drawn:
        return ""

    values = [p["value"] for s in drawn for p in s["points"]]
    lo, hi = min(values), max(values)
    ticks = _nice_ticks(lo, hi)
    axis_lo, axis_hi = min(ticks), max(ticks)
    span = (axis_hi - axis_lo) or 1.0

    plot_w = WIDTH - PAD_L - PAD_R
    plot_h = HEIGHT - PAD_T - PAD_B

    def y_of(value: float) -> float:
        return PAD_T + (axis_hi - value) / span * plot_h

    # The x scale is shared, and it is the **sorted union** of every drawn
    # subject's days rather than the longest subject's own. A subject with fewer
    # sessions -- a benchmark whose stored history has gaps -- is drawn against
    # the same axis rather than stretched to fill it.
    #
    # The union, because "longest" is not the same as "a superset of the others".
    # Two subjects of equal length differing on a single session -- a holiday one
    # exchange keeps, a coverage gap -- had that session plotted at its own local
    # position in its own array instead of at the shared position for that date.
    # That is a point in the wrong place, not a point missing, and it is
    # indistinguishable from a real one. It cannot happen on the performance
    # chart, where every row is built from one `aligned.days`; it can on a
    # scenario comparison, where each subject is replayed independently and
    # deliberately is *not* intersected onto one calendar.
    #
    # Every day any subject holds therefore has an index, so `x_of` takes no
    # fallback -- the class of defect is gone rather than narrowed, and there is
    # no longer a branch a wrong position could come out of. ISO dates sort
    # lexicographically, which is why this is a plain `sorted`.
    spine_days = sorted({p["day"] for s in drawn for p in s["points"]})
    index_of = {day: i for i, day in enumerate(spine_days)}
    n = max(len(spine_days) - 1, 1)

    def x_of(day: str) -> float:
        return PAD_L + index_of[day] / n * plot_w

    # --- gridlines and y labels
    grid = "".join(
        f'<line class="lc-grid" x1="{PAD_L:.1f}" x2="{WIDTH - PAD_R:.1f}" '
        f'y1="{y_of(t):.2f}" y2="{y_of(t):.2f}"'
        + (' data-zero="1"' if abs(t) < 1e-12 else "")
        + "/>"
        for t in ticks
    )
    y_labels = "".join(
        f'<text class="lc-ylab" x="{PAD_L - 8:.1f}" y="{y_of(t) + 3.5:.2f}" '
        f'text-anchor="end">{esc(d.pct(t))}</text>'
        for t in ticks
    )

    # --- x labels
    x_labels = "".join(
        f'<text class="lc-xlab" x="{PAD_L + i / n * plot_w:.2f}" '
        f'y="{HEIGHT - PAD_B + 18:.1f}" text-anchor="{_anchor(i, n)}">{esc(text)}</text>'
        for i, text in _date_ticks(spine_days)
    )

    # --- the lines
    lines = []
    for index, s in enumerate(drawn):
        points = s["points"]
        coords = " ".join(
            f"{x_of(p['day']):.2f},{y_of(p['value']):.2f}"
            for p in points
        )
        # `data-t` carries the **formatted** value, and nothing carries the raw
        # one. Two decisions rather than one.
        #
        # Formatted, because **no JavaScript in this application formats a
        # number.** A second formatter is how a figure on a chart and the same
        # figure in the table below it come to disagree in the last digit, which
        # is the rule `ramos/deliverables/format.py` exists to enforce --
        # `api/design.py` delegates to it and so, transitively, does this.
        #
        # And no raw value, because nothing needs one. `chart.js` reads each dot's
        # y position off this polyline's own `points`, which is the only
        # construction under which the crosshair cannot land somewhere the line is
        # not. A parallel `data-v` shipped for one cycle, was parsed into the
        # per-day index, and was never read from it -- about ten bytes a point on
        # a figure that can carry five series over a decade of sessions, and, in
        # `f"{p['value']:.6f}"` nested inside a single-quoted f-string, a
        # `SyntaxError` on the 3.11 `pyproject.toml` declares as the minimum.
        # Reusing the outer quote across nesting levels is PEP 701, so 3.12+ only;
        # the dev interpreter here is 3.14 and could not see it.
        lines.append(
            f'<polyline class="lc-line {slot(index)}" points="{coords}" '
            f'data-key="{esc(str(s["key"]))}" '
            f'data-label="{esc(str(s["label"]))}" '
            f'data-d="{",".join(p["day"] for p in points)}" '
            f'data-t="{",".join(d.pct(p["value"]) for p in points)}"/>'
        )

    # --- the crosshair, empty until something moves it
    crosshair = (
        f'<g class="lc-cross" hidden>'
        f'<line class="lc-cross-line" y1="{PAD_T:.1f}" y2="{HEIGHT - PAD_B:.1f}" '
        f'x1="0" x2="0"/>'
        + "".join(
            f'<circle class="lc-dot {slot(i)}" r="3.5" cx="0" cy="0"/>'
            for i in range(len(drawn))
        )
        + "</g>"
    )

    svg = (
        f'<svg class="lc-svg" viewBox="0 0 {WIDTH:.0f} {HEIGHT:.0f}" '
        f'aria-hidden="true" focusable="false">'
        f"{grid}{y_labels}{x_labels}"
        f'<g class="lc-lines">{"".join(lines)}</g>'
        f"{crosshair}"
        "</svg>"
    )

    # The spine's days, formatted once by the house formatter, so the readout
    # and the tooltip show the same words the tables do.
    day_labels = ",".join(d.day(x) for x in spine_days)

    return (
        f'<figure class="lc" id="{esc(id)}" data-lc '
        f'data-first="{esc(spine_days[0])}" data-last="{esc(spine_days[-1])}" '
        f'data-days="{esc(",".join(spine_days))}" '
        f'data-daylabels="{esc(day_labels)}">'
        + _legend(series, drawn)
        + '<div class="lc-plot">'
        + svg
        # The visual tooltip, and it is a *separate node* from the `<output>`
        # readout below on purpose. The readout is the assistive-technology path
        # and is a polite live region; this one is `aria-hidden` and exists only
        # for a pointer. One node serving both would either announce on every
        # pixel of pointer movement or be invisible to a keyboard reader.
        + '<div class="lc-tip" hidden aria-hidden="true"></div>'
        + "</div>"
        + _scrubber(id, spine_days)
        + _figcaption(label, caption, drawn, spine_days)
        + "</figure>"
        + _absences(series)
        + _reading(series, spine_days, note=note)
    )


def _anchor(i: int, n: int) -> str:
    """Keep the first and last x label inside the drawing."""
    if i == 0:
        return "start"
    if i >= n * 0.94:
        return "end"
    return "middle"


def _legend(
    series: Sequence[Mapping[str, Any]], drawn: Sequence[Mapping[str, Any]]
) -> str:
    """The legend, carrying each series' ending value as its direct label.

    §17 of the brief asks for end-of-line labels so a reader is not mapping
    colours back to a remote key. Labels *at* the line ends collide the moment two
    subjects finish within a percent of each other -- which is most of the time on
    a comparison -- so the value sits in the legend beside the swatch instead. The
    legend is directly above the chart, which is near enough to be the same
    glance, and it never overlaps.
    """
    out = []
    for index, s in enumerate(drawn):
        end = s["points"][-1]["value"]
        reference = (
            '<span class="lc-ref">reference</span>' if s.get("is_reference") else ""
        )
        out.append(
            f'<button type="button" class="lc-key {slot(index)}" '
            f'data-series="{esc(str(s["key"]))}" aria-pressed="false">'
            f'<span class="lc-swatch"></span>'
            f'<span class="lc-name">{esc(str(s["label"]))}</span>'
            f'<span class="lc-end">{esc(d.pct(end))}</span>'
            f"{reference}</button>"
        )
    return f'<div class="lc-legend">{"".join(out)}</div>'


def _scrubber(id: str, days: Sequence[str]) -> str:
    """A native range input over the session index, plus a polite live readout.

    **This is the keyboard and touch path, not a fallback for one.** A pointer
    crosshair has no touch equivalent and an SVG cannot be arrow-keyed, so the
    scrubber is the primary way to read a value at a date and hover is the
    enhancement on top. Native `<input type="range">` rather than anything custom:
    arrows, Home, End, Page Up and Page Down all work already, it carries the
    product's one focus ring, and `risk.js` established the pattern on this screen
    family.

    `aria-live="polite"`, and only the scrubber drives it. Wiring a live region to
    pointer movement would emit one announcement per pixel.
    """
    return (
        '<div class="lc-scrub-row">'
        f'<label class="lc-scrub-label" for="{esc(id)}-scrub">Read values at</label>'
        f'<input type="range" class="lc-scrub" id="{esc(id)}-scrub" '
        f'min="0" max="{max(len(days) - 1, 0)}" value="{max(len(days) - 1, 0)}" '
        f'step="1" data-for="{esc(id)}" '
        f'aria-describedby="{esc(id)}-readout">'
        f'<output class="lc-readout" id="{esc(id)}-readout" '
        f'aria-live="polite">{esc(d.day(days[-1]))}</output>'
        "</div>"
    )


def _figcaption(
    label: str,
    caption: str,
    drawn: Sequence[Mapping[str, Any]],
    days: Sequence[str],
) -> str:
    """What the chart is, and how to read it without a pointer."""
    subjects = ", ".join(str(s["label"]) for s in drawn)
    extra = f" {esc(caption)}" if caption else ""
    return (
        '<figcaption class="lc-cap">'
        f"{esc(label)}: {esc(subjects)}, {esc(d.day(days[0]))} to "
        f"{esc(d.day(days[-1]))}, as cumulative return.{extra} "
        "Drag the slider, or use its arrow keys, to read every line at one date. "
        "The full figures are in the table below."
        "</figcaption>"
    )


def _absences(series: Sequence[Mapping[str, Any]]) -> str:
    """Every subject that has no line, named, with its reason.

    A subject that cannot be drawn is the one a reader is most likely to
    misunderstand: an absent line looks exactly like a line that was never
    requested. So it is stated in words, outside the figure, rather than being
    left to the legend's silence.
    """
    missing = [s for s in series if not s.get("points")]
    if not missing:
        return ""
    rows = "".join(
        "<li>"
        f'<span class="lc-gone-name">{esc(str(s["label"]))}</span> '
        f'<span class="lc-gone-why">{esc(str(s.get("why") or "no data over this window"))}</span>'
        "</li>"
        for s in missing
    )
    word = "line" if len(missing) == 1 else "lines"
    return (
        f'<div class="lc-gone"><p class="lc-gone-head">'
        f"{len(missing)} {word} could not be drawn</p>"
        f"<ul>{rows}</ul></div>"
    )


def _reading(
    series: Sequence[Mapping[str, Any]], days: Sequence[str], *, note: str = ""
) -> str:
    """The chart as a table. Not a fallback for it -- it *is* it, for a reader
    who traverses rather than looks.

    One row per session on the shared spine, one column per drawn series. Inside a
    native `<details>` because it is long, which is the convention `api/stats.py`
    already uses for its own dense tables.
    """
    drawn = _usable(series)
    if not drawn:
        return ""
    head = (
        "<tr><th>Date</th>"
        + "".join(f'<th class="num">{esc(str(s["label"]))}</th>' for s in drawn)
        + "</tr>"
    )
    by_day = [
        {p["day"]: p["value"] for p in s["points"]}
        for s in drawn
    ]
    rows = []
    for day in days:
        cells = "".join(
            f'<td class="num">{esc(d.pct(m[day])) if day in m else d.absent("this subject has no session on this date")}</td>'
            for m in by_day
        )
        rows.append(f'<tr><th class="mono">{esc(d.day(day))}</th>{cells}</tr>')
    return d.disclosure(
        f"Every session as a table ({len(days)} rows)",
        d.table(
            head,
            "".join(rows),
            caption=note or "Cumulative return by session",
            tall=True,
        ),
    )


# ============================================================ the allocation ring


#: The drawing's own coordinate space. Rendered into a `viewBox`, so these are
#: not pixels and the figure scales with its container.
RING_SIZE = 240.0
RING_CENTRE = RING_SIZE / 2.0
RING_RADIUS = 92.0
RING_THICKNESS = 34.0

#: A hairline of background between neighbouring arcs, so two arcs read as two
#: slices rather than one shape that changed colour. Degrees, taken off the end
#: of each arc. It is also the separator the palette's own validation assumes:
#: adjacent fills are checked as adjacent, and touching fills of similar
#: lightness are what that check exists to catch.
RING_GAP_DEGREES = 1.0

#: A slice thinner than this cannot carry a gap without inverting -- its end
#: would precede its start -- so it is drawn gapless rather than backwards.
RING_MIN_GAP_ARC = 2.5

#: WHY THIS IS A CATEGORICAL PALETTE AND NOT THE SEQUENTIAL RAMP IT WAS.
#:
#: The ramp was one hue mixed toward the surface in decreasing strength, and
#: the argument for it was that these slices are ALREADY ORDERED, largest to
#: smallest, so a ramp encodes that ordering a second time. That is true, and
#: it is the wrong thing to encode twice. Size is printed as a percentage on
#: every legend row and again in the holdings table; what a reader cannot do
#: without is tell WHICH ARC IS WHICH, and two holdings a few rows apart were
#: one shade apart -- a difference that does not survive the trip from the
#: ring to the legend, which is the only trip that matters here.
#:
#: The other half of the old argument was that eleven unrelated hues assert
#: eleven unrelated categories. A fund's constituents ARE unrelated
#: categories: they share nothing but membership, and the ring is a set, not
#: a scale. The rainbow this was asked not to be is an unvalidated one.
#: How many declared categorical hues the fund ring has. Ten, because a fund
#: publishes its top ten constituents and `funds.TOP_HOLDINGS` asks for that
#: many. An eleventh slice is the remainder and wears a neutral, never a
#: generated hue -- a palette has as many colours as were validated for it.
FUND_SLOTS = 10


def _ring_point(radius: float, degrees: float) -> tuple[float, float]:
    """Cartesian point on the ring, 0 degrees at the top, going clockwise.

    The same convention as `cockpit/chord.py`, and for the same reason: every
    other reading order on these screens is top-and-clockwise, and a ring whose
    largest slice starts at three o'clock makes a reader hunt for where the
    list begins.
    """
    theta = math.radians(degrees - 90.0)
    return (
        RING_CENTRE + radius * math.cos(theta),
        RING_CENTRE + radius * math.sin(theta),
    )


def _ring_arc(start: float, end: float) -> str:
    x0, y0 = _ring_point(RING_RADIUS, start)
    x1, y1 = _ring_point(RING_RADIUS, end)
    large = 1 if (end - start) > 180.0 else 0
    return (
        f"M {x0:.2f} {y0:.2f} A {RING_RADIUS:.2f} {RING_RADIUS:.2f} "
        f"0 {large} 1 {x1:.2f} {y1:.2f}"
    )


def _ring_tone(index: int, total: int, is_other: bool) -> str:
    """One slice's fill: a declared categorical hue, or the remainder's neutral.

    A TOKEN PER SLOT, WHERE THIS USED TO BE ONE MIX OF THE ACCENT. The ramp it
    replaces was a single hue at eleven strengths, so the largest holding and
    the smallest were the same colour at different dilutions. That is a
    sequential encoding -- it says *more* and *less* -- and a fund's
    constituents are a categorical set whose only order is the size already
    printed beside every one of them. Two holdings four rows apart were a
    shade apart, which is not a distinction a reader can carry to a legend.

    Tokens rather than `color-mix`, reversing what this docstring used to
    argue. The objection was sound for what it described: a mix of one accent
    is *derivable*, so it needed no declaration in three theme scopes. These
    are ten chosen hues whose dark steps are selected rather than flipped, so
    there is nothing to derive them from -- `tokens.css` carries the
    validation evidence and the limit.

    `total` is deliberately unread. The slot is the slice's own position, so a
    holding keeps its colour when the fund publishes one more constituent:
    colour follows the entity, never the count of its neighbours.
    """
    if is_other or index >= FUND_SLOTS:
        # Never a generated hue. `Other` is not the smallest holding, it is a
        # different kind of thing -- a bag of them -- and a step of the same
        # palette would file it as the eleventh constituent. A neutral says it
        # is a remainder. An index past the last declared slot folds here for
        # the same reason rather than cycling: a repeated hue asserts that two
        # unrelated holdings are the same one.
        return "color-mix(in oklab, var(--ink-2) 34%, var(--surface))"
    return f"var(--fund-{index + 1})"


def _tone_of(piece: Any, index: int, total: int) -> str:
    """A slice's colour: its own if it carries one, else the position ramp.

    The fund ring's slices are ordered largest to smallest and carry no identity
    worth preserving between renders, so a sequential ramp by position is right
    for them and is what they still get. A portfolio allocation is the opposite
    case -- the same security appears in two rings whose orderings differ, and a
    ramp by position would repaint it between them -- so those slices bring
    their own tone and this honours it.

    Duck-typed rather than branched on a class, because `donut_chart` has never
    known what kind of allocation it was drawing and should not start.
    """
    own = getattr(piece, "tone", "")
    if own:
        return str(own)
    return _ring_tone(index, total, bool(getattr(piece, "is_other", False)))


def donut_chart(
    allocation: Any,
    *,
    caption: str = "",
    label: str = "Allocation",
    formatter: Any = None,
) -> str:
    """One fund's allocation, as a ring of arcs sized by published weight.

    `allocation` is an `enrichment.etf.Allocation` -- the SAME object built from
    the SAME `HoldingRow` list the holdings table below is rendered from. This
    function reads no snapshot, opens no connection and computes no weight: it
    turns an ordered list of shares into arcs. That is what makes the chart and
    the table incapable of describing two different compositions.

    **THE CIRCLE IS THE FUND, NOT THE DISCLOSED PART OF IT.** An arc's sweep is
    its published weight against `allocation.denominator`, which is `1.0` unless
    the published weights exceed it. So a fund that discloses 43.87% of itself
    -- IWM does; it publishes 250 of 1,941 holdings -- draws a ring that is
    nine-twentieths full, and the rest is a visible, labelled track. Scaling
    those arcs up to close the ring would assert that the undisclosed tail
    resembles the disclosed head, which is the one claim `residual_weight`,
    `WeightAudit` and `risk/lookthrough.py` were each separately built to avoid
    making. It is also the single easiest false statement to make in a chart,
    because a full ring looks finished and a partial one looks broken.

    Every number the reader sees is the published one. Only the geometry is
    bounded, and `allocation.overflow` says so on the rare fund whose weights
    total more than a hundred per cent.

    `aria-hidden`, with the legend beside it as the accessible reading -- the
    pattern `api/stats.py`'s chord diagram established. The legend is real text
    in the document, so the figure needs no script to be read, and the holdings
    table below carries the same figures a third time.
    """
    fmt = formatter or (lambda w: d.pct(w, 2))
    slices = list(allocation.slices)
    if not slices:
        return ""

    denominator = allocation.denominator or 1.0
    arcs: list[str] = []
    angle = 0.0
    for index, piece in enumerate(slices):
        sweep = 360.0 * (piece.weight / denominator)
        end = angle + sweep
        # The gap is taken off the END of the arc, so the first slice still
        # begins exactly at twelve o'clock and the ring's origin is not a
        # fraction of a degree adrift from the one the eye expects.
        drawn_end = end - RING_GAP_DEGREES if sweep > RING_MIN_GAP_ARC else end
        arcs.append(
            f'<path class="ring-arc" d="{_ring_arc(angle, drawn_end)}" '
            f'style="--ring-tone:{_tone_of(piece, index, len(slices))}" '
            f'data-slice="{esc(piece.key)}"></path>'
        )
        angle = end

    track = (
        f'<circle class="ring-track" cx="{RING_CENTRE:.2f}" '
        f'cy="{RING_CENTRE:.2f}" r="{RING_RADIUS:.2f}"></circle>'
    )
    svg = (
        f'<svg class="ring" viewBox="0 0 {RING_SIZE:.0f} {RING_SIZE:.0f}" '
        f'aria-hidden="true" focusable="false" '
        f'style="--ring-thickness:{RING_THICKNESS:.0f}">'
        f"{track}"
        f'<g class="ring-arcs">{"".join(arcs)}</g>'
        "</svg>"
    )

    rows = ""
    for index, piece in enumerate(slices):
        tone = _tone_of(piece, index, len(slices))
        rows += (
            f'<li class="ring-key" data-slice="{esc(piece.key)}">'
            f'<span class="ring-swatch" style="--ring-tone:{tone}"></span>'
            f'<span class="ring-label">{esc(piece.label)}</span>'
            f'<span class="ring-weight num">{fmt(piece.weight)}</span>'
            "</li>"
        )

    # The undrawn remainder gets a row of its own, worded as an absence rather
    # than as a holding. Below a tenth of a per cent it is rounding, and a
    # legend entry reading "0.00%" teaches a reader to distrust the others.
    if allocation.shortfall > 0.001:
        rows += (
            '<li class="ring-key ring-rest">'
            '<span class="ring-swatch ring-swatch-rest"></span>'
            '<span class="ring-label">Not accounted for</span>'
            f'<span class="ring-weight num">{fmt(allocation.shortfall)}</span>'
            "</li>"
        )

    legend = f'<ul class="ring-keys">{rows}</ul>'
    figcaption = f"<figcaption>{esc(caption)}</figcaption>" if caption else ""
    return (
        f'<figure class="ring-fig" data-ring aria-label="{esc(label)}">'
        f'<div class="ring-body">{svg}{legend}</div>'
        f"{figcaption}"
        "</figure>"
    )
