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


def caveats(comparison: OptimizationComparison, extra: Sequence[Any] = ()) -> str:
    """The sentences that travel with the numbers, deduplicated.

    A warning repeated twice teaches a reader to skip both, so the same message
    arriving from the context and from the proposal is rendered once.
    """
    seen: set[str] = set()
    items = ""
    for message in [w.message for w in comparison.warnings] + list(extra):
        text = str(message).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        items += f"<li>{esc(text)}</li>"
    if not items:
        return ""
    return d.callout(f"<ul>{items}</ul>", tone="warn", icon_name="info")
