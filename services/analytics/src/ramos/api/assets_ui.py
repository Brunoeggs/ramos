"""The six Part-8 Assets surfaces. RC16 Part 8.

Presentation only. Every figure here is quoted from one `AssetAnalytics`,
which `ramos.optimize.assets` built from one `OptimizationAnalysisContext` --
so no table on this page can describe a different window, universe or
covariance from the table above it, and nothing in this module computes
anything.

The one thing this file does decide is how an absence reads, and it decides
it the same way every time: `d.absent(reason)`, which carries the reason on a
described node rather than a `title=` nobody can reach by keyboard. There is
no zero anywhere in here standing in for a figure that was not measured.
"""

from __future__ import annotations

import math
from collections.abc import Callable

from ramos.api import charts
from ramos.api import design as d
from ramos.api.design import esc
from ramos.optimize.assets import (
    TRAILING_KEYS,
    AssetAnalytics,
    CorrelationGrid,
    ReturnDecomposition,
    RiskBreakdown,
)

#: **`d.table(caption=)` renders `<caption class="u-sr">`, which is hidden.**
#:
#: It is the right place for a sentence that orients somebody navigating the
#: table's structure, and the wrong place for a disclosure. The first version
#: of this file put the decomposition's period, the "correlation, not
#: covariance" statement and -- worst -- the warning that contributions did
#: NOT reconcile into captions, where no sighted reader could reach any of
#: them by any route. Anything a reader needs in order to read a figure
#: correctly goes through `_note` and is visible; the caption keeps the
#: orienting sentence.
def _note(text: str) -> str:
    return f'<p class="hint">{esc(text)}</p>' if text else ""


def _scrollable(markup: str, label: str) -> str:
    """Make `d.table`'s own wrapper the focusable scroll region.

    Matching the class list's OPENING, not `class="table-wrap"` with its
    closing quote: `d.table(tall=True)` emits `table-wrap tall`, and the
    quoted form silently matched nothing on exactly the widest tables -- the
    defect Part 7 shipped and three reviewers found.
    """
    return markup.replace(
        '<div class="table-wrap',
        f'<div tabindex="0" role="region" aria-label="{esc(label)}" '
        'class="table-wrap',
        1,
    )


def _pct(value: float | None, why: str) -> str:
    return d.pct(value) if value is not None else d.absent(why)


def _ratio(value: float | None, why: str) -> str:
    """A Sharpe is a ratio and is never rendered as a percentage.

    The Part-4 defect this names put a dimensionless number through a percent
    formatter and multiplied it by a hundred on screen.
    """
    return d.ratio(value) if value is not None else d.absent(why)


def _year_cell(period: object, why: str) -> str:
    if period is None:
        return d.absent(why)
    value = getattr(period, "ret", None)
    label = getattr(period, "label", "")
    if value is None:
        return d.absent(why)
    return f'{d.pct(value)} <span class="u-sub">{esc(str(label))}</span>'


def portfolio_assets(result: AssetAnalytics) -> str:
    """Portfolio Assets. Nine columns, every one a canonical Phase-2 metric."""
    head = (
        '<tr><th scope="col">Ticker</th><th scope="col">Name</th>'
        '<th scope="col" class="num">CAGR</th>'
        '<th scope="col" class="num">Stdev</th>'
        '<th scope="col" class="num">Best Year</th>'
        '<th scope="col" class="num">Worst Year</th>'
        '<th scope="col" class="num">Max Drawdown</th>'
        '<th scope="col" class="num">Sharpe Ratio</th>'
        '<th scope="col" class="num">Sortino Ratio</th></tr>'
    )
    fallback = "Not enough history in this analysis to measure it."
    rows = ""
    for row in result.assets:
        # **Each column's own reason.** A Sharpe withheld for want of a
        # risk-free curve and a CAGR withheld for want of history are
        # different absences, and reporting both as "not enough history"
        # sends a reader to fix the wrong thing.
        # The COLUMN's own reason first. `row.note` describes the asset as a
        # whole -- ineligibility, no column -- and letting it win would
        # overwrite the specific reason a particular metric withheld.
        years_why = "No complete calendar year in this analysis."
        why = lambda k: (  # noqa: E731
            row.reasons.get(k)
            or row.note
            or (years_why if k in ("best_year", "worst_year") else fallback)
        )
        rows += (
            f'<tr><th scope="row">'
            f'<span class="dot" style="background:{esc(row.tone)}" aria-hidden="true"></span>'
            f"{esc(row.ticker)}</th>"
            f"<td>{esc(row.name or '') or d.absent('No stored name.')}</td>"
            f'<td class="num">{_pct(row.cagr, why("cagr"))}</td>'
            f'<td class="num">{_pct(row.stdev, why("stdev"))}</td>'
            f'<td class="num">{_year_cell(row.best_year, why("best_year"))}</td>'
            f'<td class="num">{_year_cell(row.worst_year, why("worst_year"))}</td>'
            f'<td class="num">{_pct(row.max_drawdown, why("max_drawdown"))}</td>'
            f'<td class="num">{_ratio(row.sharpe, why("sharpe"))}</td>'
            f'<td class="num">{_ratio(row.sortino, why("sortino"))}</td></tr>'
        )
    table = _scrollable(
        d.table(
            head,
            rows,
            caption="One row per security, measured over this analysis's window.",
            tall=True,
        ).replace("<table", '<table class="asset-table"', 1),
        "Portfolio assets",
    )
    return d.section(
        table
        + _note(
            "Each security is measured as a portfolio holding only itself, "
            "over this analysis's own window, using the same return, "
            "volatility, drawdown and risk-adjusted definitions as every "
            "other screen. Best and worst year are COMPLETE calendar years: a "
            "part year is a real number and not a year's."
        ),
        heading="Portfolio Assets",
        meta=f"{len(result.assets)} securities",
    )


def asset_performance(result: AssetAnalytics) -> str:
    """Asset Performance. Trailing horizons, and the fee exactly as stored."""
    labels = result.trailing_labels
    absent = result.trailing_absent
    head = '<tr><th scope="col">Name</th>'
    for key in TRAILING_KEYS:
        head += f'<th scope="col" class="num">{esc(labels.get(key, key.upper()))}</th>'
    head += (
        '<th scope="col" class="num">Expense Ratio Net</th>'
        '<th scope="col" class="num">Expense Ratio Gross</th></tr>'
    )

    rows = ""
    for row in result.performance:
        cells = ""
        for key in TRAILING_KEYS:
            why = absent.get(key) or "Not measured over this horizon."
            cells += f'<td class="num">{_pct(row.returns.get(key), why)}</td>'
        # **N/A, not 0%.** A fee of zero is a real and rare thing, so a zero
        # standing in for a fee nobody recorded is indistinguishable from a
        # fund that charges nothing.
        #
        # The word alone, with no per-cell reason. The reason is identical on
        # every row and is stated once, visibly, below the table: emitting it
        # per cell produced 2N hidden copies of a 150-character sentence for a
        # screen reader to read out on every row, and the comment that used to
        # sit here claimed the opposite of what the code did. It was also
        # WRONG for most rows -- an equity has no expense ratio at all, which
        # is a different fact from one Ramos cannot classify.
        net = (
            d.pct(row.expense_net)
            if row.expense_net is not None
            else d.absent(word="N/A")
        )
        gross = (
            d.pct(row.expense_gross)
            if row.expense_gross is not None
            else d.absent(word="N/A")
        )
        rows += (
            f'<tr><th scope="row">{esc(row.name or row.ticker)}</th>'
            f"{cells}"
            f'<td class="num">{net}</td><td class="num">{gross}</td></tr>'
        )

    # The published figure is disclosed rather than discarded -- it is real
    # data -- but it appears under its own words and in neither column.
    published = [r for r in result.performance if r.expense_published is not None]
    # Conditional on the columns actually being empty. The sentence says
    # "neither column is reported", which stops being true the day a field
    # known to be net or gross is registered in `EXPENSE_BASIS`.
    reported = any(
        r.expense_net is not None or r.expense_gross is not None
        for r in result.performance
    )
    note = "" if reported else _note(result.expense_note)
    if result.expense_unreadable:
        # **A failed read is not an empty one.** Both leave every cell N/A,
        # and only one of them is a fact about these funds.
        note += _note(
            "The stored fund reference could not be read for this request, so "
            "no published expense ratio is shown. That is a fault here rather "
            "than a statement about these securities."
        )
    elif published:
        listed = ", ".join(
            f"{esc(r.name or r.ticker)} {d.pct(r.expense_published)}"
            for r in published
        )
        note += (
            '<p class="hint">Published expense ratio on record, net or gross '
            f"not stated: {listed}.</p>"
        )
    horizons = ", ".join(
        f"{esc(label)} {esc(result.trailing_absent[key])}"
        for key, label in result.trailing_labels.items()
        if key in result.trailing_absent
    )
    return d.section(
        _scrollable(
            d.table(
                head, rows, caption="Trailing total returns and stored fund fees."
            ).replace("<table", '<table class="asset-table"', 1),
            "Asset performance",
        )
        + note
        + (_note(f"Horizons this analysis cannot reach: {horizons}") if horizons else ""),
        heading="Asset Performance",
    )


def monthly_correlations(grid: CorrelationGrid) -> str:
    """Monthly Correlations: a heatmap that never speaks by colour alone.

    The figure is `aria-hidden` and the table beneath it is the reading --
    every pair named by row and column, the coefficient printed in the cell,
    and an unmeasurable pair marked rather than printed as `0.00`, which
    would make a security that never traded the best diversifier in the book.
    """
    # **A row that was offered and left out says so.** Without this an
    # omitted Provided or Optimized series looks exactly like a book that has
    # no proposal, which is a different fact about a different situation.
    # Through `_note`, which is the styled hint paragraph this file already
    # uses. A bare `<ul class="hint">` has no general rule in this codebase --
    # `.hint` is styled only in scoped contexts -- so it would have rendered
    # as a default bulleted list beside notes that are not lists.
    withheld = "".join(
        _note(f"{label} is not in this matrix: {why}") for label, why in grid.omitted
    )

    if not grid.available:
        return d.section(
            d.callout(f"<p>{esc(grid.message)}</p>", icon_name="info") + withheld,
            heading="Monthly Correlations",
            meta="Not available for this analysis",
        )

    # **`.corr-grid` is the one correlation ramp in this application**, and
    # this reuses it rather than tinting cells itself. The first version used
    # `--accent` for positive and `--warn` for negative at a flat 46% in both
    # themes, which was wrong three ways: the Stats and Frontier heatmaps map
    # positive to `--corr-pos` (orange) and negative to `--corr-neg` (blue),
    # so blue meant positive here and negative one screen away; `--warn` is a
    # status colour and says a negative correlation is a problem when it is a
    # diversifier; and the mix fraction is per THEME, because mixing a light
    # hue into a near-black surface and into white are not symmetric -- the
    # reason `.corr-grid` carries 62% light and 40% dark.
    def kind_word(kind: str) -> str:
        return "Portfolio" if kind == "portfolio" else "Asset"

    head = '<tr><th scope="col">Series</th>'
    for label, kind in zip(grid.labels, grid.kinds):
        head += (
            f'<th scope="col" class="num">{esc(label)}'
            f'<span class="u-sub">{esc(kind_word(kind))}</span></th>'
        )
    head += "</tr>"

    rows = ""
    for i, (label, kind) in enumerate(zip(grid.labels, grid.kinds)):
        cells = ""
        for j, other in enumerate(grid.labels):
            value = grid.cells[i][j]
            if value is None:
                # Hatched by `.corr-grid`, so an undefined pair cannot be
                # mistaken for a genuine zero. The reason is one visible
                # sentence below the table rather than 2N-1 hidden copies.
                cells += (
                    '<td class="num" data-unmeasurable="1">'
                    + d.absent(word="undefined")
                    + "</td>"
                )
                continue
            if i == j:
                cells += (
                    f'<td class="num" data-self="1" '
                    f'title="{esc(label)} against itself">{d.ratio(value)}</td>'
                )
                continue
            sign = "neg" if value < 0 else "pos"
            cells += (
                f'<td class="num" style="--v:{abs(value):.4f}" '
                f'data-sign="{sign}" title="{esc(label)} and {esc(other)}: '
                f'{esc(d.ratio(value))}">{d.ratio(value)}</td>'
            )
        rows += (
            f'<tr><th scope="row">{esc(label)}'
            f'<span class="u-sub">{esc(kind_word(kind))}</span></th>{cells}</tr>'
        )

    span = (
        f"{grid.first_month} to {grid.last_month}"
        if grid.first_month and grid.last_month
        else ""
    )
    # **The caption carries n.** `d.table` renders it `u-sr`, which is exactly
    # right for something announced when a reader ENTERS the table: somebody
    # moving cell by cell would otherwise finish the whole matrix without ever
    # learning how short the sample behind it is, because the notes sit after
    # the table in reading order.
    caption = (
        "Every series against every other, in one stable order. "
        f"n = {grid.months} paired monthly observations behind every cell."
    )
    if grid.rank_limited:
        caption += " Short sample: these coefficients are constrained by it."
    table = d.table(
        head,
        rows,
        caption=caption,
        tall=True,
    ).replace("<table", '<table class="corr-grid" id="assets-correlations"', 1)
    unmeasurable = any(c is None for row in grid.cells for c in row)
    return d.section(
        withheld
        + _scrollable(table, "Monthly correlations")
        + _note(
            f"Correlation of MONTHLY total returns. n = {grid.months} paired "
            "monthly observations behind every cell"
            + (f", {span}" if span else "")
            + " -- one number for the whole matrix, because every series is "
            "measured over the same complete months. This is correlation, not "
            "covariance: a dimensionless number between -1 and 1. Each series "
            "is labelled Portfolio or Asset, so the two portfolios are "
            "identified without reading a colour, and every cell prints its "
            "own coefficient."
        )
        + (
            # **Thin, not unavailable** -- and the stronger sentence is kept
            # for the case that earns it. A uniform caveat from two months to
            # fifty-five teaches a reader to skip it, and the two situations
            # are not alike: a short history is weak evidence, while a sample
            # too small to span the matrix produces coefficients that are
            # partly arithmetic. No borrowed threshold decides which: the
            # rank condition is a fact about the sample.
            _note(
                f"These {grid.months} observations cannot support "
                f"{len(grid.labels)} independent series: a sample of "
                f"{grid.months} months fixes part of this matrix whatever the "
                "securities did, which is why so many coefficients sit near "
                "plus or minus one. Read them as a consequence of the sample "
                "length, not as a finding about these holdings."
            )
            if grid.rank_limited
            else _note(
                f"Every coefficient here rests on {grid.months} monthly "
                "observations. A correlation estimated over a shorter history "
                "carries less evidence than the same figure over a longer "
                "one, and will move as the history lengthens."
            )
        )
        + (
            _note(
                "A hatched cell is UNDEFINED, not zero: one of the two series "
                "did not move over these months, so there is no correlation "
                "to report for the pair. A zero would make it the best "
                "diversifier here."
            )
            if unmeasurable
            else ""
        ),
        heading="Monthly Correlations",
        # n is in the heading too: a sighted reader meets it before the table,
        # where a note below a scrolling region can sit under the fold.
        meta=f"{len(grid.labels)} series · n = {grid.months}"
        + (" · short sample" if grid.rank_limited else ""),
    )


def _return_table(item: ReturnDecomposition) -> str:
    if not item.available:
        return d.callout(
            f"<p><b>{esc(item.label)}.</b> {esc(item.message)}</p>",
            icon_name="info",
        )
    head = (
        '<tr><th scope="col">Asset</th>'
        '<th scope="col" class="num">Weight</th>'
        '<th scope="col" class="num">Asset Return</th>'
        '<th scope="col" class="num">Return Contribution</th>'
        '<th scope="col" class="num">% of Portfolio Return</th></tr>'
    )
    undefined = (
        "This portfolio's return over the period is zero or too near zero to "
        "divide by, so a contribution has no total to be a share of."
    )
    rows = ""
    for row in item.rows:
        rows += (
            f'<tr><th scope="row">{esc(row.name or row.ticker)}'
            f'<span class="u-sub"> {esc(row.ticker)}</span></th>'
            f'<td class="num">{_pct(row.weight, "No average weight.")}</td>'
            f'<td class="num">{_pct(row.asset_return, "Not measured.")}</td>'
            f'<td class="num">{_pct(row.contribution, "Not measured.")}</td>'
            f'<td class="num">{_pct(row.share, undefined)}</td></tr>'
        )
    # **THE TOTAL ROW, AND THE DEFECT ALL FOUR REVIEWERS FOUND.**
    #
    # The last column is headed "% of Portfolio Return", and this row used to
    # print the portfolio's RETURN in it -- 18.83% under a heading that says
    # the column is a share of the whole. It read as though the shares totalled
    # 18.83%, and because the contributions are linked the same figure also
    # appeared in the cell to its left, so the number was right twice and
    # under the wrong heading once.
    #
    # The portfolio's own return belongs in the Asset Return column, where the
    # column above it is each security's own return. The share column totals
    # one -- and only when the contributions actually reconcile, because a
    # hard-coded 100% under an unlinked decomposition would be the
    # normalisation this module refuses to do.
    portfolio = (
        d.pct(item.portfolio_return)
        if item.portfolio_return is not None
        else d.absent("Not measured.")
    )
    contributed = (
        d.pct(item.total) if item.total is not None else d.absent("Not measured.")
    )
    # **Summed, not asserted** -- the same rule the risk table uses, and for
    # the reason the re-review found: a portfolio whose return is below
    # `MIN_SHARE_DENOMINATOR` has NO defined share on any row, and printing
    # 100% over a column of "undefined" is a reconciliation claim about
    # figures that do not exist.
    row_shares = [r.share for r in item.rows if r.share is not None]
    share_total = (
        d.pct(math.fsum(row_shares))
        if item.linked and row_shares and len(row_shares) == len(item.rows)
        else d.absent(
            "These contributions do not total a share of the portfolio's "
            "return: either they could not be linked to it, or the return is "
            "too near zero to be a denominator."
        )
    )
    rows += (
        '<tr class="total"><th scope="row">Total</th>'
        f'<td class="num">{d.absent(word="—")}</td>'
        f'<td class="num">{portfolio}</td>'
        f'<td class="num">{contributed}</td>'
        f'<td class="num">{share_total}</td></tr>'
    )
    reconciliation = (
        "Contributions are Carino-linked, so they sum to this portfolio's "
        "compounded return over the period exactly."
        if item.linked
        else "These contributions could NOT be linked to the compounded "
        "return, so they do not sum to it."
    )
    # **No residual figure on the unlinked path.** `contribution()` sets
    # `residual = 0.0` when it could not link, so printing it would read as a
    # measured zero -- "could NOT be linked, residual 0.00%" -- for a quantity
    # nobody measured. The absence in the total cell already says the column
    # does not reconcile.
    residual = ""
    return (
        _scrollable(
            d.table(
                head,
                rows,
                caption=f"{item.label}, by security.",
            ).replace("<table", '<table class="asset-table"', 1),
            f"Return decomposition, {item.label}",
        )
        + _note(
            f"{item.label}, over {item.period}. {reconciliation}{residual}"
            + (f" {item.note}" if item.note and not item.linked else "")
            + " Weight is the security's AVERAGE weight over the period, "
            "which drifts from the target; the risk table below uses the "
            "portfolio's weight vector itself."
        )
    )


def return_decomposition(result: AssetAnalytics) -> str:
    """Return Decomposition, one table per portfolio and never one mixed.

    Provided and Optimized get their own table under their own heading. A
    single table taking weights from one and returns from the other is the
    error this layout exists to make unavailable -- there is no row in which
    the two could meet.
    """
    if not result.returns:
        return d.section(
            d.callout(
                "<p>No return decomposition is available for this analysis.</p>",
                icon_name="info",
            ),
            heading="Return Decomposition",
            meta="Not available",
        )
    body = "".join(
        f'<h3 class="sub">{esc(item.label)}</h3>{_return_table(item)}'
        for item in result.returns
    )
    return d.section(
        body,
        heading="Return Decomposition",
        note=(
            "The Optimized portfolio is a proposal. Nothing on this page "
            "adopts it."
        )
        if len(result.returns) > 1
        else "",
    )


def _risk_table(item: RiskBreakdown) -> str:
    if not item.available:
        # Fails closed and says why: no weight x volatility stand-in, no
        # diagonal covariance, no contributions normalised until they total.
        return d.callout(
            f"<p><b>{esc(item.label)}.</b> {esc(item.message)}</p>",
            icon_name="info",
        )
    head = (
        '<tr><th scope="col">Asset</th>'
        '<th scope="col" class="num">Weight</th>'
        '<th scope="col" class="num">Marginal Risk</th>'
        '<th scope="col" class="num">Risk Contribution</th>'
        '<th scope="col" class="num">% of Portfolio Risk</th></tr>'
    )
    rows = ""
    for row in item.rows:
        rows += (
            f'<tr><th scope="row">{esc(row.name or row.ticker)}'
            f'<span class="u-sub"> {esc(row.ticker)}</span></th>'
            f'<td class="num">{_pct(row.weight, "No weight.")}</td>'
            f'<td class="num">{_pct(row.marginal, "Not measured.")}</td>'
            f'<td class="num">{_pct(row.component, "Not measured.")}</td>'
            f'<td class="num">{_pct(row.share, "Not measured.")}</td></tr>'
        )
    # The shares are SUMMED rather than asserted to be 100%. Hard-coding one
    # would have printed a reconciled total over an unreconciled split, which
    # is the normalisation this module exists not to do.
    shares = [r.share for r in item.rows if r.share is not None]
    share_total = (
        d.pct(math.fsum(shares))
        if len(shares) == len(item.rows)
        else d.absent("Not every contribution could be measured.")
    )
    rows += (
        '<tr class="total"><th scope="row">Portfolio</th>'
        f'<td class="num">{d.absent(word="—")}</td>'
        f'<td class="num">{d.absent(word="—")}</td>'
        f'<td class="num">{d.pct(item.volatility)}</td>'
        f'<td class="num">{share_total}</td></tr>'
    )
    reconciliation = (
        " They do here."
        if item.reconciled
        else (
            f" Here they leave a residual of {d.pct(item.residual)}."
            if item.residual is not None
            else " Here they do not."
        )
    )
    note = _note(
        f"{item.label}. Marginal risk is the change in portfolio volatility "
        "per unit of weight, read off this analysis's covariance matrix -- "
        "NOT the security's own volatility, which ignores every covariance "
        "term and is what a risk decomposition exists to improve on. "
        "Contributions sum to the portfolio's annualized volatility."
        + reconciliation
        + " A hedge's contribution is negative and is shown negative."
    )
    if item.note and (item.fragile or not item.reconciled):
        # `decompose`'s own warning that the SPLIT is unreliable even where
        # the total is sound -- a heavily offsetting book produces shares of
        # several hundred percent that are arithmetically right and
        # individually meaningless. Dropping it left those numbers bare.
        note += d.callout(f"<p>{esc(item.note)}</p>", tone="warn", icon_name="alert")
    if item.undiversified is not None and item.volatility is not None:
        note += _note(
            "Undiversified volatility, the weighted sum of each security's "
            f"own: {d.pct(item.undiversified)}. The difference from "
            f"{d.pct(item.volatility)} is what the correlations between these "
            "holdings are worth."
        )
    return (
        _scrollable(
            d.table(
                head, rows, caption=f"{item.label}, by security."
            ).replace("<table", '<table class="asset-table"', 1),
            f"Risk decomposition, {item.label}",
        )
        + note
    )


def risk_decomposition(result: AssetAnalytics) -> str:
    """Risk Decomposition, covariance-aware, both portfolios on one matrix."""
    if not result.risk:
        return d.section(
            d.callout(
                "<p>No risk decomposition is available for this analysis.</p>",
                icon_name="info",
            ),
            heading="Risk Decomposition",
            meta="Not available",
        )
    body = "".join(
        f'<h3 class="sub">{esc(item.label)}</h3>{_risk_table(item)}'
        for item in result.risk
    )
    return d.section(
        body,
        heading="Risk Decomposition",
        note=(
            "Both portfolios are decomposed against the same covariance "
            "matrix from this analysis. The only difference between them is "
            "the weight vector."
        )
        if len(result.risk) > 1
        else "",
    )


#: Where a year link lands. It must be an id that exists in EVERY branch of
#: `annual_asset_returns` -- the earlier `#annual-assets` was the chart
#: FIGURE's id, so it dangled entirely whenever the selected year had no data
#: and, when it did, scrolled past the chips the reader came back to use.
#: `tabindex="-1"` makes it a programmatic focus target, so the sequential
#: focus starting point moves with the scroll rather than staying at the top
#: of the document.
ANNUAL_ANCHOR = "annual-returns"


def _year_suffix(found: object) -> str:
    """What a year chip says about itself beyond its number.

    A year with nothing measured in it read exactly like a year full of data
    until you clicked it, so every empty year was a discovery by navigation.
    `(partial)` already existed for the other case and this is its counterpart.
    """
    if found is None or not getattr(found, "returns", None):
        return " (no data)"
    return "" if getattr(found, "complete", True) else " (partial)"


def _anchored(markup: str) -> str:
    return markup.replace(
        '<section class="section"',
        f'<section class="section" id="{ANNUAL_ANCHOR}" tabindex="-1"',
        1,
    )


def annual_asset_returns(
    result: AssetAnalytics, selected: str, href: Callable[[str], str]
) -> str:
    """Annual Asset Returns: grouped bars, with a real year selector.

    The selector is a row of links, so it works with scripting off and picks
    between years the one `AssetAnalytics` already holds. That is a statement
    about this function: the link issues an ordinary GET, and the request
    serving it re-runs the screen like any other. Nothing is written and
    nothing is adopted.
    """
    # **The selector is the three years the roadmap names, always.**
    #
    # `result.annual` still holds every calendar year the analysis reaches --
    # that is the canonical annual-return engine and it is not narrowed -- and
    # this control offers 2024, 2025 and 2026. A year with nothing measured in
    # it KEEPS ITS CHIP and renders an honest unavailable state: dropping it
    # would make a product requirement look like a product that lacks it, and
    # would leave a reader unable to tell a year nobody asked for from one
    # nothing could be measured in.
    wanted = selected if selected in result.selector_years else result.default_year
    year = result.year(wanted)
    selector = d.segmented(
        [
            (
                href(label),
                label + _year_suffix(result.year(label)),
                label == wanted,
            )
            for label in result.selector_years
        ],
        label="Calendar year",
        wrap=True,
    )

    if year is None or not year.returns:
        # Never a zero bar and never a fabricated year. The chip stays current
        # so the reader can see which year they asked for -- and the years
        # that DO have something are named, because a reader told only that
        # this year is empty has to click the others to find out.
        why = (
            f"This analysis reaches no part of {esc(wanted)}, so there is "
            "nothing to report for it."
            if year is None
            else f"No security in this analysis has a measured return for "
            f"{esc(wanted)}."
        )
        elsewhere = [
            esc(item.label)
            for item in result.annual
            if item.returns and item.label in result.selector_years
        ]
        if elsewhere:
            why += " Years with measured returns: " + ", ".join(elsewhere) + "."
        return _anchored(
            d.section(
                selector + d.callout(f"<p>{why}</p>", icon_name="info"),
                heading="Annual Asset Returns",
                meta=f"{esc(wanted)} - not available",
            )
        )
    groups = [
        {
            "key": row.ticker,
            # The name for the legend and the table; the TICKER for the axis,
            # where a long fund name collides with its neighbours and, rotated
            # -40 degrees, runs out of the figure entirely.
            "label": row.name or row.ticker,
            "short": row.ticker,
            "tone": result.tones.get(row.ticker),
        }
        for row in result.assets
    ]
    # The column heading says the year is part-covered, so a reader who jumps
    # straight to the table is told without having to find the note.
    series = [
        {
            "key": year.label,
            "label": year.label + ("" if year.complete else " (part year)"),
            "values": {k: v for k, v in year.returns.items()},
            "missing": dict(year.missing),
        }
    ]
    partial = ""
    if not year.complete:
        # Never presented as a completed year. **And the wording does not
        # assume WHICH end is short.** `AnnualYear.complete` is false when any
        # security covers only part of the year, which for a fund that listed
        # in December makes the year partial at its START. The first version
        # said "year-to-date through the end of this analysis's window", true
        # of the current year and false of that one.
        partial = (
            f"{year.label} is not a complete calendar year for every security "
            "here: at least one is measured over part of it only. These are "
            "the returns over the days this analysis covers, not a full "
            "year's."
        )
    chart = charts.grouped_bar_chart(
        groups,
        series,
        title=f"Annual asset returns, {year.label}",
        caption=(
            f"Each security's total return in {year.label}. A security with "
            "no stored history for the year has no bar and is marked, rather "
            "than being drawn flat at zero."
        ),
        id="annual-assets",
        note=partial,
        # The bars are per-security total returns as fractions, spelled
        # once by the percent formatter -- so the axis says percent, and
        # says "total return" rather than "return", which on this screen
        # could be read as price-only.
        y_title="Total return (%)",
        x_title="Security",
    )
    repeat = ""
    if result.colours_repeat:
        repeat = (
            '<p class="hint">There are more securities here than the palette '
            "has distinct colours, so some tones repeat. Every bar is named "
            "in the table below the chart.</p>"
        )
    return _anchored(
        d.section(
            selector + chart + repeat,
            heading="Annual Asset Returns",
            meta=esc(year.label) + ("" if year.complete else " (partial)"),
        )
    )


def assets(
    result: AssetAnalytics,
    selected: str,
    href: Callable[[str], str],
    caveats: str = "",
) -> str:
    """The Assets view, in the order the roadmap sets."""
    if not result.available:
        # The caveats go first even here. They explain WHY there is nothing to
        # show at least as often as they qualify something that is.
        return caveats + d.section(
            d.callout(f"<p>{esc(result.message)}</p>", icon_name="info"),
            heading="Assets",
            meta="Not available for this analysis",
        )
    return (
        caveats
        + portfolio_assets(result)
        + asset_performance(result)
        + monthly_correlations(result.correlations)
        + return_decomposition(result)
        + risk_decomposition(result)
        + annual_asset_returns(result, selected, href)
    )
