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

from ramos import palette
from ramos.api import design as d
from ramos.api.design import esc

#: The drawing surface, in user units. The aspect ratio is fixed and the rendered
#: height follows the width, so the chart is responsive without
#: `preserveAspectRatio="none"` -- which would stretch every tick label.
WIDTH = 1000.0
HEIGHT = 400.0

#: Room for the axis labels. Left for the y values, bottom for the dates --
#: and, since RC16.1.2, for an axis TITLE outside each of those.
#:
#: `PAD_L` and `PAD_B` grew by 24u each to make that room. **`chart.js` used
#: to hardcode all four**, with a comment claiming it read them off the
#: viewBox when only the width and height came from there -- so this change
#: would have moved the server's plot and left the crosshair mapping a
#: pointer to the wrong date, silently, with the line still drawn correctly.
#: They are published as `data-pad-*` on the figure and read from there now,
#: so the class of defect is gone rather than this instance of it dodged.
#: The FLOOR, not the value. `_pad_left` widens it to fit the labels a
#: particular chart draws; this is what a chart with no y labels at all
#: would use, and the fallback `chart.js` carries for a page rendered
#: before the pad was published.
PAD_L = 86.0
PAD_R = 14.0
PAD_T = 14.0
PAD_B = 58.0

#: Where the rotated y-axis title sits, and how much room it needs to the
#: right of itself before a tick label may begin.
Y_TITLE_X = 20.0
Y_TITLE_ROOM = 30.0

#: The tick-label size the pad is SIZED FOR, in user units, and the advance
#: of one character at that size.
#:
#: **This number lives in two files and nothing type-checks it.** The labels
#: are drawn by CSS (`.lc-ylab` in `screens.css`), which also raises them at
#: narrow viewports; Python cannot see any of that. 16u is the largest step
#: at which an axis TITLE is still drawn -- below 760px `screens.css` hides
#: `.lc-axis` outright, precisely so the labels may grow into the space the
#: title would have occupied without landing on top of it.
#:
#: 0.62em is a deliberately generous advance for a monospaced face: too wide
#: costs a little plot width, too narrow puts a label back under the title.
#: `test_chart_interaction` pins this against the CSS so the two cannot
#: drift apart silently.
YLAB_DESIGN_SIZE = 16.0
MONO_ADVANCE = 0.62


def _pad_left(labels: Sequence[str], *, titled: bool, floor: float) -> float:
    """How much room this chart's own y labels need, plus its title.

    A constant cannot do this. The y labels are `text-anchor="end"` against
    the pad, so they grow LEFTWARDS -- and how far depends on the unit: a
    percent axis spells `-20.00%` and a money axis spells `100,000.00`, which
    is three characters wider before any of it has been rendered. One pad
    fitted to the first puts the second through the axis title and off the
    left edge of the drawing.
    """
    widest = max((len(text) for text in labels), default=0)
    room = Y_TITLE_ROOM if titled else 8.0
    wanted = max(floor, room + widest * MONO_ADVANCE * YLAB_DESIGN_SIZE + 10.0)
    # **Rounded here, because it is PUBLISHED as an integer.**
    # `data-pad-l` is written `:.0f` and `chart.js` lays the crosshair out
    # on that, so an unrounded value used for the drawing puts the line and
    # the crosshair up to half a user unit apart -- small, invisible, and
    # exactly the class of disagreement publishing the pad exists to end.
    # Up, never to nearest: rounding down would hand back less room than
    # the labels were measured to need.
    return float(math.ceil(wanted))

#: The delimiter every packed list on a figure is joined with, and it is `|`
#: rather than `,` because **a comma is a thousands separator**.
#:
#: `data-t` carries each point's value already spelled by the house
#: formatter, and `chart.js` splits it to pair values with days.
#: `format.money` is `f"{n:,.2f}"`, so a balance of 12,345.67 contributed
#: TWO tokens where the day list contributed one -- every later value
#: shifted onto the wrong date, and the tooltip read "12" for a session
#: worth 12,345.67 while the plotted line, which is a separate attribute,
#: stayed correct. Measured on a five-point money series: the days paired
#: with "9", "329.92", "10", "111.22", "12". Reported from production as
#: alternating whole-number hover values on Portfolio Growth.
#:
#: `|` cannot appear in anything `LINE_UNITS` can produce, and `_pack`
#: refuses rather than trusting that -- a unit added later whose formatter
#: emits the separator is a defect that must fail at render, not a chart
#: that silently starts lying again.
SERIES_SEP = "|"


def _pack(parts: Sequence[str], what: str) -> str:
    """Join one figure's per-point strings for the browser to split apart.

    Raises on a part containing `SERIES_SEP`. This is the guard the comma
    version did not have: that code assumed no formatted value could contain
    its own delimiter, which was true of `pct` and `ratio` and false of
    `money` from the day that unit was added.
    """
    for part in parts:
        if SERIES_SEP in part:
            raise ValueError(
                f"{what}: {part!r} contains the series separator "
                f"{SERIES_SEP!r}, which would silently misalign every later "
                "point from its day"
            )
    return SERIES_SEP.join(parts)


#: How many series get a distinct treatment. Beyond this a reader cannot follow
#: any single line, so the caller is expected to cap before it gets here; a fifth
#: series would silently reuse the fourth's colour and dash, which is why
#: `slot()` clamps rather than wrapping.
MAX_SERIES = 5

#: Roughly how many horizontal gridlines to aim for. Not a promise: the tick step
#: is chosen from a fixed ladder so the labels are readable numbers, and that can
#: land on four or six.
Y_TICKS = 5

#: The y-axis titles more than one screen needs, declared once.
#:
#: Two screens draw a cumulative-return line and two draw a drawdown, and
#: an axis title is a label a reader uses to decide what a number MEANS --
#: so two spellings of one quantity is the same defect as two formatters
#: for one figure. Decided from the SERIES rather than from the section
#: heading: the Benchmarks overlay sits under a heading that reads
#: "Growth", and an axis repeating that word would say nothing, while the
#: thing it has to say is that these are cumulative returns in percent.
CUMULATIVE_RETURN_AXIS = "Cumulative return (%)"
DRAWDOWN_AXIS = "Drawdown from prior peak (%)"

#: How a chart spells its values, on the axis and everywhere else.
#:
#: This was `d.pct`, hardcoded in four places, and every caller happened to be
#: charting a fraction so it happened to be right. That is not the same as being
#: a contract: the first caller with a wealth INDEX would have had 1.18 rendered
#: as "118.00%" on the axis, in the legend, in the tooltip and in the table, with
#: nothing in the signature to have warned them.
#:
#: Declared as data so the four sites read one formatter, and so a unit the chart
#: cannot spell is a `KeyError` at render rather than a wrong number on a screen.
LINE_UNITS: dict[str, Any] = {
    # A fraction rendered as a percentage: 0.1842 -> "18.42%". Cumulative
    # return, drawdown, volatility -- almost everything this application charts.
    "percent": lambda v: d.pct(v),
    # A plain multiple: a wealth index, a ratio, a score. 1.18 -> "1.18".
    "ratio": lambda v: d.ratio(v),
    # A money amount, with separators and no symbol -- the symbol is the
    # caller's, because this application does not assume a currency.
    "money": lambda v: d.money(v),
}

#: What a caller gets if it says nothing. Percent, because that is what every
#: existing caller charts and changing their output was not the point of adding
#: the parameter.
DEFAULT_UNIT = "percent"


def unit_formatter(unit: str):
    """The one formatter a chart spells all of its values with.

    Raises on an unknown unit rather than falling back. A silent fallback to
    percent is exactly the failure this table exists to prevent -- it would put
    "118.00%" under a heading that says the axis is an index, which is a wrong
    number rather than a missing one.
    """
    try:
        return LINE_UNITS[unit]
    except KeyError:
        raise ValueError(
            f"{unit!r} is not a unit this chart can spell; "
            f"declare one of {sorted(LINE_UNITS)}"
        ) from None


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


def _span_ticks(low: float, high: float, *, target: int = Y_TICKS) -> list[float]:
    """Readable ticks spanning `[low, high]`, WITHOUT forcing zero in.

    **`_nice_ticks` is built for cumulative returns and must not be used for a
    wealth index.** Two of its decisions are right there and wrong here: it
    forces 0 into the range, because a return line crossing back through its
    start is the most important thing on that chart; and its largest step is
    5.0, because a return of 500% is already an extreme axis.

    A balance of 10,000 breaks both. Forcing zero in turns a 10,000-to-14,500
    path into a flat smear against the top of a 0-to-14,500 axis, and a span of
    14,500 against a largest step of 5.0 asks for about 2,900 gridlines --
    measured, 2,401 of them and 344 KB of markup on the default view of this
    report.

    So the step is chosen from the data's own magnitude rather than from a
    fixed ladder: the largest power of ten below the span, refined by 1, 2 or
    5, which is the standard construction and has no upper bound to run into.
    """
    if high - low < 1e-12:
        # A flat line still needs an axis. One unit either side of it.
        pad = abs(high) * 0.05 or 1.0
        low, high = low - pad, high + pad
    span = high - low
    raw = span / max(target - 1, 1)
    magnitude = 10.0 ** math.floor(math.log10(raw)) if raw > 0 else 1.0
    for multiple in (1.0, 2.0, 2.5, 5.0, 10.0):
        step = magnitude * multiple
        if span / step <= target:
            break
    first = math.floor(low / step) * step
    last = math.ceil(high / step) * step
    out: list[float] = []
    value = first
    steps = int(round((last - first) / step)) + 1
    for _ in range(steps):
        rounded = round(value, 10)
        out.append(rounded + 0.0 if rounded else 0.0)
        value += step
    return sorted(out)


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
            if of == "month" and (cur.month, cur.year) != (prev.month, prev.year) or of == "quarter" and (
                (cur.month - 1) // 3,
                cur.year,
            ) != ((prev.month - 1) // 3, prev.year) or of == "year" and cur.year != prev.year:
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
    unit: str = DEFAULT_UNIT,
    measure: str = "cumulative return",
    scale: str = "linear",
    y_title: str = "",
    x_title: str = "Date",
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

    `unit` is how every value on the figure is spelled -- the axis, the legend's
    end values, the tooltip and the table all read one formatter, so they cannot
    disagree about what the numbers mean.

    `y_title` and `x_title` are the axis titles, and they must name the
    quantity AND its unit -- "Cumulative return (%)", not "Return". A chart
    with no y title was the state this shipped in: every line chart in the
    product drew a value axis that said nothing about what the numbers were,
    and a reader's only clue was the `%` on the tick labels, which is
    equally true of a return, a drawdown and a volatility. `y_title` is
    defaulted to the EMPTY string rather than to a guess -- no title is true
    of every caller and a wrong axis title is worse than none, so a caller
    that says nothing draws nothing.

    **The default is a fixture affordance, not a licence.** Every SCREEN has
    to pass one, and `test_chart_interaction` enforces that by parsing the
    call sites under `api/` -- rejecting a missing one AND an empty one, and
    failing if it finds fewer sites than exist, so a rename cannot make it
    pass over nothing. Making the parameter required instead was tried and
    reverted: it costs forty test fixtures an axis title they have no reader
    for, to catch what the census already catches on the paths that matter.

    `measure` must AGREE with it. The two are read by different people --
    `y_title` is drawn inside the `aria-hidden` SVG and `measure` is what
    the figcaption says -- so a chart whose title reads "Drawdown" and
    whose measure reads "cumulative return" tells two readers two
    different things. That was live on the Benchmarks drawdown overlay.

    `measure` is what the values ARE, in words, for the caption and the table's
    accessible name. It was hardcoded to "cumulative return", which is right for
    three of the four charts in this product and announced the drawdown chart --
    "Below the previous peak" -- as a cumulative return to anyone who could not
    see it. It follows that every series on one
    chart must share a unit; a caller with two genuinely different units has two
    charts, because one axis cannot be labelled for both.
    """
    drawn = _usable(series)
    if not drawn:
        return ""
    fmt = unit_formatter(unit)
    # `pad_l` shadows `PAD_L` for the whole of this function on purpose: the
    # module constant is the floor and this is the value, and a geometry
    # expression that reached past it to the constant would put the plot and
    # the axis in different places. It is computed after `ticks`, below.

    values = [p["value"] for s in drawn for p in s["points"]]

    # **A LOG SCALE CHANGES THE AXIS, NEVER THE SERIES.**
    #
    # Every value below -- the legend's end figures, the tooltip, the scrubber
    # readout and the data table -- is the one the caller passed, spelled by the
    # same `fmt`. What `scale` moves is where a value SITS, through `y_of`, so
    # Normal and Logarithmic are two pictures of one set of numbers rather than
    # two calculations. A mode that recomputed returns would be a second
    # definition of portfolio growth reachable from a radio button.
    #
    # It is refused rather than approximated when the data cannot support it: a
    # logarithm needs strictly positive values, and a wealth path that reached
    # zero has no log position. Clamping to an epsilon would draw a line
    # plunging to the axis floor and labelled with a real number.
    # **A log scale is REFUSED, not silently downgraded.** Falling back to
    # linear while the control still reads "Logarithmic" is an absence stating
    # the wrong reason: the reader asked for one picture and is shown another
    # with nothing to say so. `log_refused` is carried to the caption.
    wants_log = scale == "log"
    log_refused = wants_log and min(values) <= 0.0
    logarithmic = wants_log and not log_refused

    plot_w = WIDTH - PAD_L - PAD_R
    plot_h = HEIGHT - PAD_T - PAD_B

    if logarithmic:
        import math as _math

        log_lo, log_hi = _math.log10(min(values)), _math.log10(max(values))
        if log_hi - log_lo < 1e-9:
            log_lo, log_hi = log_lo - 0.5, log_hi + 0.5
        pad = (log_hi - log_lo) * 0.05
        log_lo, log_hi = log_lo - pad, log_hi + pad
        log_span = (log_hi - log_lo) or 1.0
        # Ticks are placed evenly in LOG space and labelled with the real value
        # they stand for, so the gridlines a reader sees are the ones the
        # spacing implies.
        ticks = [
            10.0 ** (log_lo + log_span * i / (Y_TICKS - 1))
            for i in range(Y_TICKS)
        ]
        axis_lo, axis_hi = min(ticks), max(ticks)

        def y_of(value: float) -> float:
            if value <= 0.0:
                return PAD_T + plot_h
            return (
                PAD_T
                + (log_hi - _math.log10(value)) / log_span * plot_h
            )

    else:
        lo, hi = min(values), max(values)
        # **The ladder depends on what the numbers ARE.** A cumulative return
        # wants zero on the axis; a balance does not, and forcing it there
        # flattens the whole line against the top of the plot. See
        # `_span_ticks`.
        ticks = (
            _nice_ticks(lo, hi) if unit == "percent" else _span_ticks(lo, hi)
        )
        axis_lo, axis_hi = min(ticks), max(ticks)
        span = (axis_hi - axis_lo) or 1.0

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

    # **x comes from the session's TRUE ordinal where the caller supplies one.**
    #
    # Position in the drawn sample is only a faithful proxy for position in time
    # while the sample is evenly spaced. `pipeline.analytics.chart_indexes`
    # keeps each bucket's extremes, so it is not: two adjacent drawn points can
    # be one session apart or twenty. Placing both gaps at the same width bunches
    # a volatile stretch, stretches a calm one, and moves every date tick off the
    # session it belongs to.
    #
    # So a point may carry `i`, its index in the FULL session calendar, and the
    # axis is laid out on that. The fallback is the old sample-position rule,
    # for a caller that has no ordinal to give -- a scenario replay builds its
    # subjects independently and has no single calendar to be an ordinal in.
    ordinal_of = {
        p["day"]: p["i"]
        for s in drawn
        for p in s["points"]
        if isinstance(p.get("i"), int)
    }
    #
    # **The iteration variable is `spine_day`, and the name is not a
    # matter of taste.** It was `d`, this module's alias for
    # `ramos.api.design`, which is read further down by
    # `day_labels = _pack([d.day(x) for x in spine_days], ...)`.
    #
    # From Python 3.12 a comprehension is inlined into the enclosing
    # function rather than given a frame of its own, and `symtable` then
    # reports this target as LOCAL to `line_chart` -- so the one name sat
    # in both `co_varnames` and `co_names` of a single code object, and
    # which of the two a read meant was settled by the compiler rather
    # than by this file.
    #
    # **Production, on python3.12, answered 500 from every route through
    # this renderer with `UnboundLocalError: cannot access local variable
    # 'd'`** -- seven call sites, Analytics and Strategies among them.
    # That traceback is the evidence for what 3.12 made of the read; it
    # was not reproduced here and no 3.12 interpreter was run.
    #
    # It could not be. The development interpreter is 3.14, which
    # compiles the same read as LOAD_GLOBAL and draws the chart
    # perfectly: a direct render proof PASSES on it with the defect
    # present. Same shape as the PEP 701 f-string trap recorded further
    # down this file -- the interpreter in front of us hiding what the
    # one serving users does -- and the reason the standing check is
    # static rather than a render: no name may be both a module-level
    # import and a comprehension target in one function.
    if len(ordinal_of) == len(spine_days):
        lo_ord = min(ordinal_of.values())
        hi_ord = max(ordinal_of.values())
        span_ord = max(hi_ord - lo_ord, 1)
        position = {
            spine_day: (ordinal_of[spine_day] - lo_ord) / span_ord
            for spine_day in spine_days
        }
    else:
        last = max(len(spine_days) - 1, 1)
        position = {
            spine_day: i / last
            for i, spine_day in enumerate(spine_days)
        }

    # --- the pad, now that the ticks and their spelling are both known
    pad_l = _pad_left(
        [fmt(t) for t in ticks], titled=bool(y_title), floor=PAD_L
    )
    plot_w = WIDTH - pad_l - PAD_R

    def x_of(day: str) -> float:
        return pad_l + position[day] * plot_w

    # --- gridlines and y labels
    grid = "".join(
        f'<line class="lc-grid" x1="{pad_l:.1f}" x2="{WIDTH - PAD_R:.1f}" '
        f'y1="{y_of(t):.2f}" y2="{y_of(t):.2f}"'
        + (' data-zero="1"' if abs(t) < 1e-12 else "")
        + "/>"
        for t in ticks
    )
    y_labels = "".join(
        f'<text class="lc-ylab" x="{pad_l - 8:.1f}" y="{y_of(t) + 3.5:.2f}" '
        f'text-anchor="end">{esc(fmt(t))}</text>'
        for t in ticks
    )

    # --- x labels
    # Placed with `x_of` on the same scale as the lines, so a tick sits over the
    # session it names. Built from the spine's own days, so a tick only ever
    # lands on a session the data contains.
    _last = max(len(spine_days) - 1, 1)
    x_labels = "".join(
        f'<text class="lc-xlab" x="{x_of(spine_days[i]):.2f}" '
        f'y="{HEIGHT - PAD_B + 18:.1f}" '
        f'text-anchor="{_anchor(i, _last)}">{esc(text)}</text>'
        for i, text in _date_ticks(spine_days)
    )

    # --- axis titles
    #
    # Drawn inside the SVG beside the ticks they explain, because that is
    # where a reader looks -- the figcaption below carries the sentence
    # version and a reader scanning the plot does not read it.
    #
    # `aria-hidden` covers the whole `<svg>`, so neither is announced at all.
    # **The accessible path is the figcaption, not the table headers.** Those
    # are `Date` and the series labels; what names the quantity is `measure`,
    # which the figcaption spells and which every caller must therefore keep
    # consistent with `y_title`. A chart whose title says drawdown and whose
    # measure says cumulative return tells two readers two different things.
    titles = ""
    if y_title:
        titles += (
            f'<text class="lc-axis lc-axis-y" transform="translate({Y_TITLE_X:.0f},'
            f'{PAD_T + plot_h / 2:.1f}) rotate(-90)" text-anchor="middle">'
            f"{esc(y_title)}</text>"
        )
    if x_title:
        titles += (
            f'<text class="lc-axis lc-axis-x" x="{pad_l + plot_w / 2:.1f}" '
            f'y="{HEIGHT - 14:.1f}" text-anchor="middle">{esc(x_title)}</text>'
        )

    # --- the lines
    lines = []
    for index, s in enumerate(drawn):
        points = s["points"]
        key = str(s["key"])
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
            f'data-d="{_pack([p["day"] for p in points], key)}" '
            f'data-t="{_pack([fmt(p["value"]) for p in points], key)}"/>'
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
        f"{grid}{y_labels}{x_labels}{titles}"
        f'<g class="lc-lines">{"".join(lines)}</g>'
        f"{crosshair}"
        "</svg>"
    )

    # The spine's days, formatted once by the house formatter, so the readout
    # and the tooltip show the same words the tables do.
    day_labels = _pack([d.day(x) for x in spine_days], "day labels")

    # **The x positions the server actually used, published for the browser.**
    #
    # `position` is ordinal-based whenever every point carries its `i` --
    # which `pipeline.analytics.chart_indexes` supplies, so the Analytics
    # growth and drawdown charts use it -- and evenly spaced otherwise.
    # `chart.js` assumed the even-spacing rule unconditionally, so on an
    # ordinal chart the crosshair and its dots were placed at a different x
    # from the line the server drew for that same session, and a pointer
    # landed on the wrong date. Publishing the positions removes the second
    # implementation rather than correcting it.
    positions = _pack(
        [f"{position[day]:.6f}" for day in spine_days], "positions"
    )

    return (
        f'<figure class="lc" id="{esc(id)}" data-lc '
        f'data-first="{esc(spine_days[0])}" data-last="{esc(spine_days[-1])}" '
        f'data-days="{esc(_pack(list(spine_days), "spine"))}" '
        f'data-daylabels="{esc(day_labels)}" '
        f'data-pos="{esc(positions)}" '
        f'data-pad-l="{pad_l:.0f}" data-pad-r="{PAD_R:.0f}" '
        f'data-pad-t="{PAD_T:.0f}" data-pad-b="{PAD_B:.0f}">'
        + _legend(series, drawn, fmt)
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
        + _figcaption(label, caption, drawn, spine_days, measure)
        + "</figure>"
        + _absences(series)
        + _reading(series, spine_days, note=note, fmt=fmt, measure=measure)
    )


def _anchor(i: int, n: int) -> str:
    """Keep the first and last x label inside the drawing."""
    if i == 0:
        return "start"
    if i >= n * 0.94:
        return "end"
    return "middle"


def _legend(
    series: Sequence[Mapping[str, Any]],
    drawn: Sequence[Mapping[str, Any]],
    fmt: Any = None,
) -> str:
    """The legend, carrying each series' ending value as its direct label.

    §17 of the brief asks for end-of-line labels so a reader is not mapping
    colours back to a remote key. Labels *at* the line ends collide the moment two
    subjects finish within a percent of each other -- which is most of the time on
    a comparison -- so the value sits in the legend beside the swatch instead. The
    legend is directly above the chart, which is near enough to be the same
    glance, and it never overlaps.
    """
    spell = fmt or unit_formatter(DEFAULT_UNIT)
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
            f'<span class="lc-end">{esc(spell(end))}</span>'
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
    measure: str = "cumulative return",
) -> str:
    """What the chart is, and how to read it without a pointer."""
    subjects = ", ".join(str(s["label"]) for s in drawn)
    extra = f" {esc(caption)}" if caption else ""
    return (
        '<figcaption class="lc-cap">'
        f"{esc(label)}: {esc(subjects)}, {esc(d.day(days[0]))} to "
        f"{esc(d.day(days[-1]))}, as {esc(measure)}.{extra} "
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
    series: Sequence[Mapping[str, Any]],
    days: Sequence[str],
    *,
    note: str = "",
    fmt: Any = None,
    measure: str = "cumulative return",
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
    # The same formatter the axis and the tooltip use, so the table cannot
    # spell one of these numbers differently from the figure above it.
    spell = fmt or unit_formatter(DEFAULT_UNIT)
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
            f'<td class="num">{esc(spell(m[day])) if day in m else d.absent("this subject has no session on this date")}</td>'
            for m in by_day
        )
        rows.append(f'<tr><th class="mono">{esc(d.day(day))}</th>{cells}</tr>')
    return d.disclosure(
        f"Every session as a table ({len(days)} rows)",
        d.table(
            head,
            "".join(rows),
            caption=note or f"{measure.capitalize()} by session",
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
#:
#: The count and the hues themselves now come from `ramos.palette`, which is
#: where every surface that colours a security reads them from. Nothing about
#: this ring changed: `palette.SECURITY_TONES[i]` is the same token this module
#: used to build by hand, and a test compares the two element for element.
FUND_SLOTS = palette.SECURITY_SLOTS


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
        # Never a generated hue for a FOLDING surface. `Other` is not the
        # smallest holding, it is a different kind of thing -- a bag of them -- and a step of the same
        # palette would file it as the eleventh constituent. A neutral says it
        # is a remainder. An index past the last declared slot folds here for
        # the same reason rather than cycling: a repeated hue asserts that two
        # unrelated holdings are the same one.
        return palette.NEUTRAL_TONE
    return palette.SECURITY_TONES[index]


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


# ============================================================ risk and reward
#
# A scatter, built here rather than in `api/cockpit.py` because this is where
# chart geometry lives and where `_nice_ticks` already is. What it replaced was
# a 100x40 viewBox with `preserveAspectRatio="none"`, no axes, no ticks, no
# labels and no legend, drawn in one colour and collapsed inside a `<details>`.

#: A scatter needs vertical room a sparkline does not: the y range is cumulative
#: return, which on a real book spans from a loss to several hundred percent.
SCATTER_W = 1000.0
SCATTER_H = 560.0
SC_PAD_L = 96.0
SC_PAD_R = 26.0
SC_PAD_T = 20.0
SC_PAD_B = 62.0

#: Bubble radii, in user units, and BOUNDED at both ends.
#:
#: The floor is what stops a 0.4% holding becoming a dot too small to hover; the
#: ceiling is what stops a 40% holding covering the four holdings behind it. An
#: unbounded radius makes the largest position erase its neighbours, which is
#: the opposite of what a weight encoding is for.
SC_MIN_R = 7.0
SC_MAX_R = 26.0

#: Roughly how many gridlines each axis aims for.
SC_X_TICKS = 6
SC_Y_TICKS = 6

#: Below this a label is not drawn beside its bubble. Not a cap on the DATA --
#: every point is still plotted, still in the table, still in the tooltip -- only
#: on the text, which collides into illegibility long before the dots do.
SC_LABEL_MIN_GAP_X = 74.0
SC_LABEL_MIN_GAP_Y = 15.0


#: The step ladder the scatter chooses a gridline interval from.
#:
#: Wider at the top than `_STEPS`, which is built for a cumulative-return line
#: over one window and stops at 500%. A per-security scatter legitimately spans
#: from a small loss to several hundred percent when one holding has run, and a
#: ladder that stops short would force the widest book onto two gridlines.
_SC_STEPS = (
    0.0005, 0.001, 0.002, 0.0025, 0.005, 0.01, 0.02, 0.025, 0.05,
    0.10, 0.20, 0.25, 0.50, 1.0, 2.0, 2.5, 5.0, 10.0, 20.0, 25.0, 50.0,
)

#: How much air to leave past the extreme points, as a share of the span. Enough
#: that the largest bubble's edge is not cut by the frame.
SC_MARGIN = 0.06


def _sc_axis(
    low: float, high: float, *, target: int, include_zero: bool
) -> tuple[float, float, list[float]]:
    """Axis bounds and gridlines for one scatter axis.

    Returns `(axis_low, axis_high, ticks)`, and the contract that matters is
    that **the bounds always contain the data**. Nothing is clipped, compressed
    or winsorized to improve the layout: a holding that returned +906% is drawn
    at +906% and the axis grows to hold it.

    This is deliberately NOT `_nice_ticks`, and the difference is the reason it
    exists. That function snaps both ends outward to a multiple of the step,
    which is right for a line chart whose axis IS its gridlines. On a scatter
    with one extreme holding the step is necessarily large, and snapping the
    near end outward by a whole step threw away half the plot -- measured, a
    book whose worst holding was -6% got an axis floor of -200%, so every
    ordinary holding was crushed into a band a few pixels tall while the empty
    space below it was drawn in full.

    So the bounds come from the data plus a margin, and the gridlines are the
    nice multiples that fall INSIDE those bounds. A reader still gets round
    numbers to read against; they are just no longer allowed to dictate how much
    empty chart is drawn.

    `include_zero` widens the range to the origin. True for the return axis,
    where the zero-return line is the single most important reference on the
    chart; it costs nothing on the volatility axis, which cannot be negative,
    but is left to the caller rather than assumed.
    """
    if include_zero:
        low = min(low, 0.0)
        high = max(high, 0.0)
    if high - low < 1e-12:
        pad = max(abs(high), 0.01) * 0.5
        low, high = low - pad, high + pad
    span = high - low
    axis_low = low - span * SC_MARGIN
    axis_high = high + span * SC_MARGIN
    if include_zero:
        # The margin must not push the origin off the chart when the data sits
        # entirely on one side of it.
        axis_low = min(axis_low, 0.0)
        axis_high = max(axis_high, 0.0)

    width = axis_high - axis_low
    step = _SC_STEPS[-1]
    for candidate in _SC_STEPS:
        if width / candidate <= target:
            step = candidate
            break
    first = math.ceil(axis_low / step) * step
    ticks: list[float] = []
    value = first
    # A bounded walk rather than `while value <= axis_high`: a step that somehow
    # arrived at zero or a non-finite bound would spin here, inside a render.
    for _ in range(target * 4 + 4):
        if value > axis_high + step * 1e-9:
            break
        rounded = round(value, 10)
        ticks.append(rounded + 0.0 if rounded else 0.0)
        value += step
    if include_zero and 0.0 not in ticks and axis_low <= 0.0 <= axis_high:
        ticks.append(0.0)
        ticks.sort()
    return axis_low, axis_high, ticks


def _sc_radius(weight: float | None, heaviest: float) -> float:
    """Bubble radius for one weight, area-proportional and bounded.

    Area rather than radius, because a reader compares bubbles by the ink in
    them: doubling the radius quadruples the area and reads as four times the
    holding. `sqrt` is what makes the area linear in the weight.

    A holding whose weight could not be read gets the floor and is named in the
    note. Sizing it as if it were the smallest would be a confident claim about
    a number this system does not have.
    """
    if weight is None or heaviest <= 0.0:
        return SC_MIN_R
    share = min(1.0, abs(weight) / heaviest)
    return SC_MIN_R + (SC_MAX_R - SC_MIN_R) * math.sqrt(share)


def _sc_labels(placed: Sequence[tuple[float, float, float, str]]) -> set[str]:
    """Which bubbles get a ticker beside them, largest first.

    Greedy: walk the points in descending weight and keep a label only when it
    clears every label already kept. The biggest holdings are the ones a reader
    is looking for, so they win the space, and the result is stable because the
    order is.

    This hides TEXT and never a point. The accessible reading of this chart is
    the table underneath, which carries every holding whether or not its label
    fitted.
    """
    keep: set[str] = set()
    taken: list[tuple[float, float]] = []
    for x, y, _r, ticker in placed:
        if any(
            abs(x - px) < SC_LABEL_MIN_GAP_X and abs(y - py) < SC_LABEL_MIN_GAP_Y
            for px, py in taken
        ):
            continue
        keep.add(ticker)
        taken.append((x, y))
    return keep


def scatter_chart(
    points: Sequence[Mapping[str, Any]],
    *,
    id: str,
    x_label: str,
    y_label: str,
    window_text: str = "",
    caption: str = "",
    tones: Mapping[str, str] | None = None,
) -> str:
    """Risk against reward, one bubble per holding.

    **Nothing is clipped, winsorized or transformed.** The axes come from
    `_sc_axis`, whose bounds are the data plus a margin, so the range contains
    every point by construction. A holding that returned +900% is drawn at
    +900% and the axis grows to hold it. That is a deliberate refusal:
    compressing a real return to improve the layout would make the chart lie
    about the one holding a reader most wants to look at.

    (An earlier version of this paragraph named `_nice_ticks`, which is the
    LINE chart's helper and snaps both ends outward to a multiple of the step.
    That is right for an axis which IS its gridlines and wrong here -- see
    `_sc_axis`, which records what the outward snap cost on a book with one
    extreme holding.)

    Every string the browser shows is formatted here and travels in a `data-`
    attribute, and `scatter.js` builds its tooltip with `createElement` and
    `textContent`. No raw value crosses to JavaScript and no markup is ever
    written there -- this application has already shipped one stored XSS through
    an attribute read back with `getAttribute` and concatenated into `innerHTML`,
    and a file that never writes markup cannot reintroduce it.

    The SVG is `aria-hidden` and the table beside it is the accessible reading,
    which is the same arrangement `line_chart` and `donut_chart` use. The table
    is not a fallback: it carries every holding, every figure and the window,
    including for the holdings whose label would not fit.
    """
    rows = [p for p in points if p.get("risk") is not None and p.get("reward") is not None]
    if len(rows) < 2:
        return ""

    risks = [float(p["risk"]) for p in rows]
    rewards = [float(p["reward"]) for p in rows]
    # Volatility cannot be negative, so its axis starts at the origin; the
    # return axis is widened to the origin because the zero-return line is the
    # reference the whole chart is read against.
    x_lo, x_hi, x_ticks = _sc_axis(
        min(risks), max(risks), target=SC_X_TICKS, include_zero=True
    )
    y_lo, y_hi, y_ticks = _sc_axis(
        min(rewards), max(rewards), target=SC_Y_TICKS, include_zero=True
    )
    if x_hi - x_lo < 1e-12 or y_hi - y_lo < 1e-12:
        return ""

    plot_w = SCATTER_W - SC_PAD_L - SC_PAD_R
    plot_h = SCATTER_H - SC_PAD_T - SC_PAD_B

    def px(value: float) -> float:
        return SC_PAD_L + (value - x_lo) / (x_hi - x_lo) * plot_w

    def py(value: float) -> float:
        return SC_PAD_T + (1.0 - (value - y_lo) / (y_hi - y_lo)) * plot_h

    weights = [abs(float(p["weight"])) for p in rows if p.get("weight") is not None]
    heaviest = max(weights) if weights else 0.0

    grid = []
    for value in y_ticks:
        y = py(value)
        zero = value == 0.0
        cls = "sc-zero" if zero else "sc-grid"
        grid.append(
            f'<line class="{cls}" x1="{SC_PAD_L:.1f}" y1="{y:.2f}" '
            f'x2="{SCATTER_W - SC_PAD_R:.1f}" y2="{y:.2f}"></line>'
        )
        grid.append(
            f'<text class="sc-tick sc-tick-y" x="{SC_PAD_L - 10:.1f}" y="{y:.2f}" '
            f'text-anchor="end" dominant-baseline="middle">'
            f"{esc(d.signed_pct(value, 0))}</text>"
        )
    for value in x_ticks:
        x = px(value)
        grid.append(
            f'<line class="sc-grid" x1="{x:.2f}" y1="{SC_PAD_T:.1f}" '
            f'x2="{x:.2f}" y2="{SCATTER_H - SC_PAD_B:.1f}"></line>'
        )
        grid.append(
            f'<text class="sc-tick sc-tick-x" x="{x:.2f}" '
            f'y="{SCATTER_H - SC_PAD_B + 20:.1f}" text-anchor="middle">'
            f"{esc(d.pct(value, 0))}</text>"
        )

    ordered = sorted(
        rows,
        key=lambda p: -(abs(float(p["weight"])) if p.get("weight") is not None else 0.0),
    )
    placed = [
        (
            px(float(p["risk"])),
            py(float(p["reward"])),
            _sc_radius(
                float(p["weight"]) if p.get("weight") is not None else None, heaviest
            ),
            str(p.get("ticker") or ""),
        )
        for p in ordered
    ]
    labelled = _sc_labels(placed)

    dots = []
    labels = []
    # Largest first in the DOM so the smallest are painted LAST and stay
    # clickable. SVG has no z-index; paint order is the only control there is.
    for point, (x, y, r, ticker) in zip(ordered, placed):
        tone = (tones or {}).get(ticker, "")
        style = f' style="--sc-tone:{tone}"' if tone else ""
        weight_text = (
            d.pct(point["weight"]) if point.get("weight") is not None else d.DASH
        )
        dots.append(
            f'<circle class="sc-dot" cx="{x:.2f}" cy="{y:.2f}" r="{r:.2f}"{style}'
            f' data-k="{esc(ticker)}"'
            f' data-ticker="{esc(ticker)}"'
            f' data-return="{esc(d.signed_pct(point["reward"], 1))}"'
            f' data-vol="{esc(d.pct(point["risk"], 1))}"'
            f' data-weight="{esc(weight_text)}"'
            f' data-window="{esc(window_text)}"></circle>'
        )
        if ticker in labelled:
            labels.append(
                # No tone here on purpose: a label is TEXT and has to clear
                # the contrast floor against the surface, which a mark's fill is
                # not required to do. It is drawn in ink with a surface halo.
                f'<text class="sc-label" x="{x + r + 5:.2f}" y="{y:.2f}"'
                f' dominant-baseline="middle">{esc(ticker)}</text>'
            )

    axes = (
        f'<text class="sc-axis sc-axis-x" x="{SC_PAD_L + plot_w / 2:.1f}" '
        f'y="{SCATTER_H - 8:.1f}" text-anchor="middle">{esc(x_label)}</text>'
        f'<text class="sc-axis sc-axis-y" x="{-(SC_PAD_T + plot_h / 2):.1f}" '
        f'y="16" text-anchor="middle" transform="rotate(-90)">{esc(y_label)}</text>'
    )
    frame = (
        f'<line class="sc-axis-line" x1="{SC_PAD_L:.1f}" y1="{SC_PAD_T:.1f}" '
        f'x2="{SC_PAD_L:.1f}" y2="{SCATTER_H - SC_PAD_B:.1f}"></line>'
        f'<line class="sc-axis-line" x1="{SC_PAD_L:.1f}" '
        f'y1="{SCATTER_H - SC_PAD_B:.1f}" x2="{SCATTER_W - SC_PAD_R:.1f}" '
        f'y2="{SCATTER_H - SC_PAD_B:.1f}"></line>'
    )
    cap = f"<figcaption>{esc(caption)}</figcaption>" if caption else ""
    return (
        f'<figure class="sc-figure" id="{esc(id)}" data-scatter>'
        # `aria-hidden` without `role="img"`: the two together are
        # contradictory, and the accessible reading of this chart is the table
        # beside it rather than a name on the graphic.
        f'<svg class="sc-svg" viewBox="0 0 {SCATTER_W:.0f} {SCATTER_H:.0f}" '
        f'aria-hidden="true" focusable="false">'
        f'{"".join(grid)}{frame}{axes}'
        f'<g class="sc-dots">{"".join(dots)}</g>'
        f'<g class="sc-labels">{"".join(labels)}</g>'
        "</svg>"
        '<div class="sc-tip" hidden></div>'
        f"{cap}</figure>"
    )


# ============================================================ RC16 Part 3
#
# The efficient frontier. A fourth primitive rather than a fifth caller of
# `scatter_chart`, and the reason is the point schema: that one requires a
# `ticker` and a `weight` per point, sizes its bubbles by the weight and runs a
# label-collision placer over them. A frontier point has no ticker and no
# weight, so forcing one through would mean inventing both.

#: Each named marker gets a SHAPE as well as a position, so Provided and
#: Proposed are told apart without colour. WCAG 1.4.1 is the rule; the practical
#: reason is that these two sit on the same curve and a reader comparing them is
#: doing the one task colour-blindness makes hardest.
#: How wide the transition map's plot is, and how tall. Its own box rather
#: than the scatter's, because it is read left-to-right as a progression and
#: wants to be wider than it is tall.
TRANS_W = 1000.0
#: Taller by exactly the room the x-axis title needs, and `TR_PAD_B`
#: grows by the same 24 units -- so `plot_h` is 242 before and after and
#: not one band moves. A title squeezed into the existing bottom pad
#: would have sat on the two end labels.
TRANS_H = 324.0
#: A FLOOR, not the pad. `_pad_left` sizes the real one from the labels
#: this chart will draw: `100%` at the 16u design size the stylesheet
#: steps to needs 40u, and 54u less the title's own 30u of room left 24.
#: The ticks ran through the title on every render.
TR_PAD_L = 54.0
TR_PAD_R = 16.0
TR_PAD_T = 12.0
TR_PAD_B = 70.0

#: Where the y axis is ticked. One tuple, because the labels are
#: measured for the pad and then drawn, and two spellings of this is how
#: a chart comes to reserve room for ticks it does not draw.
TR_TICKS = (0.0, 0.25, 0.5, 0.75, 1.0)

#: **What a column IS, rather than which way the axis runs.**
#:
#: Read off `optimize.frontier.build` rather than inferred from the
#: picture: the sweep's targets are `low_return + span * i / (n - 1)`,
#: evenly spaced in EXPECTED RETURN from the minimum-volatility
#: portfolio's own expected return up to the greatest the box allows. So
#: the axis is an index over those solved targets -- `#1` is the calmest
#: end and `#n` the highest-return end -- and it is not a continuous
#: risk scale, which is why the columns stand at their own numbers and a
#: refused target leaves a gap.
#:
#: Kept SHORT on purpose: `.sc-axis` steps to 17u below 1180px, and the
#: plot is 904u wide, so a title much past sixty characters runs off its
#: own axis. The full statement lives in `TRANSITION_BASIS`, which the
#: figcaption carries -- where it is also available to a screen reader
#: and to a reader below 760px, both of whom get no axis titles at all.
TRANSITION_X_AXIS = "Constrained efficient portfolio, by expected-return target"

#: GROSS, and the unit is spelled, because each column is normalised by
#: the sum of the magnitudes plus cash. For a long-only book gross is one
#: and the two readings coincide; where shorts are permitted they do not,
#: and an axis labelled 'weight' would show a 30% holding as 23% with
#: nothing on the chart to explain it.
#:
#: It says "gross" rather than "gross exposure" because CASH IS IN THE
#: DENOMINATOR and cash is not an exposure -- a reader taking the longer
#: phrase to mean securities only would read a book holding 10% cash as
#: fully invested. The caption spells the whole basis out. It is also
#: short because it is rotated, so its length is bounded by the 242u plot
#: HEIGHT rather than by the width.
TRANSITION_Y_AXIS = "Share of gross (%)"

#: The basis, in full, for the figcaption -- which is the ACCESSIBLE
#: reading of this figure and the only one a screen reader or a narrow
#: viewport gets, since the SVG is `aria-hidden` and `.sc-axis` is hidden
#: below 760px. Without it the gross denominator and the ordering lived
#: only in the two visible titles, which is to say nowhere for a reader
#: who cannot see them.
#:
#: It says what a BAND is and what the ordering varies, and leaves what a
#: COLUMN is to the caller's own caption -- which every caller already
#: states. Saying it twice read as two sentences about two things.
TRANSITION_BASIS = (
    "Each band is a holding's share of gross -- the sum of the weight "
    "magnitudes plus cash -- so a column always fills the height. "
    "Portfolios are ordered by expected-return target, in equal steps "
    "from the minimum-volatility end to the highest reachable return."
)


def transition_chart(
    columns: Sequence[Mapping[str, Any]],
    assets: Sequence[Mapping[str, Any]],
    *,
    id: str,
    caption: str = "",
    total_requested: int = 0,
) -> str:
    """How the efficient allocation changes from low risk to high risk.

    **One column per SOLVED frontier portfolio, and nothing between them.**
    The obvious drawing is a smooth stacked area, and it is the wrong one: the
    band between portfolio 12 and portfolio 13 would be an allocation nobody
    solved, interpolated to look continuous, and a reader tracing a security's
    edge would be reading weights this system never computed. Columns say
    exactly what was solved and no more -- and where a target failed, the gap
    is visible rather than spanned.

    `columns` is `(number, weights, cash)` per solved portfolio, already in
    frontier order. `assets` is the stacking order and the colours, which is
    the SAME order and the same colours every other Part-6 surface uses, so a
    band here and a dot on the frontier chart are the same security.

    **Zero-weight segments are skipped, and that drops nothing.** A frontier
    portfolio typically holds a handful of its universe, so emitting a
    zero-height rect for every security in every column would be most of the
    elements on the page representing nothing. An exact zero has no height to
    draw; every non-zero weight is drawn.

    The SVG is `aria-hidden` and the accessible reading is the summary table
    the caller renders beside it, plus the hundred-portfolio table that carries
    every weight. A third copy of those numbers here would be two tables to
    keep in agreement.
    """
    usable = [
        c
        for c in columns
        if isinstance(c.get("weights"), Mapping) and c.get("number") is not None
    ]
    if len(usable) < 2 or not assets:
        return ""

    # The ticks are spelled BEFORE the geometry, because the geometry
    # depends on them. A y label is `text-anchor="end"` against the pad
    # and grows leftwards, so the pad has to be sized from the widest
    # label this chart will actually draw -- the same reason `line_chart`
    # stopped using a constant for it.
    tick_labels = [d.pct(frac, 0) for frac in TR_TICKS]
    pad_l = _pad_left(tick_labels, titled=True, floor=TR_PAD_L)
    plot_w = TRANS_W - pad_l - TR_PAD_R
    plot_h = TRANS_H - TR_PAD_T - TR_PAD_B
    # **A column stands at its own portfolio NUMBER, not at its rank among the
    # survivors.** Packing the solved ones side by side draws #11 touching #13
    # and the band reads as continuous across a portfolio that does not exist
    # -- while the caption claims a gap is left rather than spanned. One of
    # those two had to change, and the honest one is the geometry.
    span = max(int(total_requested or 0), len(usable))
    slot = plot_w / float(span)

    def column_x(number: int) -> float:
        place = min(max(int(number) - 1, 0), span - 1)
        return pad_l + place * slot
    # A hairline between columns, but never more than a fifth of one: at a
    # hundred columns the gap would otherwise be most of the width.
    gap = min(1.0, slot * 0.2)
    bar = max(slot - gap, 0.5)

    bands: list[str] = []
    for column in usable:
        weights = column["weights"]
        x = column_x(column["number"])
        # **Stacked by MAGNITUDE, from the baseline up.** A short cannot be a
        # segment of a stack any more than it can be a sector of a circle, so
        # its magnitude is drawn and its sign is carried by the table and the
        # tooltip. Stacking the signed value instead would put a hedge below
        # the axis and make the column total read as the net rather than as
        # the book.
        offset = 0.0
        total = math.fsum(
            abs(float(weights.get(str(a.get("ticker")), 0.0) or 0.0))
            for a in assets
        ) + abs(float(column.get("cash") or 0.0))
        if total <= 0.0:
            continue
        for a in assets:
            ticker = str(a.get("ticker") or "")
            raw = weights.get(ticker)
            if raw is None:
                continue
            value = abs(float(raw))
            if value <= 0.0:
                continue
            share = value / total
            height = share * plot_h
            y = TR_PAD_T + plot_h - offset - height
            tone = str(a.get("tone") or "")
            style = f' style="--band:{esc(tone)}"' if tone else ""
            bands.append(
                f'<rect class="tr-band"{style} x="{x:.2f}" y="{y:.2f}" '
                f'width="{bar:.2f}" height="{height:.3f}">'
                f"<title>{esc(ticker)} \u2014 portfolio "
                f"{esc(str(column['number']))}, "
                f"{esc(d.pct(float(raw)))}</title></rect>"
            )
            offset += height
        cash = abs(float(column.get("cash") or 0.0))
        if cash > 0.0 and cash * plot_h / total >= 0.5:
            height = cash / total * plot_h
            y = TR_PAD_T + plot_h - offset - height
            bands.append(
                f'<rect class="tr-band tr-cash" x="{x:.2f}" y="{y:.2f}" '
                f'width="{bar:.2f}" height="{height:.3f}">'
                f"<title>Cash \u2014 portfolio {esc(str(column['number']))}, "
                f"{esc(d.pct(cash))}</title></rect>"
            )

    first, last = usable[0], usable[-1]
    tick_y = TRANS_H - TR_PAD_B + 20.0
    axis = (
        f'<text class="sc-tick sc-tick-x" x="{pad_l:.1f}" '
        f'y="{tick_y:.1f}" text-anchor="start">'
        f"Lower risk \u00b7 #{esc(str(first['number']))}</text>"
        f'<text class="sc-tick sc-tick-x" x="{TRANS_W - TR_PAD_R:.1f}" '
        f'y="{tick_y:.1f}" text-anchor="end">'
        f"Higher risk \u00b7 #{esc(str(last['number']))}</text>"
        # **The end labels say which way, and the title says what.** A
        # reader who arrives at this figure cold learns from `Lower risk`
        # and `Higher risk` that the chart runs calm to aggressive, and
        # nothing at all about what one column is -- which is the
        # question the summary table below answers in words and the
        # picture did not.
        f'<text class="sc-axis sc-axis-x" '
        f'x="{pad_l + plot_w / 2.0:.1f}" y="{TRANS_H - 12:.1f}" '
        f'text-anchor="middle">'
        f"{esc(TRANSITION_X_AXIS)}</text>"
    )
    # **The axis is a share of GROSS exposure, and says so.** Each column is
    # normalised by the sum of the magnitudes plus cash, because a short cannot
    # be a segment of a stack any more than it can be a sector of a circle. For
    # a long-only book gross is one and the two readings coincide; where shorts
    # are permitted they do not, and an axis labelled "weight" would show a
    # 30% holding as 23% with nothing to explain it.
    scale = "".join(
        f'<text class="sc-tick sc-tick-y" x="{pad_l - 10:.1f}" '
        f'y="{TR_PAD_T + plot_h * (1.0 - frac):.2f}" text-anchor="end" '
        f'dominant-baseline="middle">{esc(label)}</text>'
        for frac, label in zip(TR_TICKS, tick_labels)
    ) + (
        # Centred on the PLOT, not on the drawing. They were the same
        # number only by accident of the old pads, and the title now sits
        # beside the band it names rather than below it.
        f'<text class="sc-axis sc-axis-y" transform="translate'
        f'({Y_TITLE_X:.0f},{TR_PAD_T + plot_h / 2.0:.0f}) rotate(-90)" '
        f'text-anchor="middle">'
        f"{esc(TRANSITION_Y_AXIS)}</text>"
    )

    note = ""
    if total_requested and len(usable) < total_requested:
        note = (
            f"Drawn from the {len(usable)} of {total_requested} frontier "
            "portfolios that could be solved. A target that could not be "
            "solved leaves a gap rather than being spanned."
        )

    return (
        f'<figure class="tr" id="{esc(id)}">'
        f'<svg class="tr-svg" viewBox="0 0 {TRANS_W:.0f} {TRANS_H:.0f}" '
        'preserveAspectRatio="xMidYMid meet" aria-hidden="true" focusable="false">'
        + scale
        + "".join(bands)
        + axis
        + "</svg>"
        # **The basis is always in the caption, caption or no caption.**
        # The SVG is `aria-hidden` and both axis titles vanish below
        # 760px, so this is the only place the gross denominator and the
        # ordering reach a reader who is not looking at the picture.
        + (
            '<figcaption class="hint">'
            + (f"{esc(caption)} " if caption else "")
            + esc(TRANSITION_BASIS)
            + (f" {esc(note)}" if note else "")
            + "</figcaption>"
        )
        + "</figure>"
    )


FRONTIER_SHAPES: dict[str, str] = {
    "provided": "square",
    "proposed": "diamond",
    "min_variance": "triangle",
    "max_sharpe": "cross",
}


def _fr_mark(shape: str, x: float, y: float, size: float = 9.0) -> str:
    """One marker glyph, centred on (x, y)."""
    h = size / 2.0
    if shape == "square":
        return (
            f'<rect x="{x - h:.2f}" y="{y - h:.2f}" width="{size:.2f}" '
            f'height="{size:.2f}"></rect>'
        )
    if shape == "diamond":
        return (
            f'<polygon points="{x:.2f},{y - h:.2f} {x + h:.2f},{y:.2f} '
            f'{x:.2f},{y + h:.2f} {x - h:.2f},{y:.2f}"></polygon>'
        )
    if shape == "triangle":
        return (
            f'<polygon points="{x:.2f},{y - h:.2f} {x + h:.2f},{y + h:.2f} '
            f'{x - h:.2f},{y + h:.2f}"></polygon>'
        )
    if shape == "cross":
        return (
            f'<path d="M{x - h:.2f},{y - h:.2f} L{x + h:.2f},{y + h:.2f} '
            f'M{x + h:.2f},{y - h:.2f} L{x - h:.2f},{y + h:.2f}"></path>'
        )
    return f'<circle cx="{x:.2f}" cy="{y:.2f}" r="{h:.2f}"></circle>'


def frontier_chart(
    points: Sequence[Mapping[str, Any]],
    markers: Sequence[Mapping[str, Any]],
    *,
    id: str,
    caption: str = "",
    window_text: str = "",
    securities: Sequence[Mapping[str, Any]] = (),
    point_notes: Sequence[str] = (),
    points_elsewhere: str = "",
) -> str:
    """Expected return against volatility, with the named portfolios on it.

    **The table is the authoritative reading and the SVG is `aria-hidden`.**
    The same arrangement `line_chart`, `donut_chart` and `scatter_chart` use.
    It is not a fallback: every drawn point and every marker appears in it with
    its figures, and so does every point that could NOT be solved -- a gap in
    the curve is a row saying why, rather than a curve that quietly closes over
    it.

    Nothing is clipped. `_sc_axis` bounds contain the data by construction, and
    the volatility axis starts at the origin because a volatility cannot be
    negative and the distance from zero is the thing being read.

    RC16 Part 6 adds three optional arguments, all of them inert for the
    callers that predate them:

    `securities` plots one dot per eligible holding at its OWN expected return
    and volatility -- the same two assumptions the assets table prints, read
    off the same vector and the same matrix diagonal. The dots widen the axes,
    which is correct and is the point: a single security is usually far more
    volatile than any portfolio of them, and compressing the chart to hide that
    would be the visual manipulation the frontier exists to avoid. Each one
    wears its canonical colour, and **colour is never its only carrier** -- the
    ticker is in the dot's own tooltip and in the table.

    `point_notes` is one hover sentence per requested target, aligned with
    `points`. The caller builds it, because it is the caller that knows the
    portfolio numbering and the weights; this function will not compute a
    figure to put in a tooltip.

    `points_elsewhere` suppresses the hundred frontier rows from THIS table and
    says where they are instead. Without it a page carrying both this chart and
    a full hundred-portfolio table would state every weight twice, and two
    tables of the same numbers is how they come to disagree. The markers and
    the security dots are still listed here in full, because nothing else on
    the page lists them.

    No animation and no transition, so there is nothing for a reduced-motion
    preference to suppress.
    """
    drawn = [
        p
        for p in points
        if p.get("volatility") is not None and p.get("expected_return") is not None
    ]
    shown = [
        m
        for m in markers
        if m.get("volatility") is not None and m.get("expected_return") is not None
    ]
    if len(drawn) < 2:
        return ""

    dots = [
        q
        for q in securities
        if q.get("volatility") is not None
        and q.get("expected_return") is not None
    ]

    # **EVERY plotted mark widens the axes.** A dot drawn outside the bounds
    # would be clipped to the frame and land on a coordinate it does not have,
    # which is worse than not drawing it: a clipped mark is indistinguishable
    # from a real one sitting at the edge.
    xs = (
        [float(p["volatility"]) for p in drawn]
        + [float(m["volatility"]) for m in shown]
        + [float(q["volatility"]) for q in dots]
    )
    ys = (
        [float(p["expected_return"]) for p in drawn]
        + [float(m["expected_return"]) for m in shown]
        + [float(q["expected_return"]) for q in dots]
    )
    x_lo, x_hi, x_ticks = _sc_axis(
        min(xs), max(xs), target=SC_X_TICKS, include_zero=True
    )
    y_lo, y_hi, y_ticks = _sc_axis(
        min(ys), max(ys), target=SC_Y_TICKS, include_zero=True
    )
    if x_hi - x_lo < 1e-12 or y_hi - y_lo < 1e-12:
        return ""

    plot_w = SCATTER_W - SC_PAD_L - SC_PAD_R
    plot_h = SCATTER_H - SC_PAD_T - SC_PAD_B

    def px(v: float) -> float:
        return SC_PAD_L + (v - x_lo) / (x_hi - x_lo) * plot_w

    def py(v: float) -> float:
        return SC_PAD_T + (1.0 - (v - y_lo) / (y_hi - y_lo)) * plot_h

    grid = []
    for value in y_ticks:
        y = py(value)
        cls = "sc-zero" if value == 0.0 else "sc-grid"
        grid.append(
            f'<line class="{cls}" x1="{SC_PAD_L:.1f}" y1="{y:.2f}" '
            f'x2="{SCATTER_W - SC_PAD_R:.1f}" y2="{y:.2f}"></line>'
        )
        grid.append(
            f'<text class="sc-tick sc-tick-y" x="{SC_PAD_L - 10:.1f}" y="{y:.2f}" '
            f'text-anchor="end" dominant-baseline="middle">'
            f"{esc(d.signed_pct(value, 0))}</text>"
        )
    for value in x_ticks:
        x = px(value)
        grid.append(
            f'<line class="sc-grid" x1="{x:.2f}" y1="{SC_PAD_T:.1f}" '
            f'x2="{x:.2f}" y2="{SCATTER_H - SC_PAD_B:.1f}"></line>'
        )
        grid.append(
            f'<text class="sc-tick sc-tick-x" x="{x:.2f}" '
            f'y="{SCATTER_H - SC_PAD_B + 20:.1f}" text-anchor="middle">'
            f"{esc(d.pct(value, 0))}</text>"
        )

    curve = " ".join(
        f"{px(float(p['volatility'])):.2f},{py(float(p['expected_return'])):.2f}"
        for p in drawn
    )

    # One small circle per SOLVED point, carrying its own hover text. The
    # polyline above is the shape; these are what a pointer can land on, and
    # what makes a frontier portfolio inspectable without client-side code.
    #
    # `notes` is indexed by the point's position in `points` -- the REQUESTED
    # list -- not by its position among the solved ones, so an unsolved target
    # does not shift every later tooltip onto the wrong portfolio.
    notes = list(point_notes)
    vertices = []
    for i, p in enumerate(points):
        if (
            p.get("volatility") is None
            or p.get("expected_return") is None
        ):
            continue
        note = notes[i] if i < len(notes) else ""
        if not note:
            # **No note, no vertex.** `.fr-vertex` carries `cursor: help`,
            # which promises a tooltip -- so drawing one for a caller that
            # passed no `point_notes` put a help cursor on a mark that answers
            # nothing. The Proposal view is exactly that caller, which is why
            # the claim that these arguments are inert for it has to be true
            # rather than nearly true.
            continue
        vertices.append(
            '<circle class="fr-vertex" '
            f'cx="{px(float(p["volatility"])):.2f}" '
            f'cy="{py(float(p["expected_return"])):.2f}" r="4.5">'
            f"<title>{esc(note)}</title></circle>"
        )

    # Security dots. Drawn UNDER the curve in document order so a frontier
    # vertex is never hidden behind a holding, and each carries its ticker in
    # its own tooltip because a colour alone identifies nothing.
    # **The ticker is drawn beside the dot**, not only in its tooltip. A
    # tooltip is a mouse affordance, so without a label a sighted keyboard or
    # touch reader identified a security by its hue alone -- and three of the
    # ten validated hues sit below 3:1 against the surface, which the palette
    # is allowed to do precisely because every mark is also labelled. Placed
    # by `_sc_labels`, the same greedy largest-first rule the risk scatter
    # uses, so labels that would collide are dropped rather than overlaid. A
    # dropped LABEL never drops its dot, and the table below carries every one.
    placed = [
        (
            px(float(q["volatility"])),
            py(float(q["expected_return"])),
            0.0,
            str(q.get("ticker") or ""),
        )
        for q in dots
    ]
    labelled = _sc_labels(placed)
    dot_marks = []
    for q, (dx, dy, _r, ticker) in zip(dots, placed):
        tone = str(q.get("tone") or "")
        style = f' style="--dot:{esc(tone)}"' if tone else ""
        label = (
            f'<text class="fr-dot-label" x="{dx + 10.0:.2f}" '
            f'y="{dy + 4.0:.2f}">{esc(ticker)}</text>'
            if ticker in labelled
            else ""
        )
        dot_marks.append(
            f'<g class="fr-dot"{style}>'
            f'<circle cx="{dx:.2f}" cy="{dy:.2f}" r="6.5">'
            f"<title>{esc(str(q.get('note') or ticker))}</title>"
            f"</circle>{label}</g>"
        )

    glyphs = "".join(
        f'<g class="fr-mark fr-{esc(str(m.get("key") or "other"))}">'
        + _fr_mark(
            FRONTIER_SHAPES.get(str(m.get("key") or ""), "circle"),
            px(float(m["volatility"])),
            py(float(m["expected_return"])),
        )
        + "</g>"
        for m in shown
    )

    svg = (
        f'<svg class="fr-svg" viewBox="0 0 {SCATTER_W:.0f} {SCATTER_H:.0f}" '
        f'preserveAspectRatio="xMidYMid meet" aria-hidden="true" focusable="false">'
        + "".join(grid)
        + "".join(dot_marks)
        + f'<polyline class="fr-curve" points="{curve}"></polyline>'
        + "".join(vertices)
        + glyphs
        + f'<text class="sc-axis sc-axis-x" x="{SCATTER_W / 2:.0f}" '
        f'y="{SCATTER_H - 12:.0f}" text-anchor="middle">'
        "Annualized volatility (%)</text>"
        + f'<text class="sc-axis sc-axis-y" transform="translate(16,'
        f'{SCATTER_H / 2:.0f}) rotate(-90)" text-anchor="middle">'
        "Expected annual return (%)</text>"
        "</svg>"
    )

    def swatch(key: str) -> str:
        """The legend glyph, drawn by the SAME function as the plot's.

        It used to be a CSS box with a `rotate` for the diamond and a
        `clip-path` for the triangle -- which meant Maximum Sharpe, whose plot
        glyph is a cross, showed a plain square in the legend. A legend that
        does not match the plot is worse than none, so both come from
        `_fr_mark` and cannot drift. Also survives forced-colors mode, where a
        `background` swatch can render as Canvas and disappear.
        """
        return (
            f'<svg class="fr-swatch fr-{esc(key)}" viewBox="0 0 14 14" '
            'width="12" height="12" aria-hidden="true" focusable="false">'
            + _fr_mark(FRONTIER_SHAPES.get(key, "circle"), 7.0, 7.0, 10.0)
            + "</svg>"
        )

    legend = "".join(
        '<li class="fr-key">'
        + swatch(str(m.get("key") or ""))
        + esc(str(m.get("label") or ""))
        + (
            f' <span class="fr-outside">{esc(str(m.get("note")))}</span>'
            if m.get("note")
            else ""
        )
        + "</li>"
        for m in shown
    )

    # EVERY marker and EVERY point, including the ones that did not solve. A
    # frontier with a gap says so here; the curve above simply has no vertex
    # there, which on its own is indistinguishable from a curve that is short.
    rows = []
    # EVERY marker, including one with no figures. `shown` is the subset that
    # can be PLOTTED; a marker whose value is missing still has to appear here
    # saying so, or it vanishes from the chart and from its own accessible
    # equivalent at once, with nothing anywhere to say it was asked for.
    for m in markers:
        plottable = (
            m.get("volatility") is not None
            and m.get("expected_return") is not None
        )
        if m.get("note"):
            note = str(m["note"])
        elif not plottable:
            note = "Not available for this analysis"
        elif m.get("key") in ("provided", "proposed"):
            # NEVER "On the frontier" for these two. The provided book is
            # rarely on it and the proposed one is only on it when the
            # objective is mean-variance -- a CVaR or growth answer sits
            # wherever its own objective put it, which is the comparison the
            # chart exists to show.
            note = "Within the limits" if m.get("inside", True) else "Outside the limits"
        else:
            note = "On the frontier"
        rows.append(
            '<tr><th scope="row">'
            + esc(str(m.get("label") or ""))
            + "</th>"
            + (
                '<td class="num">'
                + d.pct(m.get("volatility"))
                + '</td><td class="num">'
                + d.signed_pct(m.get("expected_return"))
                + "</td>"
                if plottable
                else f'<td>{d.absent("Not available")}</td>'
                f'<td>{d.absent("Not available")}</td>'
            )
            + "<td>"
            + esc(note)
            + "</td></tr>"
        )
    for q in dots:
        # **Every security dot gets a row.** The dots are the one mark on this
        # chart whose identity is carried by colour, so the table is not a
        # convenience for them -- it is the only reading a person who cannot
        # separate two hues has. "Individual security" rather than a blank
        # note, because a bare row beside the frontier rows would read as a
        # claim that a single holding is an efficient portfolio.
        rows.append(
            '<tr><th scope="row">'
            + esc(str(q.get("ticker") or ""))
            + '</th><td class="num">'
            + d.pct(q.get("volatility"))
            + '</td><td class="num">'
            + d.signed_pct(q.get("expected_return"))
            + "</td><td>Individual security, not a portfolio</td></tr>"
        )

    if points_elsewhere:
        # The hundred rows live in their own section. Said here, in the table
        # itself, because a reader who reaches this table and finds no frontier
        # portfolios in it must not conclude there are none -- and said as a
        # LINK, because the destination is two sections further down and
        # "below" is not a route for somebody navigating by keyboard.
        rows.append(
            '<tr><th scope="row">Efficient frontier portfolios</th>'
            f'<td colspan="3"><a href="#fl-portfolios">'
            f"{esc(points_elsewhere)}</a></td></tr>"
        )
    for i, point in enumerate(points, start=1):
        if points_elsewhere:
            break
        # Named by its TARGET, so a reader can locate a gap in the curve
        # rather than being told that an unnumbered point is missing.
        target = point.get("target")
        named = (
            f"Frontier point {i} (target {d.signed_pct(target)})"
            if target is not None
            else f"Frontier point {i}"
        )
        head = f'<tr><th scope="row">{esc(named)}</th>'
        if point.get("status") == "ok":
            body = (
                '<td class="num">'
                + d.pct(point.get("volatility"))
                + '</td><td class="num">'
                + d.signed_pct(point.get("expected_return"))
                + "</td><td>Efficient</td>"
            )
        else:
            absent = d.absent("No solution")
            body = (
                f"<td>{absent}</td><td>{absent}</td><td>"
                + esc(str(point.get("message") or "Could not be solved"))
                + "</td>"
            )
        rows.append(head + body + "</tr>")

    # The wrapper scrolls on a narrow viewport, so it is a focusable region --
    # without `tabindex` a keyboard-only reader cannot scroll it in several
    # browsers, and the table is the authoritative reading of this figure.
    #
    # The headings carry their BASIS. "(annual)" appeared only in the SVG axis
    # titles, which are `aria-hidden`, so the accessible equivalent was the one
    # reading that did not say what unit it was in.
    table = (
        '<div class="fr-table" tabindex="0" role="region" '
        'aria-label="Efficient frontier data"><table class="grid">'
        f"<caption>{esc(caption or 'Efficient frontier')}"
        + (f" \u2014 {esc(window_text)}" if window_text else "")
        + '</caption><thead><tr><th scope="col">Portfolio</th>'
        '<th scope="col">Volatility (annual)</th>'
        '<th scope="col">Expected return (annual)</th>'
        '<th scope="col">Note</th></tr></thead><tbody>'
        + "".join(rows)
        + "</tbody></table></div>"
    )

    return (
        f'<figure class="fr" id="{esc(id)}">'
        + svg
        + (f'<ul class="fr-legend">{legend}</ul>' if legend else "")
        + table
        + "</figure>"
    )


# ============================================================ RC16 Part 8
#
# Grouped bars, for Annual Asset Returns. A fifth primitive rather than a
# caller of `line_chart`: a line chart's x axis is a session index and its
# marks are a path, and an annual return is a magnitude against a CATEGORY
# with a meaningful zero. Forcing one through the other would have meant
# inventing a time axis for a bar chart.

#: The bar plot's own box. Shorter than the scatter because a category axis
#: reads left to right and does not need vertical room for a cumulative range.
BAR_W = 1000.0
BAR_H = 360.0
BR_PAD_L = 86.0
BR_PAD_R = 18.0
BR_PAD_T = 16.0
BR_PAD_B = 68.0

#: Gap between one category's group of bars and the next, as a share of the
#: slot, and between bars inside a group.
BR_GROUP_GAP = 0.34
BR_BAR_GAP = 2.0

#: Past this many categories the tick labels are rotated rather than dropped.
#: A label nobody can read is better than a category nobody can name.
BR_ROTATE_AT = 9


def grouped_bar_chart(
    groups: Sequence[Mapping[str, Any]],
    series: Sequence[Mapping[str, Any]],
    *,
    title: str,
    caption: str = "",
    unit: str = DEFAULT_UNIT,
    id: str = "bars",
    note: str = "",
    y_title: str = "",
    x_title: str = "",
) -> str:
    """Bars grouped by category, with an absence that is not a zero.

    `groups` are the categories -- for Part 8 the securities -- each
    `{"key", "label", "tone"}`. `series` are the bars within each group, each
    `{"key", "label", "values": {group_key: float | None}}`.

    **A missing value draws NO BAR.** Not a zero-height one, which sits
    exactly on the axis and reads as a year the security went nowhere --
    indistinguishable from a real 0.00% and wrong in the one way a reader
    cannot detect. The category keeps its slot, its label and a marked
    absence, and the table below says why.

    **Colour belongs to the category, not to the bar's position.** A security
    keeps the tone `ramos.palette` gave it, so a ticker is the same colour
    here as on the Part 6 asset dots and transition map. Identity never rests
    on it: every bar is labelled in the table, and the groups are named on the
    axis.

    The figure is `aria-hidden`; the table underneath is the accessible
    reading, which is the pattern the chord diagram and the donut already use.
    """
    cats = [g for g in groups if g.get("key")]
    fmt = unit_formatter(unit)
    if not cats or not series:
        return d.callout(f"<p>{esc(note or 'Nothing to chart.')}</p>", icon_name="info")

    values: list[float] = []
    for item in series:
        for cat in cats:
            v = (item.get("values") or {}).get(cat["key"])
            if v is not None and math.isfinite(float(v)):
                values.append(float(v))
    if not values:
        return d.callout(
            f"<p>{esc(note or 'No measured return for this period.')}</p>",
            icon_name="info",
        )

    # **Zero is always on the axis.** A bar chart of returns whose range runs
    # 4% to 9% and omits the baseline exaggerates every difference on it, and
    # a negative year has nowhere to go.
    low = min(0.0, min(values))
    high = max(0.0, max(values))
    if low == high:
        low, high = low - 0.01, high + 0.01
    ticks = _nice_ticks(low, high)
    axis_low, axis_high = min(ticks[0], low), max(ticks[-1], high)
    span = axis_high - axis_low or 1.0

    plot_w = BAR_W - BR_PAD_L - BR_PAD_R
    plot_h = BAR_H - BR_PAD_T - BR_PAD_B

    def y_of(value: float) -> float:
        return BR_PAD_T + (axis_high - value) / span * plot_h

    zero_y = y_of(0.0)
    slot = plot_w / len(cats)
    inner = slot * (1.0 - BR_GROUP_GAP)
    bar_w = max(3.0, (inner - BR_BAR_GAP * (len(series) - 1)) / len(series))

    gridlines = "".join(
        f'<line class="lc-grid" x1="{BR_PAD_L:.1f}" y1="{y_of(t):.2f}" '
        f'x2="{BR_PAD_L + plot_w:.1f}" y2="{y_of(t):.2f}"></line>'
        f'<text class="lc-ylab" x="{BR_PAD_L - 8:.1f}" y="{y_of(t) + 4:.2f}" '
        f'text-anchor="end">{esc(fmt(t))}</text>'
        for t in ticks
    )

    bars: list[str] = []
    labels: list[str] = []
    rotate = len(cats) > BR_ROTATE_AT
    for index, cat in enumerate(cats):
        left = BR_PAD_L + index * slot + (slot - inner) / 2.0
        centre = BR_PAD_L + index * slot + slot / 2.0
        tone = cat.get("tone") or palette.NEUTRAL_TONE
        drawn = 0
        for position, item in enumerate(series):
            raw = (item.get("values") or {}).get(cat["key"])
            if raw is None or not math.isfinite(float(raw)):
                continue
            value = float(raw)
            x = left + position * (bar_w + BR_BAR_GAP)
            top = y_of(max(value, 0.0))
            height = abs(y_of(value) - zero_y)
            bars.append(
                f'<rect class="br-bar" x="{x:.2f}" y="{top:.2f}" '
                f'width="{bar_w:.2f}" height="{max(height, 1.0):.2f}" '
                f'fill="{esc(str(tone))}" rx="2"></rect>'
            )
            drawn += 1
        if not drawn:
            # The slot is kept and marked. A category that simply vanished
            # would read as a security nobody asked about.
            bars.append(
                f'<text class="br-absent" x="{centre:.2f}" '
                f'y="{zero_y - 6:.2f}" text-anchor="middle">n/a</text>'
            )
        # **The AXIS gets the short form, the table gets the name.**
        # A 24-character fund name centred in a 110-unit slot overlaps its
        # neighbours, and rotated -40 degrees it descends further than
        # `BR_PAD_B` and paints over the legend, because `.br-svg` is
        # `overflow: visible`. The legend and the table below both carry the
        # full name, so nothing is lost by putting the ticker on the axis.
        label = esc(str(cat.get("short") or cat.get("label") or cat["key"]))
        if rotate:
            labels.append(
                f'<text class="lc-xlab" x="{centre:.2f}" y="{BR_PAD_T + plot_h + 14:.1f}" '
                f'text-anchor="end" transform="rotate(-40 {centre:.2f} '
                f'{BR_PAD_T + plot_h + 14:.1f})">{label}</text>'
            )
        else:
            labels.append(
                f'<text class="lc-xlab" x="{centre:.2f}" '
                f'y="{BR_PAD_T + plot_h + 18:.1f}" text-anchor="middle">{label}</text>'
            )

    legend = "".join(
        f'<span class="lc-key"><span class="br-swatch" '
        f'style="background:{esc(str(c.get("tone") or palette.NEUTRAL_TONE))}" '
        f'aria-hidden="true"></span>'
        f'<span class="lc-name">{esc(str(c.get("label") or c["key"]))}</span></span>'
        for c in cats
    )

    head = "<tr><th scope=\"col\">Asset</th>" + "".join(
        f'<th scope="col" class="num">{esc(str(s.get("label") or s.get("key")))}</th>'
        for s in series
    ) + "</tr>"
    body = ""
    for cat in cats:
        cells = ""
        for item in series:
            raw = (item.get("values") or {}).get(cat["key"])
            why = (item.get("missing") or {}).get(cat["key"], "")
            if raw is None or not math.isfinite(float(raw)):
                cells += f'<td class="num">{d.absent(why or "Not measured.")}</td>'
            else:
                cells += f'<td class="num">{esc(fmt(float(raw)))}</td>'
        body += (
            f'<tr><th scope="row">{esc(str(cat.get("label") or cat["key"]))}</th>'
            f"{cells}</tr>"
        )

    return (
        f'<figure class="br-fig" id="{esc(id)}">'
        f'<svg class="br-svg" viewBox="0 0 {BAR_W:.0f} {BAR_H:.0f}" '
        f'role="img" aria-hidden="true" focusable="false">'
        f"{gridlines}"
        f'<line class="br-zero" x1="{BR_PAD_L:.1f}" y1="{zero_y:.2f}" '
        f'x2="{BR_PAD_L + plot_w:.1f}" y2="{zero_y:.2f}"></line>'
        f'<g class="br-bars">{"".join(bars)}</g>'
        f'<g class="br-xlabs">{"".join(labels)}</g>'
        # The axis titles, on the same terms as the line chart's: inside the
        # `aria-hidden` SVG, with the table below as the accessible reading.
        # Its first column header is `Asset`, which is the same thing the x
        # title calls `Security` -- recorded rather than silently different.
        + (
            f'<text class="lc-axis lc-axis-y" transform="translate(20,'
            f'{BR_PAD_T + plot_h / 2:.1f}) rotate(-90)" text-anchor="middle">'
            f"{esc(y_title)}</text>"
            if y_title
            else ""
        )
        + (
            f'<text class="lc-axis lc-axis-x" x="{BR_PAD_L + plot_w / 2:.1f}" '
            f'y="{BAR_H - 10:.1f}" text-anchor="middle">{esc(x_title)}</text>'
            if x_title
            else ""
        )
        + "</svg>"
        f'<div class="lc-legend br-legend" aria-hidden="true">{legend}</div>'
        + (f'<p class="hint">{esc(note)}</p>' if note else "")
        + d.table(head, body, caption=caption or title)
        + "</figure>"
    )
