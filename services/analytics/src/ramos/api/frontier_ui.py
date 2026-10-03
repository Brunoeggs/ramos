"""The five Part-6 sections, drawn from one `FrontierLab`.

Kept beside `api/optimizer.py` for the reason `strategies_ui` is: the route is
about reading a form and refusing bad input, and this is about drawing an
answer.

**Presentation only.** Nothing here computes a weight, a return, a ratio or a
correlation. Every figure arrives on the `FrontierLab` that `optimize.lab`
built, and the one ratio this module would otherwise be tempted to work out --
a frontier portfolio's Sharpe -- is `lab.sharpe_of`, so the chart's hover text
and the hundred-row table cannot disagree about it.

**One result, five readings.** All five sections take the same object. A
section that rebuilt anything would be a second opinion about a number already
on the page.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from ramos.api import charts
from ramos.api import design as d
from ramos.api.design import esc
from ramos.optimize.lab import FrontierLab, LabAsset

#: Where the hundred-portfolio table lives, for the sentence that sends a
#: reader there from the chart's own table. One constant, so the heading and
#: the reference cannot drift apart.
TABLE_HEADING = "100 Efficient Frontier Portfolios"


def _swatch(asset: LabAsset) -> str:
    """The colour chip beside a ticker.

    `aria-hidden`, because the ticker next to it is the accessible name and a
    swatch announced as an image would read as a second, nameless thing. The
    chip is never the only carrier: every surface that uses a colour here also
    prints the ticker.
    """
    return (
        f'<span class="fl-swatch" style="--tone:{esc(asset.tone)}" '
        'aria-hidden="true"></span>'
    )


def legend(lab: FrontierLab, *, label: str = "Security colours") -> str:
    """Ticker and colour, once, for the two figures that use colour.

    Shared by the frontier chart and the transition map rather than drawn
    twice: two legends is two chances for one of them to be built from a
    different ordering.
    """
    if not lab.assets:
        return ""
    keys = "".join(
        f'<li class="fl-key">{_swatch(a)}<span class="mono">'
        f"{esc(a.ticker)}</span></li>"
        for a in lab.assets
    )
    # **Cash is in the legend because it is in the picture.** The transition
    # map draws an uninvested remainder as a band, and that band is a
    # recessive surface tone -- which is right, because cash reads as the
    # absence of a holding, and wrong if nothing anywhere says the blank
    # stripe is cash rather than a gap in the column.
    keys += (
        '<li class="fl-key"><span class="fl-swatch fl-cash" '
        'aria-hidden="true"></span>Cash (uninvested)</li>'
    )
    note = ""
    if lab.colours_repeat:
        # **Said, never silent.** Past ten holdings the validated palette
        # cycles -- a hue is never generated, which is this codebase's standing
        # rule -- and a screen that cycles without saying so has told a reader
        # that two holdings ten apart are related.
        note = (
            '<p class="hint">This analysis holds more securities than the '
            "palette has colours, so some colours repeat. The ticker beside "
            "each mark is what identifies it.</p>"
        )
    # Labelled, because this list is emitted twice on one page -- once under
    # the frontier chart and once under the transition map -- and two
    # identically-structured unnamed lists are indistinguishable to a reader
    # navigating by landmark.
    return f'<ul class="fl-legend" aria-label="{esc(label)}">{keys}</ul>{note}'


# ============================================ 1. Efficient Frontier Assets


def assets_table(lab: FrontierLab) -> str:
    """The seven columns the roadmap names, in that order.

    Every figure is the one the frontier itself consumed: the expected return
    is from the vector the sweep maximised against, the standard deviation is
    the diagonal of the matrix it minimised, and the two bounds are read off
    `engine._box` **per security** -- so a locked holding shows the bounds it
    actually has rather than the generic pair the form carries.
    """
    if not lab.assets:
        return d.callout(
            "<p>This analysis has no eligible frontier assets.</p>",
            icon_name="info",
        )
    head = (
        '<tr><th class="num" data-sort="num">#</th>'
        '<th data-sort="text">Asset</th>'
        '<th class="num" data-sort="num">Expected Return</th>'
        '<th class="num" data-sort="num">Standard Deviation</th>'
        '<th class="num" data-sort="num">Sharpe Ratio</th>'
        '<th class="num" data-sort="num">Min. Weight</th>'
        '<th class="num" data-sort="num">Max. Weight</th></tr>'
    )
    rows = []
    for a in lab.assets:
        sharpe = (
            d.ratio(a.sharpe)
            if a.sharpe is not None
            else d.absent(
                "A Sharpe ratio needs a risk-free rate and a volatility above "
                "zero. One of them is missing for this security, and an "
                "excess return measured against an assumed zero rate is not "
                "an excess return."
            )
        )
        name = f'<span class="u-sub">{esc(a.name)}</span>' if a.name else ""
        rows.append(
            f'<tr><td class="num">{a.index}</td>'
            f'<td>{_swatch(a)}<span class="mono">{esc(a.ticker)}</span>'
            f"{name}</td>"
            f'<td class="num">'
            + (
                d.signed_pct(a.expected_return)
                if a.expected_return is not None
                else d.absent("No expected return for this security.")
            )
            + f'</td><td class="num">'
            + (
                d.pct(a.volatility)
                if a.volatility is not None
                else d.absent(
                    "This security's variance is not a number over this "
                    "window, so no volatility can be reported for it."
                )
            )
            + f'</td><td class="num">{sharpe}</td>'
            f'<td class="num">{d.signed_pct(a.min_weight)}</td>'
            f'<td class="num">{d.pct(a.max_weight)}</td></tr>'
        )
    return d.table(
        head,
        "".join(rows),
        caption=(
            "Every eligible frontier asset, on the same expected returns, the "
            "same covariance and the same bounds the frontier was swept under"
        ),
        sortable=True,
        id="fl-assets",
    )


# ================================================= 2. Asset Correlations


def correlations(lab: FrontierLab) -> str:
    """The correlation matrix for the frontier universe.

    `risk.matrix.correlation_matrix` of the **same** covariance the sweep
    minimised, so it describes the same aligned sample. Nothing is downloaded,
    nothing is realigned, and no pairwise window is substituted for the common
    one.

    **An undefined correlation is a marked absence and never a zero.** A
    security that never moved gets a zero row, a zero column and a zero
    diagonal from `correlation_matrix` -- so read off the cell alone it is the
    best diversifier in the book. `lab.assets[i].measurable` is the detector
    and this reads it.

    Reuses `.corr-grid`, the Stats screen's own ramp, rather than introducing
    a second one: its mix fraction is already set per theme against measured
    contrast, and a parallel heatmap style would be a second place for that
    arithmetic to be got wrong.
    """
    assets = lab.assets
    if len(assets) < 2 or not lab.correlations:
        return d.callout(
            "<p>A correlation matrix needs at least two measurable "
            "securities over this window.</p>",
            icon_name="info",
        )
    head = (
        "<tr><th>Security</th>"
        + "".join(f'<th class="num">{esc(a.ticker)}</th>' for a in assets)
        + "</tr>"
    )
    rows = []
    for i, a in enumerate(assets):
        cells = []
        for j, b in enumerate(assets):
            value = lab.correlations[i][j]
            if value is None:
                # **The reason has to be TRUE, and it has to be short.**
                #
                # The first version blamed `b` whenever `a` was measurable, so
                # a cell undefined for any other reason named a security that
                # is perfectly fine -- confidently, which is the worst kind of
                # absence. And it repeated a whole sentence in each of the
                # 2N-1 cells one dead security produces, which a screen reader
                # then reads out 2N-1 times. The cell says "undefined"; the
                # note under the table says what that means and who caused it.
                cells.append(
                    '<td class="num" data-unmeasurable="1">'
                    + d.absent(word="undefined")
                    + "</td>"
                )
                continue
            if i == j:
                cells.append(
                    f'<td class="num" data-self="1" '
                    f'title="{esc(a.ticker)} against itself">'
                    f"{d.ratio(value)}</td>"
                )
                continue
            sign = "neg" if value < 0 else "pos"
            cells.append(
                f'<td class="num" style="--v:{abs(value):.4f}" '
                f'data-sign="{sign}" title="{esc(a.ticker)} and '
                f'{esc(b.ticker)}: {esc(d.ratio(value))}">'
                f"{d.ratio(value)}</td>"
            )
        rows.append(
            f'<tr><th class="mono" scope="row">{_swatch(a)}'
            f'{esc(a.ticker)}</th>{"".join(cells)}</tr>'
        )
    grid = d.table(
        head,
        "".join(rows),
        caption=(
            "Correlation of every frontier asset against every other, derived "
            "from the same covariance the frontier was swept over. Rows and "
            "columns are in the asset order used throughout this page"
        ),
        tall=True,
        id="fl-correlations",
    ).replace("<table", '<table class="corr-grid"', 1)

    # **The key is VISIBLE, not a hover.** `d.absent` puts its reason in a
    # hidden node and a `title`, which tells a sighted mouse user what a
    # hatched dash means and nobody else. "Undefined" against "zero" is the
    # single most consequential distinction on this grid, because a zero
    # correlation reads as perfect diversification -- so it is printed.
    dead = [a.ticker for a in assets if not a.measurable]
    if dead:
        tail = (
            "A cell marked <b>undefined</b> is not a zero: "
            + esc(", ".join(dead))
            + (" did not move over this window, so nothing can be measured "
               "against " + ("it." if len(dead) == 1 else "them."))
        )
    else:
        tail = "Every pair here is measurable."
    key = (
        '<p class="hint">Blue is positive, orange negative, and the depth of '
        "the tint is the strength. Every cell also prints its own "
        "coefficient, so the colour is never the reading. " + tail + "</p>"
    )
    return grid + key


# =================================================== 3. Efficient Frontier


def _point_note(lab: FrontierLab, number: int, point: Any) -> str:
    """The hover sentence for one frontier portfolio.

    Carries the number, the three figures and **that portfolio's own weights**
    -- never the current proposal's, which is the easiest way for a frontier
    tooltip to be wrong while looking right. Read off `point.weights` through
    `lab.weight_of`, which is the one function that translates between the
    risk state's ordering and this page's.
    """
    sharpe = lab.sharpe_of(point)
    parts = [
        f"Portfolio {number}",
        f"expected return {d.signed_pct(point.expected_return)}",
        f"volatility {d.pct(point.volatility)}",
        (
            f"Sharpe {d.ratio(sharpe)}"
            if sharpe is not None
            else "Sharpe not available"
        ),
    ]
    held = []
    for a in lab.assets:
        weight = lab.weight_of(point, a.ticker)
        if weight is None or weight == 0.0:
            continue
        held.append(f"{a.ticker} {d.pct(weight)}")
    cash = lab.cash_of(point)
    if cash is not None and abs(cash) > 0.0:
        held.append(f"Cash {d.pct(cash)}")
    tail = ", ".join(held) if held else "no holdings"
    return " · ".join(parts) + ". Weights: " + tail + "."


def frontier_figure(lab: FrontierLab, *, window_text: str = "") -> str:
    """The interactive chart: the curve, the securities and the two markers.

    The frontier points, the security dots, the Provided marker and the
    Optimized marker are all plotted at coordinates that were genuinely
    computed, on one pair of axes bounded by the data. **Nothing is moved onto
    the curve.** A provided book that is inefficient sits where it actually
    lies, and an objective whose answer is not a mean-variance portfolio --
    CVaR, Omega, growth -- sits off the curve, which is the comparison this
    chart exists to make.
    """
    dots = []
    for a in lab.assets:
        if a.volatility is None or a.expected_return is None:
            continue
        sharpe = (
            f", Sharpe {d.ratio(a.sharpe)}" if a.sharpe is not None else ""
        )
        dots.append(
            {
                "ticker": a.ticker,
                "volatility": a.volatility,
                "expected_return": a.expected_return,
                "tone": a.tone,
                "note": (
                    f"{a.ticker} — expected return "
                    f"{d.signed_pct(a.expected_return)}, volatility "
                    f"{d.pct(a.volatility)}{sharpe}. An individual security, "
                    "not an efficient portfolio."
                ),
            }
        )
    notes = [
        _point_note(lab, number, point) if point.ok else ""
        for number, point in lab.numbered()
    ]
    chart = charts.frontier_chart(
        [p.as_dict() for p in lab.points],
        [m.as_dict() for m in lab.markers],
        id="fl-frontier",
        caption="Efficient frontier",
        window_text=window_text,
        securities=dots,
        point_notes=notes,
        points_elsewhere=(
            f"{lab.solved} solved. Each one, with its weights, is a row of "
            f"the {TABLE_HEADING} table below."
        ),
    )
    if not chart:
        # NEVER SILENT. A section that disappears leaves a reader unable to
        # tell whether they missed it, the product lacks it, or this book has
        # none.
        # The reason is the one `frontier_chart` actually has. `lab.ok`
        # already guarantees two solved points, so the remaining way it
        # returns nothing is a degenerate axis span -- and naming the wrong
        # cause is the absence-states-the-wrong-reason defect this codebase
        # keeps finding.
        return d.callout(
            "<p><strong>This frontier could not be drawn.</strong> Its "
            f"{lab.solved} solved portfolios span too little risk and return "
            "to make a readable chart. Their figures are in the table "
            "below.</p>",
            icon_name="info",
        )
    # The count is read off the result, not written into the sentence. It is
    # now guaranteed equal to `lab.requested` -- `frontier.build` refuses a
    # curve it could not complete rather than returning a partial one -- but a
    # figure quoted from the object cannot drift from it if that ever changes.
    hint = (
        f"The curve is {lab.solved} constrained efficient "
        f"portfolio{'' if lab.solved == 1 else 's'}, solved from the "
        "lowest-risk end to the highest-return end. Each dot "
        "is one security at its own expected return and volatility — a "
        "single holding is not an efficient portfolio, and is plotted where "
        "it actually lies. Provided and Optimized are plotted where they "
        "actually lie too; neither is moved onto the curve."
    )
    # **What Expected Return actually IS, beside the chart that plots it.**
    #
    # Production reported frontier portfolios above 100% expected annual
    # return as though they were a defect. They are not, and the figures
    # were audited rather than assumed: mu is the arithmetic mean of this
    # window's daily returns multiplied by `trading_days_per_year` exactly
    # once, against a covariance annualized by the same factor exactly
    # once, and every point on the curve reconciles to `w'mu` and
    # `sqrt(w'Sw)` recomputed independently from the raw return matrix.
    # The top of a long-only curve is the single highest-mu security at
    # full weight, so the curve ends wherever that security's own history
    # ends up -- measured on the reference book, 180.86% a year.
    #
    # **That figure is not a conservative reading of anything, and an
    # earlier note here implied it was.** It set the 180.86% annualized
    # arithmetic mean beside the 302.46% the same holding compounded in
    # TOTAL over the window, which invites the inference that the
    # estimator understates. The two are not comparable: one is a rate
    # per year and the other is a cumulative multiple over a window of
    # its own length, so their ratio is a fact about how long the window
    # is. An arithmetic mean exceeds a geometric one by roughly half the
    # variance, which makes it the HIGHER of the two estimators at the
    # same horizon -- the opposite of the reassurance the comparison
    # read as. The paragraph the reader sees never made the comparison
    # and must not acquire it.
    #
    # So the number is kept and the basis is published. Capping the axis
    # or clamping the optimiser would hide a real property of a real
    # window behind a figure nobody computed. What was missing is this
    # sentence: the estimator, its window, and that it is in-sample.
    basis = (
        "Expected Return is an estimate read from history, not a forecast: "
        "the arithmetic mean of each security's daily return over "
        + (f"{esc(window_text)}, " if window_text else "the analysis window, ")
        + "annualized once. The curve is swept over that same window, so "
        "the frontier and the securities on it are measured over identical "
        "sessions -- it is in-sample, fitted to the very history it is drawn "
        "over. A window containing a sustained run in one holding "
        "therefore produces a high expected return at the concentrated end "
        "of the curve -- including above 100% a year. That figure is "
        "neither capped nor clamped; the limits you set still bound the "
        "weights. Nothing here is a prediction of the next window."
    )
    # **And the sentence is only true while this screen estimates mu.**
    # `pipeline.optimize` prefers a caller-supplied vector when one is
    # given, and stamps the curve with which it used. No surface passes
    # one today, so this is a guard rather than a branch anybody reaches
    # -- but a paragraph describing an estimator that was not used would
    # be worse than no paragraph, and would be invisible.
    curve = getattr(lab, "frontier", None)
    if getattr(curve, "return_source", "") != "historical_arithmetic_mean":
        basis = (
            "Expected Return on this chart did not come from this window's "
            "own history, so the note describing that estimator is not "
            "shown. It remains an estimate rather than a forecast."
        )
    pointer = (
        '<p class="hint">Every frontier portfolio, with its weights, is a row '
        f'of the <a href="#fl-portfolios">{esc(TABLE_HEADING)}</a> table '
        "below.</p>"
    )
    return (
        chart
        + legend(lab, label="Security colours on the frontier chart")
        + f'<p class="hint">{esc(hint)}</p>'
        + f'<p class="hint">{basis}</p>'
        + pointer
    )


# ======================================================= 4. Transition Map


def transition_map(lab: FrontierLab) -> str:
    """How the efficient allocation changes from low risk to high risk.

    Drawn from `lab.solved_columns()` -- the **same** hundred portfolios the
    chart plots and the table lists, so Portfolio #12 is one portfolio
    everywhere on this page. No second optimisation runs for this figure and
    nothing is interpolated between two solved columns.

    The summary beneath is the accessible reading. It is deliberately not a
    hundred more rows: the hundred-portfolio table already carries every
    weight, and a second copy of those numbers is a second thing to keep in
    agreement. What it adds is what the picture is actually for -- where each
    security enters, where it leaves, and where it peaks.
    """
    columns = []
    for number, point in lab.solved_columns():
        weights = {}
        for a in lab.assets:
            weight = lab.weight_of(point, a.ticker)
            if weight is not None:
                weights[a.ticker] = weight
        columns.append(
            {
                "number": number,
                "weights": weights,
                "cash": lab.cash_of(point) or 0.0,
            }
        )
    chart = charts.transition_chart(
        columns,
        [{"ticker": a.ticker, "tone": a.tone} for a in lab.assets],
        id="fl-transition",
        # The ordering is described ONCE, by `charts.TRANSITION_BASIS`,
        # which the figcaption appends. This said "lowest-risk to
        # highest-risk" where the axis title says "by expected-return
        # target" -- both true of an efficient frontier and two different
        # vocabularies for one thing, on one figure.
        caption=(
            "Each column is one solved efficient portfolio, left to right "
            "along the frontier."
        ),
        total_requested=lab.requested,
    )
    if not chart:
        return d.callout(
            "<p><strong>No transition map could be drawn.</strong> It needs "
            "at least two solved frontier portfolios with weights.</p>",
            icon_name="info",
        )

    rows = []
    for t in lab.transitions():
        a = t.asset
        if not t.held:
            rows.append(
                f'<tr><th scope="row">{_swatch(a)}'
                f'<span class="mono">{esc(a.ticker)}</span></th>'
                f'<td colspan="4">Held in none of the '
                f"{lab.solved} solved frontier portfolios.</td></tr>"
            )
            continue
        rows.append(
            f'<tr><th scope="row">{_swatch(a)}'
            f'<span class="mono">{esc(a.ticker)}</span></th>'
            f'<td class="num">#{t.enters_at}</td>'
            f'<td class="num">#{t.leaves_at}</td>'
            # `data-sort-value`, because `app.js::numeric` strips non-digits:
            # "12.3% at #5" parses as 12.35, which is two readings glued
            # together and sorts on neither.
            f'<td class="num" data-sort-value="{t.peak_weight or 0.0:.10f}">'
            f'{d.signed_pct(t.peak_weight)} '
            f'<span class="u-sub">at #{t.peak_at}</span></td>'
            f'<td class="num">{d.count(t.columns_held)}</td></tr>'
        )
    # Cash is part of what the map draws, so it is part of what the summary
    # explains. Without a row here, a reader of the table alone cannot account
    # for the blank stripe and the shares do not add up.
    cash = [(n, lab.cash_of(p) or 0.0) for n, p in lab.solved_columns()]
    held_cash = [(n, c) for n, c in cash if c > 0.0]
    if held_cash:
        peak_at, peak = max(held_cash, key=lambda r: (r[1], -r[0]))
        rows.append(
            '<tr><th scope="row"><span class="fl-swatch fl-cash" '
            'aria-hidden="true"></span>Cash (uninvested)</th>'
            f'<td class="num">#{held_cash[0][0]}</td>'
            f'<td class="num">#{held_cash[-1][0]}</td>'
            f'<td class="num" data-sort-value="{peak:.10f}">{d.pct(peak)} '
            f'<span class="u-sub">at #{peak_at}</span></td>'
            f'<td class="num">{d.count(len(held_cash))}</td></tr>'
        )
    summary = d.table(
        '<tr><th data-sort="text">Asset</th>'
        '<th class="num" data-sort="num">First held</th>'
        '<th class="num" data-sort="num">Last held</th>'
        '<th class="num" data-sort="num">Largest weight</th>'
        '<th class="num" data-sort="num">Portfolios held in</th></tr>',
        "".join(rows),
        caption=(
            "Where each security enters, leaves and peaks along the frontier. "
            "Portfolio numbers run from the lowest-risk end to the highest"
        ),
        sortable=True,
        id="fl-transition-summary",
    )
    return (
        chart
        + legend(lab, label="Security colours on the transition map")
        + summary
    )


# ========================================== 5. 100 Efficient Frontier Portfolios


def portfolios_table(lab: FrontierLab) -> str:
    """One row per REQUESTED target, with that portfolio's own weights.

    **Every row is a portfolio that was solved.** A table headed "100
    Efficient Frontier Portfolios" listing ninety-seven real ones and three
    refusals is still not a hundred portfolios, so `frontier.build` now
    refuses a curve it could not complete and this table only ever renders a
    complete one. The unsolved branch below is kept as a guard rather than as
    a state a reader can reach: if the invariant above it ever stops holding,
    a row saying why beats a table that is quietly short.

    The numbering runs with the targets, so Portfolio #12 means the same thing
    here, on the chart, in a tooltip and in the transition map.

    Explicit per-security weight columns rather than an expandable row: the
    frontier universe is a portfolio's own holdings, so the table is wide
    rather than deep, and a weight a reader has to open a disclosure to see is
    a weight most readers will not see.
    """
    points = lab.numbered()
    if not points:
        return d.callout(
            "<p>No frontier portfolios were produced for this analysis.</p>",
            icon_name="info",
        )
    # The security columns say they are WEIGHTS. Headed by a bare ticker,
    # nothing tells a reader -- or a screen reader announcing a cell's column
    # header -- whether 4.20% is this portfolio's weight in it, its return or
    # its contribution.
    head = (
        '<tr><th class="num">Portfolio</th>'
        '<th class="num">Expected Return</th>'
        '<th class="num">Standard Deviation</th>'
        '<th class="num">Sharpe Ratio</th>'
        + "".join(
            f'<th class="num"><span class="mono">{esc(a.ticker)}</span>'
            '<span class="u-sr"> weight</span></th>'
            for a in lab.assets
        )
        + '<th class="num">Cash<span class="u-sr"> weight</span></th></tr>'
    )
    span = 4 + len(lab.assets)
    rows = []
    for number, point in points:
        if not point.ok:
            # The reason, in the row, at the number it belongs to. Dropping
            # the row would close the gap over a portfolio that does not
            # exist; leaving it blank would read as a portfolio holding
            # nothing.
            # **The reason is PRINTED, not only described.** `d.absent` puts
            # it in a visually-hidden node and a `title`, so a sighted reader
            # without a mouse saw "Not solved" and no cause -- on the one row
            # where the cause is the entire content.
            rows.append(
                f'<tr id="fl-p{number}"><th class="num" scope="row">'
                f'<span class="u-sr">Portfolio </span>{number}</th>'
                f'<td colspan="{span}">'
                + d.absent(word="Not solved")
                + ' <span class="u-sub">target '
                + esc(d.signed_pct(point.target))
                + " &mdash; "
                + esc(str(point.message or "no reason was recorded"))
                + "</span></td></tr>"
            )
            continue
        sharpe = lab.sharpe_of(point)
        cells = ""
        for a in lab.assets:
            weight = lab.weight_of(point, a.ticker)
            cells += (
                f'<td class="num">{d.pct(weight)}</td>'
                if weight is not None
                else f'<td class="num">'
                + d.absent("This portfolio carries no weight for this security.")
                + "</td>"
            )
        cash = lab.cash_of(point)
        rows.append(
            f'<tr id="fl-p{number}"><th class="num" scope="row">'
            f'<span class="u-sr">Portfolio </span>{number}</th>'
            f'<td class="num">{d.signed_pct(point.expected_return)}</td>'
            f'<td class="num">{d.pct(point.volatility)}</td>'
            f'<td class="num">'
            + (
                d.ratio(sharpe)
                if sharpe is not None
                else d.absent(
                    "A Sharpe ratio needs a risk-free rate, and none is "
                    "available for this window."
                )
            )
            + f"</td>{cells}"
            f'<td class="num">'
            + (
                d.pct(cash)
                if cash is not None
                else d.absent("Not available")
            )
            + "</td></tr>"
        )
    caption = (
        f"{lab.solved} solved efficient frontier portfolios, numbered from "
        "the lowest-risk end to the highest-return end. Every row is a "
        "portfolio that was actually solved"
    )
    # **THE ELEMENT THAT SCROLLS IS THE ONE THAT IS FOCUSABLE.**
    #
    # `d.table` already emits `.table-wrap` with `overflow:auto` and its own
    # max-height, so an outer wrapper around it never overflows: it was a
    # permanent tab stop where the arrow keys did nothing, while the div that
    # genuinely scrolls -- a hundred rows by N securities -- was reachable only
    # if `app.js` happened to mark it, which it does for horizontal overflow
    # alone and not at all with scripting off. So the region moves onto
    # `.table-wrap` itself, the way `api/stats.py` already adds a class to the
    # table `d.table` built.
    return d.table(
        head, "".join(rows), caption=caption, id="fl-portfolios"
    ).replace(
        '<div class="table-wrap"',
        '<div class="table-wrap fl-wide" tabindex="0" role="region" '
        'aria-label="Efficient frontier portfolios, scrollable table"',
        1,
    )


# ================================================================ provenance


def provenance(lab: FrontierLab, *, extra: Sequence[tuple[str, str]] = ()) -> str:
    """What this laboratory was computed on.

    The window, the observation count and the two hashes, so a reader can tell
    two runs apart and a stale page cannot pass for a fresh one.
    """
    rows = [
        ("Window", f"{lab.window_start} to {lab.window_end}"),
        # The covariance's own count, named as such. The chart's caption
        # quotes the number of SESSIONS in the window, which is a different
        # counter off the same state and can differ by one -- and two
        # unlabelled "observations" on one page that disagree is worse than
        # either of them alone.
        ("Return observations", d.count(lab.observations)),
        (
            "Risk-free rate",
            d.pct(lab.risk_free_rate)
            if lab.risk_free_rate is not None
            else "none stored for this window",
        ),
        ("Frontier portfolios", f"{lab.solved} solved of {lab.requested}"),
        ("Analysis", lab.context_hash[:16] or "unstamped"),
        ("Method", lab.config_hash[:16] or "unstamped"),
    ]
    rows.extend(extra)
    body = "".join(
        f'<tr><th scope="row">{esc(k)}</th><td>{esc(v)}</td></tr>'
        for k, v in rows
    )
    return d.table("", body, kv=True, caption="What this frontier was built on")
