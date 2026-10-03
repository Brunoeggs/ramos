"""What one optimisation looks like: two rings, one table, and its caveats.

Kept beside `api/optimizer.py` rather than inside it for the reason `funds_ui`
exists -- the route is about reading a form and refusing bad input, and this is
about drawing an answer, and the two grow at different rates. Parts 5 to 8 add
the growth chart, the annual bars and the trailing returns to *this* file,
against the same `OptimizationComparison` the table already reads.

Presentation only. Nothing here computes a weight, a return or a ratio: every
figure arrives on a `PortfolioPerformanceSummary` as a `Metric` that already
knows whether it has a value and why not, and every arc arrives on a
`PortfolioAllocation` that has already decided what can honestly be drawn.

**The ring is never the only carrier of an allocation.** Three of the eight
series colours sit below 3:1 against the light surface, which the palette is
allowed to do precisely because each slice is also a labelled legend row with
its own percentage, and because the table beneath repeats all of it with no
colour at all. A reader who cannot see the ring loses nothing but the ring.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from ramos.api import charts
from ramos.api import design as d
from ramos.optimize.engine import non_convergence_note
from ramos.api.design import esc
from ramos.optimize.allocation import PortfolioAllocation
from ramos.optimize.comparison import OptimizationComparison, PortfolioPerformanceSummary

#: The rows, in the order the firm reads them. `kind` picks the formatter, which
#: is the one thing a metrics table gets wrong by default: a ratio printed as a
#: percentage is off by a factor of a hundred and looks entirely plausible.
ROWS: tuple[tuple[str, str, str], ...] = (
    ("start_balance", "Start Balance", "money"),
    ("end_balance", "End Balance", "money"),
    ("cagr", "Annualized Return (CAGR)", "pct"),
    ("expected_return", "Expected Return", "pct"),
    ("volatility", "Standard Deviation", "pct"),
    ("best_year", "Best Year", "year"),
    ("worst_year", "Worst Year", "year"),
    ("maximum_drawdown", "Maximum Drawdown", "pct"),
    ("sharpe_ex_ante", "Sharpe Ratio (ex-ante)", "ratio"),
    ("sharpe_ex_post", "Sharpe Ratio (ex-post)", "ratio"),
    ("sortino", "Sortino Ratio", "ratio"),
)

#: One sentence per row, shown as the row label's own description. A metrics
#: table whose rows cannot be told apart is a table that gets misread: ex-ante
#: and ex-post Sharpe are different questions, and a reader is entitled to know
#: which one they are looking at without leaving the page.
MEANS: dict[str, str] = {
    "start_balance": (
        "A presentation figure, the same for both columns. Not this model's "
        "value."
    ),
    "end_balance": "What that starting balance becomes over the analysis window.",
    "cagr": "The realized geometric annual growth of the wealth path.",
    "expected_return": (
        "Ex ante. The optimiser's own input: this window's annualized arithmetic "
        "mean, at these weights."
    ),
    "volatility": "Ex ante. The annualized volatility implied by the covariance.",
    "best_year": "The best calendar year in the window.",
    "worst_year": "The worst calendar year in the window.",
    "maximum_drawdown": "The deepest fall from a previous peak of the wealth path.",
    "sharpe_ex_ante": (
        "The ratio the optimiser maximises: expected excess return over implied "
        "volatility."
    ),
    "sharpe_ex_post": "The same ratio, measured on what the weights actually did.",
    "sortino": "Realized excess return over downside deviation.",
}


def _cell(summary: PortfolioPerformanceSummary, key: str, kind: str) -> str:
    """One figure, formatted for what it is, or a stated absence."""
    if key == "start_balance":
        return f'<td class="num">{d.money(summary.start_balance)}</td>'

    if kind == "year":
        reading = getattr(summary, key)
        if reading.value is None:
            return f'<td class="num">{d.absent("No complete calendar year in this window.")}</td>'
        mark = (
            ' <span class="chip bare">partial</span>' if not reading.complete else ""
        )
        return (
            f'<td class="num">{d.pct(reading.value)}'
            f'<span class="u-sub"> {esc(reading.label)}</span>{mark}</td>'
        )

    metric = getattr(summary, key)
    if metric.value is None:
        return f'<td class="num">{d.absent(metric.note)}</td>'
    if kind == "money":
        return f'<td class="num">{d.money(metric.value)}</td>'
    if kind == "ratio":
        return f'<td class="num">{d.ratio(metric.value)}</td>'
    return f'<td class="num">{d.pct(metric.value)}</td>'


def performance_summary(comparison: OptimizationComparison) -> str:
    """The table. One row per metric, one column per portfolio."""
    columns = comparison.columns
    head = "".join(f"<th scope=\"col\" class=\"num\">{esc(c.label)}</th>" for c in columns)
    body = ""
    for key, label, kind in ROWS:
        cells = "".join(_cell(c, key, kind) for c in columns)
        body += (
            "<tr>"
            f'<th scope="row">{esc(label)}'
            f'<span class="hint">{esc(MEANS.get(key, ""))}</span></th>'
            f"{cells}</tr>"
        )
    return (
        '<div class="table-wrap"><table class="grid perf-table">'
        f'<thead><tr><th scope="col">Metric</th>{head}</tr></thead>'
        f"<tbody>{body}</tbody></table></div>"
    )


def _ring(allocation: PortfolioAllocation) -> str:
    """One allocation: a ring when that is honest, a table when it is not."""
    if not allocation.available:
        return d.callout(
            f"<p><strong>{esc(allocation.label)}</strong> has no allocation to "
            "draw.</p>",
            icon_name="info",
        )

    if not allocation.drawable:
        rows = "".join(
            f'<tr><th scope="row">{esc(label)}</th>'
            f'<td class="num u-neg">{d.signed_pct(weight)}</td></tr>'
            for label, weight in allocation.negative
        )
        return d.callout(
            "<p><strong>A pie cannot represent this portfolio.</strong> It holds "
            "a short or an offsetting line, and a sector of a circle has no way "
            "to be negative. Taking the size of one would draw a hedge as a "
            "second long position, and dropping it would describe a portfolio "
            "nobody holds — so the allocation is listed instead.</p>"
            '<table class="grid">'
            '<thead><tr><th scope="col">Holding</th>'
            '<th scope="col" class="num">Weight</th></tr></thead>'
            f"<tbody>{rows}</tbody></table>",
            tone="warn",
            icon_name="alert",
        )

    return charts.donut_chart(
        allocation,
        label=f"{allocation.label} allocation by holding",
    )


def allocations(
    provided: PortfolioAllocation, optimized: PortfolioAllocation | None
) -> str:
    """Provided on the left, the selected method on the right.

    Two cards in a grid that becomes one column under 720px, so the rings stack
    rather than shrinking to a size where neither can be read.
    """
    cards = (
        f'<div class="alloc-card"><h3 class="alloc-head">{esc(provided.label)}</h3>'
        f"{_ring(provided)}</div>"
    )
    if optimized is not None:
        cards += (
            f'<div class="alloc-card"><h3 class="alloc-head">'
            f"{esc(optimized.label)}</h3>{_ring(optimized)}</div>"
        )
    return f'<div class="alloc-pair">{cards}</div>'


def weights_table(
    holdings: Sequence[tuple[str, float, float | None]],
    *,
    label: str,
    provided_cash: float = 0.0,
    optimized_cash: float | None = None,
) -> str:
    """Every holding in both portfolios, with no colour anywhere.

    **Reads the unfolded holdings, never the rings' slices.** A ring names eight
    securities and folds the rest, because a categorical palette stops being
    distinguishable past eight -- a presentation cap, and the right one. A table
    has no such limit, and the version of this that read `allocation.slices`
    inherited it: on a fifteen-holding book, seven holdings vanished into one
    "Other" row under a heading that said "every weight". If the optimiser
    emptied three of them, the reader saw a single net movement and could not
    learn which.

    Shorts are rows here too. They cannot be arcs -- a sector of a circle has no
    way to be negative -- so the ring withholds them, and this is the place they
    are actually readable. The whole claim that a reader who cannot see the ring
    loses nothing but the ring rests on this table, so it has to be complete.
    """
    rows = ""
    for ticker, provided, optimized in holdings:
        change = None if optimized is None else optimized - provided
        tone = "u-pos" if (change or 0) > 1e-9 else "u-neg" if (change or 0) < -1e-9 else ""
        rows += (
            f'<tr><th scope="row">{esc(ticker)}</th>'
            f'<td class="num">{d.pct(provided)}</td>'
        )
        if optimized is not None:
            rows += (
                f'<td class="num"><b>{d.pct(optimized)}</b></td>'
                f'<td class="num {tone}">{d.signed_pct(change)}</td>'
            )
        rows += "</tr>"

    # Cash is a line of the portfolio, not a rounding residue, and a book holding
    # some is a different book from one fully invested.
    rows += (
        f'<tr><th scope="row">Cash</th>'
        f'<td class="num">{d.pct(provided_cash)}</td>'
    )
    if optimized_cash is not None:
        rows += (
            f'<td class="num"><b>{d.pct(optimized_cash)}</b></td>'
            f'<td class="num">{d.signed_pct(optimized_cash - provided_cash)}</td>'
        )
    rows += "</tr>"

    head = '<th scope="col" class="num">Provided</th>'
    if any(o is not None for _, _, o in holdings) or optimized_cash is not None:
        head += (
            f'<th scope="col" class="num">{esc(label)}</th>'
            '<th scope="col" class="num">Change</th>'
        )
    return (
        '<div class="table-wrap"><table class="grid">'
        f'<thead><tr><th scope="col">Holding</th>{head}</tr></thead>'
        f"<tbody>{rows}</tbody></table></div>"
    )


#: The four conditions that get a compact status of their own, and the words
#: that status uses. Keyed on the `Diagnostic.code` the context already stamps,
#: never on the message text -- a reworded sentence must not silently drop a
#: disclosure back into the undifferentiated pile.
#:
#: Everything NOT named here still appears, under `Analysis notes`. Stated as a
#: recognised set rather than as a filter for the same reason
#: `READING_ONLY_DIAGNOSTICS` is stated as an exclusion: a diagnostic added
#: later is shown rather than swallowed.
CAVEAT_STATUS: dict[str, tuple[str, str]] = {
    # code -> (the chip's own words, tone)
    "benchmark_unavailable": ("Benchmark comparison unavailable", "warn"),
    "inflation_unavailable": ("Real return: N/A", "quiet"),
    "in_sample_comparison": ("In-sample optimization", "warn"),
}

#: The convergence status, which has no diagnostic code because it is not a
#: context reading -- it is a property of the solve, carried on the proposal as
#: `converged` and `iterations`.
CONVERGENCE_STATUS = (
    "Optimizer did not settle: this may not be the best allocation",
    "warn",
)

#: The severities that keep a warning TONE when they fall through to the general
#: notes block, and open it.
#:
#: **Keying the compact statuses on three known codes left `Diagnostic.severity`
#: unread**, which a reviewer caught: `basis_not_pinned_to_cutoff`, a
#: covariance-instability note and every future `critical` landed in one quiet,
#: collapsed block beside an `info` provenance line. The recognised set decides
#: which conditions get their own WORDS; severity decides how loudly the rest
#: are carried. A diagnostic added later is therefore warned about on its
#: severity rather than waiting for somebody to add it above.
LOUD_SEVERITIES = frozenset({"warning", "critical"})


def caveats(
    comparison: OptimizationComparison | None,
    extra: Sequence[Any] = (),
    *,
    proposal: Any = None,
    diagnostics: Sequence[Any] | None = None,
) -> str:
    """The sentences that travel with the numbers. **Compact, and expandable.**

    **What this replaced, and why it had to change.** Every caveat on this
    screen -- the benchmark that could not be aligned, the absent inflation
    series, the in-sample disclosure, a solver that stopped without settling --
    went into one highlighted `<ul>` at the top of a successful analysis. Four
    unrelated concepts under one warning icon, several hundred words, opening
    every normal run with a methodology essay. A reader learns to skip a block
    like that, and the thing they then skip is the in-sample disclosure, which
    is the single most important sentence on the page.

    So the severity and the detail are separated. Each recognised condition is
    one short status a reader can take in at a glance, and the methodology sits
    behind a native `<details>` they open when they want it.

    **Nothing is removed and nothing is softened.** Every message that was
    rendered before is still in the document, in full, in its own disclosure or
    in `Analysis notes`. A non-converged solve still says it is not optimal and
    is never relabelled; an absent benchmark still withholds every relative
    reading; `IN_SAMPLE_NOTE` is quoted verbatim.

    Deduplicated, because the same message arrives from the context and from the
    proposal and a warning shown twice teaches a reader to skip both.
    """
    # **One renderer, every Strategies surface.** The Assets tab is shown on a
    # REFUSAL, where there is no comparison at all, and it used to build its own
    # `d.callout` from the context's diagnostics -- so the one case where
    # figures appear without a proposal was also the one case whose caveats
    # looked different from every other tab's. `diagnostics` lets that caller
    # reach this function instead of keeping a second idiom alive.
    warnings: list[Any] = list(
        diagnostics
        if diagnostics is not None
        else (comparison.warnings if comparison is not None else ())
    )
    seen: set[str] = set()

    def fresh(message: Any) -> str:
        text = str(message or "").strip()
        if not text or text in seen:
            return ""
        seen.add(text)
        return text

    statuses: list[str] = []

    # --- the recognised conditions, by code, with their own words.
    for warning in warnings:
        status = CAVEAT_STATUS.get(getattr(warning, "code", ""))
        if status is None:
            continue
        text = fresh(getattr(warning, "message", ""))
        if not text:
            continue
        label, tone = status
        statuses.append(
            d.disclosure(
                label, f"<p>{esc(text)}</p>", cls=f"caveat caveat-{tone}"
            )
        )

    # --- the solve's own convergence, which is a flag rather than a code.
    #
    # Read from `proposal.converged`, and the message it suppresses is matched
    # by reconstructing the engine's own sentence through the one function that
    # writes it -- so the two cannot drift into showing this twice, or neither.
    if proposal is not None and getattr(proposal, "converged", True) is False:
        label, tone = CONVERGENCE_STATUS
        iterations = int(getattr(proposal, "iterations", 0) or 0)
        text = fresh(non_convergence_note(iterations))
        statuses.append(
            d.disclosure(
                label,
                "<p>" + esc(text or non_convergence_note(iterations)) + "</p>",
                cls=f"caveat caveat-{tone}",
                # **Open, and the summary says what it costs in plain words.**
                # The only sentence stating that the allocation "may not be the
                # best one available" is this body, and it sits above the Adopt
                # form -- so a reader who skips collapsed controls adopts a
                # result nothing told them was unsettled. "Convergence not
                # confirmed" is not a warning to anybody who is not a quant.
                # Every other caveat here is methodology a reader opens when
                # they want it; this one changes what they should do next.
                open_=True,
            )
        )

    # --- everything else, in one place, and carrying its own severity.
    rest = ""
    count = 0
    loud = False
    for warning in warnings:
        text = fresh(getattr(warning, "message", ""))
        if not text:
            continue
        count += 1
        loud = loud or str(getattr(warning, "severity", "")) in LOUD_SEVERITIES
        rest += f"<li>{esc(text)}</li>"
    for message in extra:
        text = fresh(message)
        if not text:
            continue
        count += 1
        # A proposal's warnings are plain strings with no severity of their own,
        # and the engine only ever puts one there when something narrowed the
        # answer. Treated as warnings rather than as notes, which fails towards
        # saying too much.
        loud = True
        rest += f"<li>{esc(text)}</li>"
    if rest:
        statuses.append(
            d.disclosure(
                (f"Analysis warnings ({count})" if loud else f"Analysis notes ({count})"),
                f"<ul>{rest}</ul>",
                cls="caveat caveat-warn" if loud else "caveat caveat-quiet",
            )
        )

    if not statuses:
        return ""
    # A LIST rather than `role="group"`: a group announces a name and nothing
    # else, while a list announces "3 items", which is what tells a screen-reader
    # user how many caveats there are and lets them skip the set.
    return (
        '<ul class="caveat-row" aria-label="Analysis caveats">'
        + "".join(f"<li>{item}</li>" for item in statuses)
        + "</ul>"
    )

# ====================================================== RC16 Part 5: the report
#
# Portfolio Growth, Annual Returns, Trailing Returns and the metrics table.
#
# **Presentation only, as the rest of this file is.** Every figure arrives on
# the `OptimizationComparison` as a `Metric` that already knows whether it has
# a value and why not, every wealth path is `summary.wealth` as
# `analytics.series.wealth_index` built it, and every calendar year is
# `summary.years` as `analytics.metrics.calendar_years` grouped it. Nothing
# here compounds a return or annualizes one.

#: The growth views. `normal` and `log` are two pictures of ONE wealth path --
#: `charts.line_chart` transforms the axis and leaves every value alone -- and
#: `real` is refused unless a genuine inflation series exists.
GROWTH_SCALES: tuple[tuple[str, str], ...] = (
    ("normal", "Normal"),
    ("log", "Logarithmic"),
    ("real", "Inflation Adjusted"),
)


def growth_chart(
    comparison: OptimizationComparison, *, scale: str = "normal"
) -> str:
    """Both portfolios' wealth paths, from one starting balance.

    The series is `summary.wealth`, which `optimize.comparison` built with
    `analytics.series.wealth_index` from the canonical `PortfolioSeries`. This
    reads it and hands it to the chart.

    **The unit is money, not percent.** A wealth index of 1.18 spelled as
    "118.00%" is the defect Part 4 shipped in the objective reading, one
    surface over; `charts.LINE_UNITS` carries the distinction and this names
    which one it wants.
    """
    columns = comparison.columns
    drawable = [c for c in columns if c.series is not None and c.wealth]
    if not drawable:
        return d.callout(
            "<p>There is no wealth path to draw for this window.</p>",
            icon_name="info",
        )

    # **`real` refuses UNCONDITIONALLY, and the flag is not the reason.**
    #
    # Guarding on `not comparison.inflation_available` alone is fail-open: the
    # day that flag becomes True, execution falls through to the ordinary
    # branch and draws the NOMINAL path with the Inflation Adjusted control
    # still current -- the exact false claim the refusal exists to prevent.
    # Nothing in this system deflates a series, so until something does, there
    # is no state in which this view can be drawn.
    if scale == "real":
        # **NOT a silent fall back to nominal.** A nominal path under a heading
        # saying "inflation adjusted" is not a missing feature, it is a false
        # claim that prices did not move.
        return d.callout(
            "<p><strong>Inflation-adjusted growth is unavailable.</strong> "
            + esc(
                comparison.inflation_note
                or "This system holds no consumer-price series, so a real "
                "return cannot be computed. The nominal path is shown under "
                "Normal and Logarithmic."
            )
            + "</p>",
            icon_name="info",
        )

    if scale == "log" and min(min(c.wealth) for c in drawable) <= 0.0:
        # A logarithm has no position for zero. Drawing linear instead while
        # the control still reads Logarithmic would be the same silent
        # substitution the inflation branch above refuses.
        return d.callout(
            "<p><strong>A logarithmic scale cannot be drawn for this "
            "window.</strong> One of these portfolios reaches a balance of "
            "zero, which has no position on a logarithmic axis. The Normal "
            "view shows the same path.</p>",
            icon_name="info",
        )

    # **One index set across every line, and it keeps each line's extremes.**
    #
    # `chart_indexes` is the sampler Part 2.5.1 built for exactly this: a plain
    # stride steps over a one-day dislocation, so the drawn trough disagrees
    # with the drawdown the table reports. Bucketed minima and maxima cannot
    # drop a global extreme.
    #
    # ONE set for both columns, not one each: the crosshair names a session and
    # reads every line at it, which is only meaningful if point k of each line
    # is the same day.
    from ramos.pipeline.analytics import chart_indexes

    assert drawable[0].series is not None
    sessions = len(drawable[0].series.days)
    keep = chart_indexes([list(c.wealth) for c in drawable], sessions)

    series = []
    for i, c in enumerate(drawable):
        assert c.series is not None
        days, wealth = c.series.days, c.wealth
        series.append(
            {
                "key": f"col{i}",
                "label": c.label,
                "is_reference": i == 0,
                "points": [
                    {"day": days[k].isoformat(), "value": wealth[k]}
                    for k in keep
                    if k < len(days) and k < len(wealth)
                ],
            }
        )

    start = drawable[0].start_balance
    return charts.line_chart(
        series,
        id="strategies-growth",
        label="Portfolio Growth",
        unit="money",
        measure="balance",
        # **The axis says what the number IS, and it is not a return.**
        #
        # This series is `wealth_index(returns, start=start_balance)` -- a
        # running BALANCE, not a cumulative return and not an index. The
        # chart shipped with no y title at all, so a reader met a column of
        # four- and five-figure numbers with nothing anywhere saying whether
        # they were currency, percent or a multiple. The starting balance is
        # named because it is a presentation figure rather than either
        # portfolio's own value, and an axis title is the one place that
        # distinction survives being screenshotted.
        #
        # No currency symbol: `format.money` deliberately emits none, because
        # this application does not assume a currency.
        y_title=f"Balance, from a {d.money(start)} start",
        scale="log" if scale == "log" else "linear",
        note=(
            f"Both portfolios are measured from a {d.money(start)} balance "
            "held before the first session of the window, so the first point "
            "drawn already carries that session's return. A presentation "
            "figure, not either portfolio's own value."
        ),
    )


def growth_scales(current: str, href) -> str:
    """The Normal / Logarithmic / Inflation Adjusted control.

    Links rather than buttons, so the view survives with scripting off and a
    particular view is a URL somebody can send. `aria-current="true"` marks the
    active one -- a filter rather than a destination, which is the value this
    application's segmented control already styles and the one the Active and
    Drafts tabs use.
    """
    # `d.segmented`, not hand-rolled `.chip` links. `.chip` and
    # `.segmented > *` have equal specificity and `.chip` is declared later, so
    # it won -- every option rendered bold, which is the weight cue that
    # distinguishes the ACTIVE one, and the horizontal hit area shrank.
    return d.segmented(
        [(href(key), label, key == current) for key, label in GROWTH_SCALES],
        label="Growth scale",
    )


def annual_returns(comparison: OptimizationComparison) -> str:
    """One row per calendar year, both portfolios side by side.

    The years are `summary.years` -- `analytics.metrics.calendar_years`, which
    marks a year the window only partly covers. A partial year is SHOWN and
    LABELLED rather than hidden or quietly annualized: eight months of 2026 is
    a real number and a misleading one to put in a calendar-year column without
    saying so.

    The years are taken from the union of both columns, so a year one portfolio
    covers and the other does not is a marked absence rather than a missing row.
    """
    columns = comparison.columns
    labels: list[str] = []
    for c in columns:
        for year in c.years:
            if year.label not in labels:
                labels.append(year.label)
    if not labels:
        return d.callout(
            "<p>This window contains no calendar year to report.</p>",
            icon_name="info",
        )
    labels.sort()

    head = "".join(
        f'<th scope="col" class="num">{esc(c.label)}</th>' for c in columns
    )
    body = ""
    for label in labels:
        cells = ""
        partial = False
        for c in columns:
            found = next((y for y in c.years if y.label == label), None)
            if found is None:
                cells += (
                    f'<td class="num">{d.absent("Not covered for this portfolio.")}</td>'
                )
                continue
            if not found.complete:
                partial = True
            # `.ret`, not `.value`: `PeriodReturn` is the analytics type and
            # names its figure `ret`. `YearReading` on the summary wraps one and
            # exposes `.value`, which is the near-miss this took first.
            cells += f'<td class="num">{d.signed_pct(found.ret)}</td>'
        mark = ' <span class="chip bare">partial</span>' if partial else ""
        body += (
            f'<tr><th scope="row">{esc(label)}{mark}</th>{cells}</tr>'
        )
    return (
        '<div class="table-wrap"><table class="grid">'
        '<caption class="u-sr">Calendar-year returns for both portfolios'
        "</caption>"
        f'<thead><tr><th scope="col">Year</th>{head}</tr></thead>'
        f"<tbody>{body}</tbody></table></div>"
    )


def trailing_returns(comparison: OptimizationComparison) -> str:
    """Trailing windows, CUMULATIVE, with the full period also annualized.

    The distinction is the whole of the table's honesty: a three-year
    cumulative return and a three-year annualized return differ by a factor
    nobody can reconstruct from the number alone, so each column says which it
    is and the full-period row is the only one carrying both.
    """
    rows = comparison.trailing
    columns = comparison.columns
    if not rows or not rows[0]:
        return d.callout(
            "<p>No trailing window can be measured over this history.</p>",
            icon_name="info",
        )

    head = "".join(
        f'<th scope="col" class="num">{esc(c.label)}</th>' for c in columns
    )
    body = ""
    for i, first in enumerate(rows[0]):
        cells = ""
        for col in rows:
            item = col[i] if i < len(col) else None
            if item is None or not item.covered or item.cumulative.value is None:
                why = (item.why if item else "") or "Not covered by this history."
                cells += f'<td class="num">{d.absent(why)}</td>'
                continue
            shown = d.signed_pct(item.cumulative.value)
            if item.annualized is not None and item.annualized.value is not None:
                shown += (
                    f'<span class="u-sub"> · {d.pct(item.annualized.value)} a year</span>'
                )
            cells += f'<td class="num">{shown}</td>'
        body += f'<tr><th scope="row">{esc(first.label)}</th>{cells}</tr>'
    return (
        '<div class="table-wrap"><table class="grid">'
        '<caption class="u-sr">Trailing returns for both portfolios. '
        "Cumulative over each window; the full period also carries its "
        'annualized return.</caption>'
        f'<thead><tr><th scope="col">Period (cumulative)</th>{head}</tr></thead>'
        f"<tbody>{body}</tbody></table>"
        '<p class="hint">Cumulative over each window. Only the full period '
        "also carries an annualized figure, which is the one Phase 2 published "
        "for exactly that window rather than this slice re-annualized.</p>"
        "</div>"
    )
